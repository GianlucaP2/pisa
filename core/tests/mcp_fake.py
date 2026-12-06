"""A fake Google Workspace MCP server pair (Gmail and Calendar), as an httpx mock transport.

JSON-RPC 2.0 over HTTP, MCP 2026-07-28 Streamable HTTP, stateless: `tools/list` and `tools/call`, a JSON or
an event-stream reply. **Strict to the protocol's headers**: every POST must carry `MCP-Protocol-Version:
2026-07-28` equal to the body's `params._meta["io.modelcontextprotocol/protocolVersion"]`, `Mcp-Method` equal
to the body's method, for `tools/call` `Mcp-Name` equal to `params.name`, and `Mcp-Param-{X}` for each
argument whose input schema property has `x-mcp-header: X` (and none for an absent one); a value that is not
header-safe comes as `=?base64?...?=`. Anything else is refused as Google's server does: HTTP 400, JSON-RPC
error -32020 "Header mismatch". There is no session: `initialize` is an unknown method (-32601) and a request
carrying `Mcp-Session-Id` is refused (400). The mailbox and the calendars are in memory, built from the
recorded shapes in tests/data/google/ and served with the documented limits: 50 threads a page, 250 events
a page. A counting quota (5,000 requests a day, a search at 10) and switches: a 401 once, a 429 with
Retry-After, the 403 of an OAuth client that is not an agent's. Any host but the two servers
(and the token endpoint) raises: a REST call in `mcp` mode fails the test.

**Strict to Google's Gmail MCP tool reference** (developers.google.com/workspace/gmail/api/reference/mcp/
tools_list/<tool>, pages read 2026-12-01; `GMAIL_INPUT` cites each): a call with an argument outside the
tool's documented input schema, a missing required one or a `messageFormat` outside the tool's enum is
refused as a tool error (`isError`), and every message comes back in the documented `Message` shape for
the format asked (`documented_message`): `sender` and the recipients as plain addresses, the display names
apart in `addressDisplayNames`, `date` in RFC 3339 UTC, the attachments as `AttachmentMetadata` (id, mimeType,
filename, partId; no size, no bytes), only the fields the format lists. `get_message` refuses a draft's
message ("This tool does not support retrieving draft messages"). Where the reference leaves a choice open,
a switch serves each reading: `full_fields` ("listed": FULL_CONTENT gives exactly the fields its enum entry
lists; "all": also the output-only threadId, historyId, internalDate and sizeEstimate).

The write side: drafts (create, update, get, trash), `send_message` held behind Google's approval prompt, as
the owner's server answers it (`resultType: "input_required"`, `inputRequests.approval_choice`: an
`elicitation/create` form whose one field's `enum` is `approval_enum`, and a `requestState`), answered by the
same call carrying `requestState` and `inputResponses.approval_choice` (`accept` with one of the enum's
values; DENY_ONCE, `decline` or `cancel` end in a tool error); a call that needs the prompt from a client that
did not declare `elicitation.form` in `_meta` is refused with -32021; a sent draft becomes a message of its
thread.
A message's RAW bytes with its attachments, and the calendar's get, create, update and delete (no etag, no
client-chosen id). `reads_ask` makes the background reads ask for approval too; `lost_answer` drops a tool's
answer after it ran.
"""

import base64
import json
import re
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime, getaddresses, parseaddr
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx

from tests.google_fake import DATA, load

SPARSE = (1, 4, 0, 1, 1, 0, 2, 3)  # threads on the sparse server's pages, in turn (12 in 8 pages)
GMAIL_HOST, CALENDAR_HOST = "gmailmcp.googleapis.com", "calendarmcp.googleapis.com"
DAILY_LIMIT = 5_000
GMAIL_TOOLS = (
    "search_threads", "get_thread", "get_message", "create_draft", "list_drafts", "list_labels",
    "label_message", "label_thread", "unlabel_message", "unlabel_thread", "trash_message",
    "update_draft", "get_draft", "send_message", "reply", "forward",
)  # fmt: skip
SEND_TITLE = "Allow Pisa to send an email?"
SEND_MESSAGE = "Pisa wants to **send** the draft to claudio@x.example."
READ_TITLE = "Allow Pisa to read your mail?"
# the choices Google's form offers, as the owner's server sent them (2026-12)
APPROVAL_ENUM = ["ALLOW_ONCE", "ALLOW_TOOL_ALWAYS", "DENY_ONCE"]
PROTOCOL = "2026-07-28"
META_VERSION = "io.modelcontextprotocol/protocolVersion"
HEADER_MISMATCH, MISSING_CAPABILITY = -32020, -32021
CALENDAR_TOOLS = (
    "list_events", "get_event", "list_calendars", "suggest_time", "create_event", "update_event",
    "delete_event", "respond_to_event", "search_events",
)  # fmt: skip
COSTS = {"search_threads": 10, "list_drafts": 10, "delete_event": 10}


def rest_message(name: str) -> dict[str, Any]:
    """A recorded Gmail REST message, as the MCP server shows it: the day, no time, the bodies as text."""
    body = json.loads((Path(DATA) / f"gmail_message_{name}.json").read_text())
    payload = body["payload"]
    headers = {h["name"].lower(): h["value"] for h in payload["headers"]}
    texts: dict[str, str] = {}

    def walk(part: dict[str, Any]) -> None:
        import base64

        data = (part.get("body") or {}).get("data")
        if data and part.get("mimeType") in ("text/plain", "text/html") and not part.get("filename"):
            texts[part["mimeType"]] = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode()
        for child in part.get("parts") or []:
            walk(child)

    walk(payload)
    # the recorded mails are a year old: moved to the suite's October 2026
    sent = datetime.fromtimestamp(int(body["internalDate"]) / 1000, tz=UTC) + timedelta(days=365)
    return {
        "id": body["id"],
        "threadId": body["threadId"],
        "subject": headers.get("subject", ""),
        "sender": headers.get("from", ""),
        "toRecipients": [headers["to"]] if headers.get("to") else [],
        "ccRecipients": [],
        "date": sent.date().isoformat(),
        "snippet": body.get("snippet", ""),
        "plaintextBody": texts.get("text/plain", ""),
        "htmlBody": texts.get("text/html", ""),
        "attachments": [],
        "labelIds": body["labelIds"],
        "_epoch": sent.timestamp(),
    }


class FakeMcp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []  # (host, tool, arguments)
        self.rpc: list[tuple[str, str]] = []  # (host, method)
        self.hosts: list[str] = []
        self.tokens: list[str] = []  # the bearer tokens seen
        self.tools = {GMAIL_HOST: set(GMAIL_TOOLS), CALENDAR_HOST: set(CALENDAR_TOOLS)}
        self.used = {GMAIL_HOST: 0, CALENDAR_HOST: 0}
        # the mailbox: thread id -> messages (oldest first), each in the server's shape (+ `_epoch`)
        self.threads: dict[str, list[dict[str, Any]]] = {
            "t-1": [rest_message("parcel")],
            "t-2": [rest_message("promo")],
            "t-3": [rest_message("html")],
            "t-4": [rest_message("new")],
        }
        self.calendars: list[dict[str, Any]] = [
            {"id": "owner@example.org", "summary": "owner@example.org", "summaryOverride": "Personale",
             "selected": True, "accessRole": "owner"},
            {"id": "it.italian#holiday@group.v.calendar.google.com", "summary": "Festività in Italia",
             "selected": True, "accessRole": "reader"},
            {"id": "hidden@group.calendar.google.com", "summary": "Hidden", "selected": False,
             "accessRole": "reader"},
        ]  # fmt: skip
        full = load("calendar_events_full.json")["items"]
        holidays = load("calendar_events_holidays.json")["items"]
        self.events: dict[str, list[dict[str, Any]]] = {
            "owner@example.org": [dict(e) for e in full],
            "it.italian#holiday@group.v.calendar.google.com": [dict(e) for e in holidays],
        }
        self.full_fields = "listed"  # FULL_CONTENT's fields: "listed" in its enum entry, or "all" populated
        self.tool_error: dict[str, Any] | None = None  # the next tools/call answers this tool error (isError)
        # the write side
        self.drafts: dict[str, dict[str, Any]] = {}  # draft id -> its fields (+ "message_id")
        self.refused: list[tuple[str, str]] = []  # (tool, why) of every call the input schema refused
        self.unread_drafts = 0  # the next n `get_draft` answers carry the draft's id only
        self.sent: list[str] = []  # the draft ids Google sent
        self.answers: list[dict[str, Any]] = []  # every answer to a prompt the fake received (its responses)
        self.prompts: dict[str, dict[str, Any]] = {}  # request state -> the call it is bound to
        self.prompt_shape = "form"  # "form": a form elicitation; "url": a URL elicitation; "none": no prompt
        self.reads_ask: set[str] = set()  # these read tools ask for approval until one is saved
        self.lost_answer: set[str] = set()  # these tools run, then their answer is lost (HTTP 503)
        self._ids = 0
        self.sse = False  # replies as an event stream
        self.text_only = False  # a result with the text content only, no structuredContent
        self.unauthorized = 0  # the next n calls answer 401
        self.throttled = 0  # the next n calls answer 429 with Retry-After
        self.not_agentic = False  # every call answers the 403 of an OAuth client that is not an agent's
        self.approval_enum = list(APPROVAL_ENUM)  # the values the approval form offers
        self.saved_tools: set[str] = set()  # the tools an ALLOW_TOOL_ALWAYS answer saved
        self.header_args: dict[str, dict[str, str]] = {}  # tool -> {argument: its `x-mcp-header` name}
        self.mismatches: list[str] = []  # why each request was refused with -32020 (or a session's 400)
        self.page_size = {"search_threads": 50, "list_events": 250}
        self.replies: list[tuple[str, int]] = []  # (the tool or method, the reply's size in bytes)
        self.etag_tools: set[str] = set()  # these tools' input schemas name an `etag` argument
        self.padding = 0  # bytes of filler text added to each tools/call reply (a reply too large)
        self.now = datetime(2026, 10, 20, 11, 0, tzinfo=UTC)  # what `newer_than:` counts from
        # `after:<epoch seconds>`, which Google's reference does not document (it gives `after:YYYY/MM/DD`):
        # "epoch" filters by it, "nothing" matches no thread, "ignored" drops the word
        self.search_after = "epoch"
        # > 0: a server that loops: search_threads ignores pageToken and pageSize, answers the query's first
        # `ignores_paging` threads and the same nextPageToken every time
        self.ignores_paging = 0
        # the owner's server (diagnostics D1-D8, 0.1.15): paging is honoured but the pages are sparse, a few
        # threads or none beside a nextPageToken (it filters after paging): page n holds SPARSE[n % 8] threads
        self.sparse = False
        self.search_lag = 0.0  # seconds before a message is searchable (an index that lags)
        self.listing_view = ""  # the view the listing answers in, whatever was asked ("" = the asked one)
        # each search_threads answer, in turn, carries the next of these as its `omittedContent` (Google's
        # OmittedContentSummary: threads "omitted from this page due to security or DLP policy filters");
        # None, or none left: no such field
        self.omitted_content: list[Any] = []
        # every listing holds back all its threads (DATA_PROTECTION_POLICY), on one page with no token: the
        # owner's server while pisa's access did not work
        self.withhold = False

    # --- the mailbox's helpers --------------------------------------------------------------------------

    def add_message(self, thread_id: str, message: dict[str, Any]) -> None:
        self.threads.setdefault(thread_id, []).append(message | {"threadId": thread_id})

    def delete_thread(self, thread_id: str) -> None:
        self.threads.pop(thread_id, None)

    def count(self, host: str, tool: str | None = None) -> int:
        return sum(1 for h, t, _ in self.calls if h == host and (tool is None or t == tool))

    # --- the transport ----------------------------------------------------------------------------------

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        self.hosts.append(host)
        if host == "oauth2.googleapis.com":  # the token refresh: not Workspace data
            assert parse_qs(request.content.decode())["grant_type"] == ["refresh_token"]
            return httpx.Response(200, json=load("token_refresh.json"))
        if host not in (GMAIL_HOST, CALENDAR_HOST):
            raise httpx.ConnectError(f"unexpected call {request.method} {request.url}", request=request)
        assert request.url.path == "/mcp/v1"
        token = request.headers["authorization"].removeprefix("Bearer ")
        self.tokens.append(token)
        if self.not_agentic:
            return httpx.Response(
                403, json={"error": {"code": 403, "message": "The OAuth client is not marked as agentic."}}
            )
        if self.unauthorized > 0:
            self.unauthorized -= 1
            return httpx.Response(401, json={"error": {"code": 401, "message": "Invalid credentials."}})
        message = json.loads(request.content)
        method = message.get("method", "")
        self.rpc.append((host, method))
        if "mcp-session-id" in request.headers:  # a stateless server keeps no session
            self.mismatches.append("session")
            return httpx.Response(400, json={"jsonrpc": "2.0", "id": message.get("id"), "error": {
                "code": -32600, "message": "Sessions are not supported"}})  # fmt: skip
        if (wrong := self._header_mismatch(request, message)) is not None:
            self.mismatches.append(wrong)
            return httpx.Response(400, json={"jsonrpc": "2.0", "id": message.get("id"), "error": {
                "code": HEADER_MISMATCH, "message": "Header mismatch"}})  # fmt: skip
        if "id" not in message:  # a notification
            return httpx.Response(202)
        if method not in ("tools/list", "tools/call"):
            return self._reply(message, error={"code": -32601, "message": "Method not found"})
        if self.throttled > 0:
            self.throttled -= 1
            return httpx.Response(429, headers={"Retry-After": "3"}, json={"error": {"message": "slow down"}})
        if method == "tools/list":
            return self._reply(message, {"tools": [
                {"name": n, "inputSchema": {"type": "object", "properties": self._properties(n)}}
                for n in sorted(self.tools[host])]})  # fmt: skip
        assert method == "tools/call", method
        name, arguments = message["params"]["name"], message["params"].get("arguments") or {}
        self.calls.append((host, name, arguments))
        self._params = message["params"]
        self.used[host] += COSTS.get(name, 1)
        if self.used[host] > DAILY_LIMIT:
            return httpx.Response(429, json={"error": {"message": "Daily limit exceeded"}})
        if name not in self.tools[host]:
            return self._reply(message, error={"code": -32602, "message": f"Unknown tool: {name}"})
        if (wrong := invalid_input(name, arguments)) is not None:  # Google's schema refuses it
            self.refused.append((name, wrong))
            return self._reply(message, {"content": [{"type": "text", "text": f"Invalid argument: {wrong}"}],
                                         "isError": True})  # fmt: skip
        if self.tool_error is not None:
            body, self.tool_error = self.tool_error, None
            return self._reply(message, body)
        if "inputResponses" in self._params:
            self.answers.append(self._params["inputResponses"])
        asked = self._asks(name, arguments)
        if asked == "url":
            return self._reply(message, error={"code": -32042, "message": "URL elicitation required",
                                               "data": {"elicitations": [{"mode": "url"}]}})  # fmt: skip
        if isinstance(asked, dict) and "error" in asked:
            return self._reply(message, error=asked["error"])
        if isinstance(asked, dict) and asked.get("denied"):
            return self._reply(message, {"content": [{"type": "text", "text": "The user denied this call."}],
                                         "isError": True})  # fmt: skip
        if asked is not None:
            body = {"content": [{"type": "text", "text": "approval required"}], **asked}
            return self._reply(message, body)
        try:
            result = getattr(self, f"tool_{name}")(arguments)
        except _NotFound as gone:
            said = str(gone) or "Event not found."
            return self._reply(message, {"content": [{"type": "text", "text": said}], "isError": True})
        if name in self.lost_answer:
            self.lost_answer.discard(name)
            return httpx.Response(503, json={"error": {"message": "backend error"}})
        content: dict[str, Any] = {"content": [{"type": "text", "text": json.dumps(result)}]}
        if not self.text_only:
            content["structuredContent"] = result
        if self.padding:
            content["content"].append({"type": "text", "text": "x" * self.padding})
        reply = self._reply(message, content)
        self.replies.append((name, len(reply.content)))
        return reply

    def _reply(
        self, message: dict[str, Any], result: dict[str, Any] | None = None, *, error: Any = None,
        headers: bool = False,
    ) -> httpx.Response:  # fmt: skip
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
        body |= {"error": error} if error else {"result": result}
        if self.sse:
            note = {"jsonrpc": "2.0", "method": "notifications/message", "params": {"level": "info"}}
            text = f"event: message\ndata: {json.dumps(note)}\n\nevent: message\ndata: {json.dumps(body)}\n\n"
            return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=body)

    # --- the protocol's headers (MCP 2026-07-28) ----------------------------------------------------------

    def _properties(self, tool: str) -> dict[str, Any]:
        """A tool's input schema properties as listed: `etag` where switched on, and each argument that has
        an `x-mcp-header`."""
        props: dict[str, Any] = {"etag": {"type": "string"}} if tool in self.etag_tools else {}
        for argument, header in self.header_args.get(tool, {}).items():
            props[argument] = {"type": "string", "x-mcp-header": header}
        return props

    def _header_mismatch(self, request: httpx.Request, message: dict[str, Any]) -> str | None:
        """Why the request's headers don't match its body (-32020), or None."""
        headers = request.headers
        raw_params = message.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        raw_meta = params.get("_meta")
        meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        if headers.get("mcp-protocol-version") != PROTOCOL:
            return "MCP-Protocol-Version"
        if meta.get(META_VERSION) != headers.get("mcp-protocol-version"):
            return "_meta protocolVersion"
        if headers.get("mcp-method") != message.get("method"):
            return "Mcp-Method"
        if "text/event-stream" not in headers.get("accept", "") or "application/json" not in headers.get(
            "accept", ""
        ):
            return "Accept"
        if message.get("method") != "tools/call":
            return None
        name = params.get("name")
        if _decoded(headers.get("mcp-name")) != name:
            return "Mcp-Name"
        raw_arguments = params.get("arguments")
        arguments: dict[str, Any] = raw_arguments if isinstance(raw_arguments, dict) else {}
        for argument, header in self.header_args.get(str(name), {}).items():
            value = arguments.get(argument)
            sent = headers.get(f"mcp-param-{header}")
            if value is None:
                if sent is not None:
                    return f"Mcp-Param-{header}"
            elif _decoded(sent) != (value if isinstance(value, str) else json.dumps(value)):
                return f"Mcp-Param-{header}"
        return None

    # --- Google's approval prompt -------------------------------------------------------------------------

    def _asks(self, name: str, arguments: dict[str, Any]) -> Any:
        """None when the call goes through; the approval request (or "url", or an error) when Google holds
        it. A call carrying the answer goes through only when its request state is the one issued for these
        exact arguments and the answer allows; a denial or a dismissal ends in a tool error."""
        gated = name == "send_message" or (name in self.reads_ask and name not in self.saved_tools)
        if not gated or self.prompt_shape == "none":
            return None
        if self.prompt_shape == "url":
            return "url"
        params = self._params
        caps = (params.get("_meta") or {}).get("io.modelcontextprotocol/clientCapabilities") or {}
        if not isinstance((caps.get("elicitation") or {}).get("form"), dict):
            return {"error": {"code": MISSING_CAPABILITY, "message": "Missing required client capability"}}
        state = params.get("requestState")
        if state is not None:
            bound = self.prompts.pop(state, None)
            assert bound == {"name": name, "arguments": arguments}, "the answer must carry the same call"
            response = (params.get("inputResponses") or {}).get("approval_choice") or {}
            choice = (response.get("content") or {}).get("approval_choice")
            if response.get("action") == "accept" and choice in self.approval_enum:
                if choice.startswith("ALLOW_"):
                    if choice == "ALLOW_TOOL_ALWAYS":
                        self.saved_tools.add(name)
                    return None
            return {"denied": True}
        self._ids += 1
        state = f"state-{self._ids}"
        self.prompts[state] = {"name": name, "arguments": arguments}
        title, said = (SEND_TITLE, SEND_MESSAGE) if name == "send_message" else (
            READ_TITLE, "Pisa wants to **search** your Gmail.")  # fmt: skip
        return {
            "resultType": "input_required",
            "inputRequests": {"approval_choice": {"method": "elicitation/create", "params": {
                "mode": "form", "message": said,
                "requestedSchema": {"type": "object", "properties": {"approval_choice": {
                    "type": "string", "title": title, "enum": list(self.approval_enum)}},
                    "required": ["approval_choice"]},
            }}},
            "requestState": state,
        }  # fmt: skip

    # --- Gmail ------------------------------------------------------------------------------------------

    def tool_search_threads(self, args: dict[str, Any]) -> dict[str, Any]:
        """Google's listing: `threads[]` of `Thread` (id, messages[] in the view's fields; the default view
        THREAD_VIEW_MINIMAL gives each message's MINIMAL fields, THREAD_VIEW_IDS_ONLY the thread id alone,
        THREAD_VIEW_SUMMARY the newest message and `messageCount`), `nextPageToken`, `resultCountEstimate`,
        and `omittedContent` when `omitted_content` has one for this page."""
        body = self._search_page(args)
        if self.withhold:  # the owner's server before access worked: every thread held back, one page
            held = int(body.get("resultCountEstimate") or len(body["threads"]))
            return {"threads": [], "omittedContent": {"omittedReasonCounts": [
                {"reason": "DATA_PROTECTION_POLICY", "omittedCount": held}]}}  # fmt: skip
        omitted = self.omitted_content.pop(0) if self.omitted_content else None
        if omitted is not None:
            body["omittedContent"] = omitted
        return body

    def _search_page(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query", ""))
        size = min(int(args.get("pageSize") or 20), self.page_size["search_threads"])
        now = self.now.timestamp()
        horizon, ceiling = 0.0, float("inf")
        for word in query.split():
            if word.startswith("newer_than:") and word.endswith("d"):
                horizon = now - int(word[len("newer_than:") : -1]) * 86400
            if word.startswith("older_than:") and word.endswith("d"):
                ceiling = now - int(word[len("older_than:") : -1]) * 86400
            if word.startswith("after:"):
                if self.search_after == "nothing":
                    horizon = float("inf")
                elif self.search_after == "epoch":
                    horizon = float(word.removeprefix("after:"))
        searchable = {
            t: [m for m in ms if not self.search_lag or m["_epoch"] + self.search_lag <= now]
            for t, ms in self.threads.items()
        }
        hits = sorted(((max(m["_epoch"] for m in ms), t) for t, ms in searchable.items() if ms), reverse=True)
        # a thread matches when one of its messages does (`older_than:` the reference's own operator)
        ids = [
            t for _, t in hits
            if any(horizon <= m["_epoch"] < ceiling for m in searchable[t])
            and self._visible(searchable[t], query)
        ]  # fmt: skip
        start = 0 if self.ignores_paging else int(args.get("pageToken") or 0)
        if self.ignores_paging:
            size = self.ignores_paging
        elif self.sparse:  # the token is the page's number; its threads follow the earlier pages'
            number = int(args.get("pageToken") or 0)
            start, size = sum(SPARSE[n % len(SPARSE)] for n in range(number)), SPARSE[number % len(SPARSE)]
            page = ids[start : start + size]
            view = self.listing_view or str(args.get("view") or "THREAD_VIEW_MINIMAL")
            sparse: dict[str, Any] = {"threads": [self._listed(t, searchable[t], view) for t in page]}
            if start + size < len(ids):
                sparse["nextPageToken"] = str(number + 1)
            return sparse
        page = ids[start : start + size]
        view = self.listing_view or str(args.get("view") or "THREAD_VIEW_MINIMAL")
        body: dict[str, Any] = {
            "threads": [self._listed(t, searchable[t], view) for t in page],
            "resultCountEstimate": len(ids),
        }
        if start + size < len(ids) or self.ignores_paging:
            body["nextPageToken"] = str(start + size)
        return body

    def _listed(self, thread_id: str, messages: list[dict[str, Any]], view: str) -> dict[str, Any]:
        if view == "THREAD_VIEW_IDS_ONLY":
            return {"id": thread_id}
        form = "METADATA_ONLY" if view == "THREAD_VIEW_METADATA_ONLY" else "MINIMAL"
        if view == "THREAD_VIEW_SUMMARY":
            return {"id": thread_id, "messageCount": len(messages),
                    "messages": [self.documented_message(messages[-1], form)]}  # fmt: skip
        return {"id": thread_id, "messages": [self.documented_message(m, form) for m in messages]}

    @staticmethod
    def _visible(messages: list[dict[str, Any]], query: str) -> bool:
        labels = {label for m in messages for label in m["labelIds"]}
        return not ("-in:trash" in query and "TRASH" in labels)

    def tool_get_thread(self, args: dict[str, Any]) -> dict[str, Any]:
        """Google's `Thread`: id and its messages, oldest first, each in the documented shape for the format
        asked (PLAIN_TEXT when none: "Defaults to PLAIN_TEXT")."""
        messages = self.threads.get(str(args["threadId"]), [])
        form = str(args.get("messageFormat") or "PLAIN_TEXT")
        return {"id": args["threadId"],
                "messages": [self.documented_message(m, form) for m in messages]}  # fmt: skip

    def documented_message(self, message: dict[str, Any], form: str) -> dict[str, Any]:
        """A message of the mailbox as Google's `Message` (get_message's and get_thread's output schema), the
        fields the format lists ("MessageFormat" enum): MINIMAL id, snippet, subject, sender, toRecipients,
        ccRecipients, bccRecipients, date, labelIds, viewUrl, addressDisplayNames; METADATA_ONLY the same less
        subject and snippet; PLAIN_TEXT MINIMAL plus plaintextBody, attachmentIds, attachments; FULL_CONTENT
        PLAIN_TEXT plus htmlBody; RAW "the raw MIME message content". Empty fields are left out."""
        if form == "RAW":
            return {"id": message["id"], "raw": self.raw_of(message)["raw"]}
        names: list[dict[str, str]] = []

        def plain(value: str) -> str:  # "sender": "Sender email address"; the name goes apart
            name, address = parseaddr(value)
            entry = {"emailAddress": address, "displayName": name}
            if name and entry not in names:
                names.append(entry)
            return address or value

        files = [
            {"id": str(a.get("id") or f"ANGjdJ-{n}"), "mimeType": str(a.get("mimeType") or ""),
             "filename": str(a.get("filename") or ""), "partId": str(a.get("partId") or n + 1)}
            for n, a in enumerate(message.get("attachments") or [])
        ]  # fmt: skip
        epoch = float(message.get("_epoch") or self.now.timestamp())
        text = str(message.get("plaintextBody") or "")
        if not text and message.get("htmlBody") and form in ("PLAIN_TEXT", "MESSAGE_FORMAT_UNSPECIFIED"):
            # PLAIN_TEXT: "If plain text body is not available, converts the HTML body to plain text/markdown"
            text = re.sub(r"<[^>]+>", " ", str(message["htmlBody"])).strip()
        whole: dict[str, Any] = {
            "id": message["id"],
            "snippet": message.get("snippet"),
            "subject": message.get("subject"),
            "sender": plain(str(message["sender"])) if message.get("sender") else None,
            "toRecipients": [plain(str(v)) for v in message.get("toRecipients") or []],
            "ccRecipients": [plain(str(v)) for v in message.get("ccRecipients") or []],
            "bccRecipients": [],
            "date": datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "labelIds": list(message.get("labelIds") or []),
            "viewUrl": f"https://mail.google.com/mail/u/0/#all/{message['id']}",
            "addressDisplayNames": names,
            "plaintextBody": text,
            "htmlBody": message.get("htmlBody"),
            "attachmentIds": [f["id"] for f in files],
            "attachments": files,
            "threadId": message.get("threadId"),
            "historyId": "1",
            "internalDate": str(int(epoch * 1000)),
            "sizeEstimate": len(text) + 512,
        }
        listed = list(LISTED[form])
        if form == "FULL_CONTENT" and self.full_fields == "all":
            listed += OUTPUT_ONLY
        return {k: whole[k] for k in listed if whole.get(k) not in (None, "", [])}

    @staticmethod
    def raw_of(message: dict[str, Any]) -> dict[str, Any]:
        """The message's RFC 822 text in base64url (the RAW format's `raw`), its attachments as parts: the
        body first (part "0"), then each file (parts "1", "2"...), as Google numbers them."""
        import base64
        from email.message import EmailMessage

        mime = EmailMessage()
        mime["From"], mime["Subject"] = message["sender"], message["subject"]
        mime["To"] = ", ".join(message["toRecipients"])
        mime["Date"] = format_datetime(datetime.fromtimestamp(message["_epoch"], tz=UTC))
        if message.get("inReplyTo"):
            mime["In-Reply-To"] = message["inReplyTo"]
        if message["plaintextBody"]:
            mime.set_content(message["plaintextBody"])
            if message["htmlBody"]:
                mime.add_alternative(message["htmlBody"], subtype="html")
        else:
            mime.set_content(message["htmlBody"], subtype="html")
        for attachment in message["attachments"]:
            maintype, _, subtype = attachment["mimeType"].partition("/")
            data = attachment.get("_data", b"bytes")
            mime.add_attachment(data, maintype=maintype, subtype=subtype, filename=attachment["filename"])
        for part in message.get("calendarParts") or []:
            mime.add_attachment(part.encode(), maintype="text", subtype="calendar", filename="invite.ics")
        return {"id": message["id"], "raw": base64.urlsafe_b64encode(mime.as_bytes()).decode()}

    def _message(self, message_id: str) -> dict[str, Any]:
        for messages in self.threads.values():
            for m in messages:
                if m["id"] == message_id:
                    return m
        raise _NotFound("Requested entity was not found.")

    def tool_get_message(self, args: dict[str, Any]) -> dict[str, Any]:
        """Google's `Message` for the format asked. "This tool does not support retrieving draft messages":
        a draft's message is refused."""
        message_id = str(args["messageId"])
        if any(d["message_id"] == message_id for d in self.drafts.values()):
            raise _NotFound("Requested entity was not found.")
        return self.documented_message(
            self._message(message_id), str(args.get("messageFormat") or "PLAIN_TEXT")
        )

    def tool_create_draft(self, args: dict[str, Any]) -> dict[str, Any]:
        """A Draft "with the id, threadId, and viewUrl fields populated"; a reply goes in the thread of the
        message `replyToMessageId` names (Google threads it: the input has no thread id)."""
        self._ids += 1
        draft_id, message_id = f"d-{self._ids}", f"dm-{self._ids}"
        answered = args.get("replyToMessageId")
        thread_id = self._message(str(answered))["threadId"] if answered else f"dt-{self._ids}"
        self.drafts[draft_id] = dict(args) | {"message_id": message_id, "threadId": thread_id}
        return {"id": draft_id, "threadId": thread_id,
                "viewUrl": f"https://mail.google.com/mail/u/0/#drafts?compose={message_id}"}  # fmt: skip

    def tool_update_draft(self, args: dict[str, Any]) -> dict[str, Any]:
        """Merge: a non-empty field overwrites, an empty one keeps the draft's; attachments are replaced."""
        draft = self.drafts[str(args["draftId"])]
        draft.update({k: v for k, v in args.items() if k not in ("draftId", "attachments") and v})
        draft["attachments"] = list(args.get("attachments") or [])
        view = f"https://mail.google.com/mail/u/0/#drafts?compose={draft['message_id']}"
        return {"id": args["draftId"], "threadId": draft["threadId"], "viewUrl": view}

    def tool_get_draft(self, args: dict[str, Any]) -> dict[str, Any]:
        """Google's `Draft`, flat, as the Gmail MCP server's tool reference documents it
        (https://developers.google.com/workspace/gmail/api/reference/mcp/tools_list/get_draft, updated
        2026-11-24): id, messageId, threadId, subject, toRecipients, ccRecipients, bccRecipients (the
        addresses extracted from the headers), plaintextBody, htmlBody, snippet, date, labelIds, viewUrl,
        raw. `messageFormat` (default PLAIN_TEXT) decides which are filled: MINIMAL no bodies, METADATA_ONLY
        no subject, snippet or body, PLAIN_TEXT the plain text, FULL_CONTENT the HTML too, RAW the MIME
        message (`raw`). No attachments on a draft (they are on its message: `get_message`). Google builds
        the message from `create_draft`'s fields itself: CRLF line breaks, and a reply's text with the
        answered message appended (create_draft's `replyToMessageId`: "the body and htmlBody will be
        appended to the original message body"; quoted below the text, as Gmail quotes). `unread_drafts`
        answers the next n reads with the draft's id only (a read-back that comes back empty)."""
        draft = self.drafts[str(args["draftId"])]
        if self.unread_drafts > 0:
            self.unread_drafts -= 1
            return {"id": args["draftId"]}
        form = str(args.get("messageFormat") or "PLAIN_TEXT")
        text = self.draft_text(draft)
        found: dict[str, Any] = {
            "id": args["draftId"], "messageId": draft["message_id"], "labelIds": ["DRAFT"],
            "date": self.now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "viewUrl": f"https://mail.google.com/mail/u/0/#drafts?compose={draft['message_id']}",
        }  # fmt: skip
        if draft.get("threadId"):
            found["threadId"] = draft["threadId"]
        if form == "RAW":
            return found | {"raw": self.draft_raw(draft)}
        for field, key in (("toRecipients", "to"), ("ccRecipients", "cc"), ("bccRecipients", "bcc")):
            if addresses := [a for _, a in getaddresses(list(draft.get(key) or [])) if a]:
                found[field] = addresses
        if form != "METADATA_ONLY":
            found |= {"subject": draft.get("subject") or "", "snippet": text[:100]}
        if form in ("PLAIN_TEXT", "FULL_CONTENT", "MESSAGE_FORMAT_UNSPECIFIED"):
            found["plaintextBody"] = text
        if form == "FULL_CONTENT":
            found["htmlBody"] = '<div dir="ltr">' + text.replace("\r\n", "<br>") + "</div>"
        return found

    def draft_text(self, draft: dict[str, Any]) -> str:
        """The draft's plain text as Google holds it: CRLF, and for a reply the answered message quoted."""
        text = str(draft.get("body") or "")
        if draft.get("replyToMessageId"):
            answered = self._message(str(draft["replyToMessageId"]))
            quoted = "\n".join(f"> {line}".rstrip() for line in str(answered["plaintextBody"]).split("\n"))
            text += f"\n\nOn {answered['date']}, {answered['sender']} wrote:\n\n{quoted}\n"
        return text.replace("\r\n", "\n").replace("\n", "\r\n")

    def draft_raw(self, draft: dict[str, Any]) -> str:
        """The draft's MIME message as Google builds it (RAW): From, the headers, the text, the files."""
        import base64
        from email.message import EmailMessage

        mime = EmailMessage()
        mime["From"] = "owner@example.org"
        for header, key in (("To", "to"), ("Cc", "cc"), ("Bcc", "bcc")):
            if draft.get(key):
                mime[header] = ", ".join(draft[key])
        mime["Subject"] = str(draft.get("subject") or "")
        mime["Date"] = format_datetime(self.now)
        mime.set_content(self.draft_text(draft).replace("\r\n", "\n"))
        for attachment in draft.get("attachments") or []:
            kind = str(attachment.get("mimeType") or "application/octet-stream")
            maintype, _, subtype = kind.partition("/")
            data = str(attachment.get("content") or attachment.get("data") or "")
            mime.add_attachment(base64.b64decode(data + "=" * (-len(data) % 4)), maintype=maintype,
                                subtype=subtype, filename=attachment.get("filename"))  # fmt: skip
        return base64.urlsafe_b64encode(mime.as_bytes()).decode()

    def tool_send_message(self, args: dict[str, Any]) -> dict[str, Any]:
        """The draft sent "as is": its message, now SENT, in the draft's thread, its files listed as any
        message's attachments (metadata; the bytes kept for RAW)."""
        draft_id = str(args["draftId"])
        assert draft_id in self.drafts and draft_id not in self.sent
        self.sent.append(draft_id)
        draft = self.drafts[draft_id]
        sent_id = f"sent-{draft_id}"
        files = []
        for n, a in enumerate(draft.get("attachments") or []):
            data = str(a.get("content") or "")
            files.append({"id": f"ANGjdJ-s{n}", "partId": str(n + 1),
                          "filename": str(a.get("filename") or ""),
                          "mimeType": str(a.get("mimeType") or "application/octet-stream"),
                          "_data": base64.b64decode(data + "=" * (-len(data) % 4))})  # fmt: skip
        thread_id = str(draft.get("threadId") or f"t-{sent_id}")
        self.add_message(thread_id, {
            "id": sent_id, "subject": str(draft.get("subject") or ""), "sender": "owner@example.org",
            "toRecipients": list(draft.get("to") or []), "ccRecipients": list(draft.get("cc") or []),
            "snippet": str(draft.get("body") or "")[:100], "plaintextBody": str(draft.get("body") or ""),
            "htmlBody": "", "attachments": files, "labelIds": ["SENT"], "_epoch": self.now.timestamp(),
        })  # fmt: skip
        return {"id": sent_id, "threadId": thread_id, "labelIds": ["SENT"]}

    def tool_trash_message(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"id": args["messageId"], "labelIds": ["TRASH"]}

    # --- Calendar ---------------------------------------------------------------------------------------

    def tool_list_calendars(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"calendars": self.calendars}

    def tool_list_events(self, args: dict[str, Any]) -> dict[str, Any]:
        start, end = datetime.fromisoformat(args["startTime"]), datetime.fromisoformat(args["endTime"])
        size = min(int(args.get("pageSize") or 100), self.page_size["list_events"])
        inside = [e for e in self.events.get(args["calendarId"], []) if _overlaps(e, start, end)]
        offset = int(args.get("pageToken") or 0)
        body: dict[str, Any] = {"events": inside[offset : offset + size]}
        if offset + size < len(inside):
            body["nextPageToken"] = str(offset + size)
        return body

    def _event(self, calendar_id: str, event_id: str) -> dict[str, Any] | None:
        return next((e for e in self.events.get(calendar_id, []) if e["id"] == event_id), None)

    def tool_get_event(self, args: dict[str, Any]) -> dict[str, Any]:
        event = self._event(str(args["calendarId"]), str(args["eventId"]))
        if event is None or event.get("status") == "cancelled":
            raise _NotFound()
        return dict(event)

    def touch(self, event: dict[str, Any]) -> None:
        """Someone (or Pisa) changed the event: Google stamps a new `updated`."""
        self._ids += 1
        event["updated"] = f"2026-10-20T10:{self._ids % 60:02d}:00.000Z"
        if "etag" in event:  # Google's own etag changes with every change
            event["etag"] = f'"{3400000000 + self._ids}"'

    def tool_create_event(self, args: dict[str, Any]) -> dict[str, Any]:
        self._ids += 1
        event = {
            "id": f"mcpev{self._ids}", "summary": args["summary"], "status": "confirmed",
            "start": {"dateTime": args["startTime"]}, "end": {"dateTime": args["endTime"]},
            "organizer": {"email": "owner@example.org", "self": True}, "eventType": "DEFAULT",
        }  # fmt: skip
        if args.get("location"):
            event["location"] = args["location"]
        self.touch(event)
        self.events.setdefault(str(args["calendarId"]), []).append(event)
        return dict(event)

    def tool_update_event(self, args: dict[str, Any]) -> dict[str, Any]:
        event = self._event(str(args["calendarId"]), str(args["eventId"]))
        assert event is not None
        if args.get("startTime"):
            event["start"] = {"dateTime": args["startTime"]}
        if args.get("endTime"):
            event["end"] = {"dateTime": args["endTime"]}
        for key in ("status", "summary", "location"):
            if key in args:
                event[key] = args[key]
        self.touch(event)
        return dict(event)

    def tool_delete_event(self, args: dict[str, Any]) -> dict[str, Any]:
        event = self._event(str(args["calendarId"]), str(args["eventId"]))
        if event is not None:
            event["status"] = "cancelled"
            self.touch(event)
        return {}


def _decoded(value: str | None) -> str | None:
    """A header's value, its `=?base64?...?=` sentinel decoded."""
    if value is not None and value.startswith("=?base64?") and value.endswith("?="):
        return base64.b64decode(value[len("=?base64?") : -2]).decode()
    return value


class _NotFound(Exception):
    pass


# Google's Gmail MCP server, as its tool reference documents it (each page read 2026-12-01; "Last updated"
# on the page in brackets), https://developers.google.com/workspace/gmail/api/reference/mcp/tools_list/<tool>:
# get_message [2026-11-26], get_thread [2026-11-26], search_threads [2026-11-26], get_draft [2026-11-24],
# list_drafts, create_draft [2026-11-24], update_draft [2026-11-26], send_message [2026-11-26], trash_message.
# A tool's input fields and the required ones. `messageFormat` is the MessageFormat enum: get_message's and
# get_draft's list RAW, get_thread's does not.
GMAIL_INPUT: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "search_threads": (frozenset({"pageSize", "pageToken", "query", "includeTrash", "view"}), frozenset()),
    "get_thread": (frozenset({"threadId", "messageFormat"}), frozenset({"threadId"})),
    "get_message": (frozenset({"messageId", "messageFormat"}), frozenset({"messageId"})),
    "get_draft": (frozenset({"draftId", "messageFormat"}), frozenset({"draftId"})),
    "list_drafts": (frozenset({"pageSize", "pageToken", "query", "view"}), frozenset()),
    "send_message": (frozenset({"to", "cc", "bcc", "subject", "body", "htmlBody", "attachments",
                                "includeSignature", "draftId", "replyToMessageId", "replyThreadId"}),
                     frozenset()),
    "trash_message": (frozenset({"messageId"}), frozenset({"messageId"})),
}  # fmt: skip
MESSAGE_FORMATS = frozenset({"MESSAGE_FORMAT_UNSPECIFIED", "MINIMAL", "FULL_CONTENT", "METADATA_ONLY",
                             "PLAIN_TEXT"})  # fmt: skip
FORMATS = {"get_thread": MESSAGE_FORMATS, "get_message": MESSAGE_FORMATS | {"RAW"},
           "get_draft": MESSAGE_FORMATS | {"RAW"}}  # fmt: skip
THREAD_VIEWS = frozenset({"THREAD_VIEW_UNSPECIFIED", "THREAD_VIEW_METADATA_ONLY", "THREAD_VIEW_MINIMAL",
                          "THREAD_VIEW_IDS_ONLY", "THREAD_VIEW_SUMMARY"})  # fmt: skip
# A message's fields by format (the MessageFormat enum's entries), and the output-only fields FULL_CONTENT's
# "all populated fields" may also carry (its list names none of them: `full_fields`).
_MINIMAL = ("id", "snippet", "subject", "sender", "toRecipients", "ccRecipients", "bccRecipients", "date",
            "labelIds", "viewUrl", "addressDisplayNames")  # fmt: skip
LISTED: dict[str, tuple[str, ...]] = {
    "MINIMAL": _MINIMAL,
    "METADATA_ONLY": tuple(k for k in _MINIMAL if k not in ("subject", "snippet")),
    "PLAIN_TEXT": (*_MINIMAL, "plaintextBody", "attachmentIds", "attachments"),
    "MESSAGE_FORMAT_UNSPECIFIED": (*_MINIMAL, "plaintextBody", "attachmentIds", "attachments"),
    "FULL_CONTENT": (*_MINIMAL, "plaintextBody", "htmlBody", "attachmentIds", "attachments"),
}
OUTPUT_ONLY = ("threadId", "historyId", "internalDate", "sizeEstimate")


def invalid_input(tool: str, arguments: dict[str, Any]) -> str | None:
    """Why Google's documented input schema refuses this call (None: it takes it)."""
    if tool in DRAFT_INPUT:
        return invalid_draft_input(tool, arguments)
    if tool not in GMAIL_INPUT:
        return None
    fields, required = GMAIL_INPUT[tool]
    if unknown := sorted(set(arguments) - fields):
        return f"unknown field {unknown[0]}"
    if missing := sorted(required - {k for k, v in arguments.items() if v}):
        return f"{missing[0]} is required"
    form = arguments.get("messageFormat")
    if form is not None and form not in FORMATS.get(tool, frozenset()):
        return "messageFormat is not one of the tool's formats"
    if tool == "search_threads" and arguments.get("view") not in (None, *THREAD_VIEWS):
        return "view is not a ThreadView"
    return None


# The input schemas of the draft writes, as Google's Gmail MCP tool reference documents them (updated
# 2026-11-24): https://developers.google.com/workspace/gmail/api/reference/mcp/tools_list/create_draft and
# .../tools_list/update_draft. Each address "MUST be a valid plain email address (e.g.,
# "user@example.com")"; an Attachment is filename, mimeType, content ("Required. The base64-encoded
# content"), inline (and `id`, output only). No thread id: a reply is threaded by `replyToMessageId`.
DRAFT_INPUT = {
    "create_draft": {"to", "cc", "bcc", "subject", "body", "htmlBody", "replyToMessageId", "attachments",
                     "includeSignature"},
    "update_draft": {"draftId", "to", "cc", "bcc", "subject", "body", "htmlBody", "attachments"},
}  # fmt: skip
ATTACHMENT_INPUT = {"filename", "mimeType", "content", "inline"}
PLAIN_ADDRESS = re.compile(r"[^\s@<>(),;:\"\[\]]+@[^\s@<>(),;:\"\[\]]+\.[^\s@<>(),;:\"\[\]]+")


def invalid_draft_input(tool: str, arguments: dict[str, Any]) -> str | None:
    """Why Google's schema refuses this draft write (None: it takes it)."""
    if tool not in DRAFT_INPUT:
        return None
    if unknown := sorted(set(arguments) - DRAFT_INPUT[tool]):
        return f"unknown field {unknown[0]}"
    for key in ("to", "cc", "bcc"):
        for address in arguments.get(key) or []:
            if not isinstance(address, str) or not PLAIN_ADDRESS.fullmatch(address):
                return f"{key} is not a plain email address"
    for attachment in arguments.get("attachments") or []:
        if unknown := sorted(set(attachment) - ATTACHMENT_INPUT):
            return f"unknown attachment field {unknown[0]}"
        try:
            base64.b64decode(str(attachment["content"]), validate=True)
        except (KeyError, ValueError):
            return "attachment content is required, in base64"
    return None


def _overlaps(event: dict[str, Any], start: datetime, end: datetime) -> bool:
    def moment(value: dict[str, str]) -> datetime:
        return datetime.fromisoformat(value.get("dateTime") or value["date"] + "T00:00:00+00:00")

    return moment(event["end"]) > start and moment(event["start"]) < end
