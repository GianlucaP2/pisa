"""A client for Google's Workspace MCP servers (MCP 2026-07-28, Streamable HTTP, JSON-RPC 2.0, stateless):
`tools/list`, `tools/call`, with the bearer token, one retry with a fresh token on 401, waits on the rate
limits, the daily request count, and the same named `ConnectorError`s as the REST client.

**Stateless** (D-122: no compatibility path for the older protocol): no `initialize`, no session id. Every
POST carries `MCP-Protocol-Version: 2026-07-28` (equal to the body's `_meta` protocol version), `Mcp-Method`
(the body's method), for `tools/call` `Mcp-Name` (the tool), and `Mcp-Param-{X}` for each argument whose
input schema property has `x-mcp-header: X` (read from `tools/list`); a value that is not header-safe goes
as `=?base64?...?=` (`header_value`). Every request's `params._meta` names the protocol version, pisa
(`clientInfo`) and its one capability, form elicitation. A header the server refuses is HTTP 400 with
-32020 (HeaderMismatch); a missing capability -32021: both are failed calls, never a reconnect.
The replies come as one JSON body or as a server-sent event stream. A tool the server does not offer is a
named error, never an empty result.

**Google's approval prompt** (as the owner's Gmail server sends it, 2026-12): a `tools/call` result with
`resultType: "input_required"`, `inputRequests.approval_choice` (an `elicitation/create` form whose one
field, `approval_choice`, is an `enum` of Google's choices: ALLOW_ONCE, ALLOW_TOOL_ALWAYS,
ALLOW_RESOURCE_ALWAYS, ALLOW_AUDIENCE_ALWAYS, ALLOW_OWNER_ALWAYS, DENY_ONCE) and an opaque `requestState`.
It raises `ApprovalRequired`. The answer is the same `tools/call` (same name and arguments) with
`requestState` and `inputResponses.approval_choice = {action: accept, content: {approval_choice: <value>}}`.
**pisa never answers it by itself**: only `relay` sends an answer, and only the person's (the caller passes
their tap). Of Google's choices pisa passes on ALLOW_ONCE, DENY_ONCE, and ALLOW_TOOL_ALWAYS for the two
background reads only (`SAVED_TOOLS`), each only when Google's form offers it. A prompt of another shape
(a URL elicitation, a server request inside the event stream) is `ApprovalRequired` with no prompt: never
answered, the caller falls back.
"""

import asyncio
import base64
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx

from pisa import __version__
from pisa.connectors.google.api import TokenProvider
from pisa.connectors.google.errors import (
    RATE_LIMIT_WAITS_S,
    ConnectorError,
    api_error_codes,
    google_reason,
    log_code,
    rate_limited,
    retry_wait,
    status_error,
)
from pisa.connectors.google.mcp_budget import McpBudget
from pisa.failures import external_failure
from pisa.logging import get_logger

GMAIL_ENDPOINT = "https://gmailmcp.googleapis.com/mcp/v1"
CALENDAR_ENDPOINT = "https://calendarmcp.googleapis.com/mcp/v1"
PROTOCOL_VERSION = "2026-07-28"
META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CLIENT = "io.modelcontextprotocol/clientInfo"
META_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
HEADER_MISMATCH = -32020  # a header missing or not matching the body (HTTP 400)
MISSING_CAPABILITY = -32021  # a capability the call needs that the client did not declare
RECONNECT = "Connect Google again to keep mail and calendar in sync."  # the OAuth client is not an agent's
APPROVAL_NEEDED = "Google asks for the user's approval before this call."
CHOICE_FIELD = "approval_choice"  # the form's one field, as Google's server sends it
URL_ELICITATION_REQUIRED = -32042  # MCP's error for a URL elicitation: never followed by pisa
# the values of Google's choices pisa may pass on, exactly as its form's enum names them
ALLOW_ONCE = "ALLOW_ONCE"
ALLOW_TOOL_ALWAYS = "ALLOW_TOOL_ALWAYS"  # Google keeps it 90 days
DENY_ONCE = "DENY_ONCE"
# the only calls a saved approval may cover: the reads pisa's background mail sync makes. Never a write or a
# send: those need the person's fresh answer every time.
SAVED_TOOLS: frozenset[str] = frozenset({"search_threads", "get_thread"})
# the tools pisa calls that only read; any other tool is a write for the daily budget (matched exactly)
READ_TOOLS: frozenset[str] = frozenset(
    {"list_calendars", "list_events", "get_event", "search_threads", "get_thread", "get_message", "get_draft",
     "list_drafts"}
)  # fmt: skip
MAX_RESPONSE_BYTES = 8 * 1024 * 1024  # any reply larger than this is refused before it is parsed
TOOLS_PAGES_MAX = 10  # `tools/list` pages: a cursor that never ends stops here
# Google's refusal of the client itself (an OAuth client not marked for an agent, the MCP API not enabled in
# its project, a token without the scope): the user connects again, no call is retried. A 403 is one unless
# it is a limit; a 400 is one only by these codes (any other 400 is a failed call).
_REFUSED_STATUSES = frozenset({"PERMISSION_DENIED", "FAILED_PRECONDITION", "UNAUTHENTICATED"})
_REFUSED_REASONS = frozenset({"SERVICE_DISABLED", "ACCESS_TOKEN_SCOPE_INSUFFICIENT", "CONSUMER_INVALID"})
_log = get_logger("pisa.google_mcp")


@dataclass(frozen=True)
class GooglePrompt:
    """Google's approval prompt for one call, as the server asked it: what the person reads (`title`,
    `message`: Google's own words) and may choose (`choices`: (value, label)), and what the answer must carry
    back (`key`, `request_state`, bound by Google to the exact call). No secret, no token."""

    tool: str
    arguments: dict[str, Any]
    key: str
    request_state: str
    title: str
    message: str
    choices: tuple[tuple[str, str], ...]
    field: str = CHOICE_FIELD

    def choice(self, kind: Literal["once", "saved", "no"]) -> str | None:
        """Google's value for the person's choice, only when Google's form offers it: "once" ALLOW_ONCE,
        "no" DENY_ONCE, "saved" ALLOW_TOOL_ALWAYS (Google keeps it 90 days) and only for a prompt whose call
        is one of `SAVED_TOOLS`. Matched exactly against the form's values, never by a word in a label."""
        if kind == "saved" and self.tool not in SAVED_TOOLS:
            return None
        value = {"once": ALLOW_ONCE, "saved": ALLOW_TOOL_ALWAYS, "no": DENY_ONCE}[kind]
        return value if value in {v for v, _ in self.choices} else None

    def as_json(self) -> dict[str, Any]:
        return {"tool": self.tool, "arguments": self.arguments, "key": self.key,
                "request_state": self.request_state, "title": self.title, "message": self.message,
                "choices": [list(c) for c in self.choices], "field": self.field}  # fmt: skip

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "GooglePrompt":
        return cls(
            str(data["tool"]), dict(data.get("arguments") or {}), str(data["key"]),
            str(data["request_state"]), str(data.get("title") or ""), str(data.get("message") or ""),
            tuple((str(v), str(n)) for v, n in data.get("choices") or []),
            str(data.get("field") or CHOICE_FIELD),
        )  # fmt: skip


@dataclass(frozen=True)
class PersonAnswer:
    """The person's own answer to a prompt: `choice` is one of the prompt's values (DENY_ONCE their "no"),
    or None to dismiss it (`decline`, no content).
    Made only where the person answered (a tap on the card, the app's prompt route), never by code."""

    prompt: GooglePrompt
    choice: str | None
    by: str = field(default="tap")


class ApprovalRequired(ConnectorError):
    """Google holds the call to `tool` until the person answers its approval prompt. `prompt` None: a prompt
    pisa can't show and hold (another shape): never answered, the caller falls back."""

    def __init__(self, prompt: GooglePrompt | None, service: str, tool: str = "") -> None:
        super().__init__(APPROVAL_NEEDED, 428)
        self.prompt = prompt
        self.tool = tool
        self.service = service


class TooLarge(ConnectorError):
    """The server's reply is larger than Pisa reads: refused before it is parsed (nothing of it is used)."""

    def __init__(self, service: str, limit: int) -> None:
        super().__init__(
            f"{service} sent a reply larger than Pisa reads ({_mb(limit)} MB): nothing of it was used.", 413
        )
        self.limit = limit


def _mb(size: int) -> str:
    return f"{size / (1024 * 1024):.0f}"


_DECODED = {"content-encoding", "content-length", "transfer-encoding"}  # the body is kept decoded


class McpClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        token: TokenProvider,
        *,
        endpoint: str,
        service: str,
        budget: McpBudget | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._http = http
        self._token = token
        self._endpoint = endpoint
        self._service = service  # "Gmail" | "Google Calendar", for messages
        self._budget = budget
        self._sleep = sleep
        self._tools: frozenset[str] | None = None
        self._inputs: dict[str, frozenset[str]] = {}  # a tool's argument names, from its input schema
        # a tool's arguments that go as headers: {argument: X of `Mcp-Param-X`} (`x-mcp-header`)
        self._headers: dict[str, dict[str, str]] = {}
        self._next_id = 0

    # --- the tools the server offers ----------------------------------------------------------------------

    async def tools(self) -> frozenset[str]:
        """The names the server offers: asked once per client, then kept."""
        if self._tools is None:
            names: set[str] = set()
            params: dict[str, Any] = {}
            for _ in range(TOOLS_PAGES_MAX):
                result = await self._rpc("tools/list", params)
                for tool in result.get("tools") or []:
                    if isinstance(tool, dict) and tool.get("name"):
                        names.add(str(tool["name"]))
                        schema = tool.get("inputSchema")
                        props = schema.get("properties") if isinstance(schema, dict) else None
                        props = props if isinstance(props, dict) else {}
                        self._inputs[str(tool["name"])] = frozenset(props)
                        self._headers[str(tool["name"])] = {
                            str(arg): spec["x-mcp-header"]
                            for arg, spec in props.items()
                            if isinstance(spec, dict) and _token(spec.get("x-mcp-header"))
                        }
                cursor = result.get("nextCursor")
                if not cursor:
                    break
                params = {"cursor": cursor}
            else:
                raise ConnectorError(f"{self._service} listed its tools without end: nothing was called.")
            self._tools = frozenset(names)
        return self._tools

    async def accepts(self, tool: str, argument: str) -> bool:
        """The tool's input schema, as the server lists it, names this argument."""
        await self.tools()
        return argument in self._inputs.get(tool, frozenset())

    async def require(self, *tools: str) -> None:
        """Raises a named error for the first of `tools` the server no longer offers."""
        offered = await self.tools()
        for tool in tools:
            if tool not in offered:
                server = "Gmail" if self._service == "Gmail" else "Calendar"
                raise ConnectorError(f"Google's {server} server no longer offers `{tool}`.")

    async def call(
        self, tool: str, arguments: dict[str, Any], *, write: bool = False, limit: int | None = None
    ) -> dict[str, Any]:
        """One `tools/call`, counted against the day first (a read that would pass 90 % of it raises
        `DailyLimit`). Returns the tool's structured result; raises `ApprovalRequired` when Google holds it
        for the person's approval (never answered here). `limit`: the reply's largest size in bytes
        (`MAX_RESPONSE_BYTES` by default); a larger one is refused (`TooLarge`) before it is read whole."""
        return await self._call(tool, {"name": tool, "arguments": arguments}, write=write, limit=limit)

    async def relay(self, answer: PersonAnswer) -> dict[str, Any]:
        """The same call again, carrying the person's answer to Google's prompt (their choice, or their no as
        `decline`). The only place an answer reaches Google: it is never made up here. It is counted by the
        prompt's own tool: a read tool is a read, any other a write."""
        prompt = answer.prompt
        if answer.choice is not None and answer.choice not in {v for v, _ in prompt.choices}:
            raise ConnectorError("That is not one of the choices Google offered.")
        passed = {ALLOW_ONCE, DENY_ONCE} | ({ALLOW_TOOL_ALWAYS} if prompt.choice("saved") else set())
        if answer.choice is not None and answer.choice not in passed:
            raise ConnectorError(
                "pisa passes on only Google's allow once, its no, or a saved approval for a read."
            )
        response: dict[str, Any] = (
            {"action": "accept", "content": {prompt.field: answer.choice}}
            if answer.choice is not None
            else {"action": "decline"}
        )
        params = {
            "name": prompt.tool,
            "arguments": prompt.arguments,
            "inputResponses": {prompt.key: response},
            "requestState": prompt.request_state,
        }
        return await self._call(prompt.tool, params, write=prompt.tool not in READ_TOOLS)

    async def _call(
        self, tool: str, params: dict[str, Any], *, write: bool, limit: int | None = None
    ) -> dict[str, Any]:
        await self.require(tool)
        if self._budget is not None:
            await self._budget.charge(tool, write=write)
        try:
            result = await self._rpc("tools/call", params, limit=limit)
        except ConnectorError as err:
            if isinstance(err, ApprovalRequired):
                err.tool = tool  # asked outside a result (in the stream, a URL): the call's own tool
            else:
                external_failure(self._log_name, f"tools/call {tool}", err.status, err.message)
            raise
        if _asks(result) or _asks(result.get("structuredContent")):
            asked = _prompt(tool, dict(params.get("arguments") or {}), result)
            raise ApprovalRequired(asked, self._service, tool)
        return self._content(tool, result)

    @property
    def _log_name(self) -> str:
        return "gmail" if self._service == "Gmail" else "google_calendar"

    def _content(self, tool: str, result: dict[str, Any]) -> dict[str, Any]:
        structured = result.get("structuredContent")
        text = next(
            (
                str(c["text"])
                for c in result.get("content") or []
                if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str)
            ),
            "",
        )
        if result.get("isError"):
            code, error_status = _tool_error_codes(structured)
            _log.warning(  # a failure Google answers with HTTP 200: its codes only, never its text
                "google_mcp_tool_error",
                service=self._log_name,
                tool=tool,
                code=code,
                error_status=error_status,
            )
            if _agentic(text):
                raise ConnectorError(RECONNECT, 403, auth=True)
            # the server's own words never reach the model: fixed text, the tool's name
            status = 404 if "not found" in text.lower() else None
            raise ConnectorError(f"The {self._service} call failed ({tool}).", status)
        if isinstance(structured, dict):
            return structured
        try:
            body: Any = json.loads(text) if text else {}
        except ValueError:
            raise ConnectorError(f"{self._service} returned a response that is not JSON.") from None
        if not isinstance(body, dict):
            raise ConnectorError(f"{self._service} returned an unexpected response.")
        return body

    # --- the protocol -------------------------------------------------------------------------------------

    def _message(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        meta = {
            META_VERSION: PROTOCOL_VERSION,
            META_CLIENT: {"name": "pisa", "version": __version__},
            META_CAPABILITIES: {"elicitation": {"form": {}}},
        }
        return {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": {**params, "_meta": meta}}

    async def _rpc(self, method: str, params: dict[str, Any], *, limit: int | None = None) -> dict[str, Any]:
        message = self._message(method, params)
        response = await self._exchange(message, limit=limit)
        return self._read(response, message["id"])

    async def _exchange(self, message: dict[str, Any], *, limit: int | None = None) -> httpx.Response:
        """One POST with the token refresh, the rate-limit waits and the named errors."""
        cap = MAX_RESPONSE_BYTES if limit is None else limit
        response = await self._post(message, force=False, limit=cap)
        for wait in RATE_LIMIT_WAITS_S:
            if not rate_limited(response):
                break
            await self._sleep(retry_wait(response, wait))
            response = await self._post(message, force=False, limit=cap)
        if response.status_code == 401:
            response = await self._post(message, force=True, limit=cap)
            if response.status_code == 401:
                raise ConnectorError(
                    f"Google rejected Pisa's access to {self._service} (HTTP 401).", 401, auth=True
                )
        if response.status_code == 400 and (code := _rpc_code(response)) in (
            HEADER_MISMATCH,
            MISSING_CAPABILITY,
        ):  # the protocol's own refusal: a failed call, its code only
            _log.warning("google_mcp_protocol_refused", service=self._log_name, code=code)
            raise ConnectorError(f"The {self._service} call failed (code {code}).", 400)
        if response.status_code in (400, 403):
            reason, error_status = api_error_codes(response)  # Google's codes; its message is never logged
            _log.warning(
                "google_mcp_refused", service=self._log_name, status=response.status_code, reason=reason,
                error_status=error_status,
            )  # fmt: skip
            if _client_refused(response, reason, error_status):
                raise ConnectorError(RECONNECT, response.status_code, auth=True)
        if response.status_code >= 400:
            raise status_error(response, self._service, reason=False)
        return response

    def _protocol_headers(self, message: dict[str, Any]) -> dict[str, str]:
        """MCP 2026-07-28's headers for this request, each matching its body."""
        headers = {"MCP-Protocol-Version": PROTOCOL_VERSION, "Mcp-Method": str(message["method"])}
        if message["method"] == "tools/call":
            params = message["params"]
            tool = str(params["name"])
            headers["Mcp-Name"] = header_value(tool)
            arguments = params.get("arguments") or {}
            for argument, name in self._headers.get(tool, {}).items():
                value = arguments.get(argument)
                if value is not None:
                    headers[f"Mcp-Param-{name}"] = header_value(
                        value if isinstance(value, str) else json.dumps(value)
                    )
        return headers

    async def _post(
        self, message: dict[str, Any], *, force: bool, limit: int = MAX_RESPONSE_BYTES
    ) -> httpx.Response:
        token = await self._token(force)
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **self._protocol_headers(message),
        }
        try:
            async with self._http.stream(
                "POST", self._endpoint, json=message, headers=headers, timeout=60
            ) as response:
                declared = response.headers.get("content-length", "")
                if declared.isdigit() and int(declared) > limit:
                    raise TooLarge(self._service, limit)
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():  # decoded: a compressed bomb is cut here too
                    size += len(chunk)
                    if size > limit:
                        raise TooLarge(self._service, limit)
                    chunks.append(chunk)
        except httpx.HTTPError as exc:
            raise ConnectorError(f"{self._service} is unreachable ({exc.__class__.__name__}).") from None
        kept = [(k, v) for k, v in response.headers.multi_items() if k.lower() not in _DECODED]
        return httpx.Response(
            response.status_code, headers=kept, content=b"".join(chunks), request=response.request
        )

    def _read(self, response: httpx.Response, rid: int) -> dict[str, Any]:
        """The result of the reply to request `rid` (a JSON body or an event stream)."""
        if not response.content:
            return {}
        reply = _reply(response, rid)
        if reply is None:
            raise ConnectorError(f"{self._service} returned a response that is not JSON.")
        if reply.get("method") == "elicitation/create":  # asked inside the stream: can't be held open
            raise ApprovalRequired(None, self._service)
        error = reply.get("error")
        if isinstance(error, dict) and error.get("code") == URL_ELICITATION_REQUIRED:
            raise ApprovalRequired(None, self._service)
        if isinstance(error, dict):  # the server's own words never reach the model: its code only
            code = error.get("code")
            raise ConnectorError(
                f"The {self._service} call failed (code {code if isinstance(code, int) else '?'})."
            )
        result = reply.get("result")
        return result if isinstance(result, dict) else {}


_SENTINEL = ("=?base64?", "?=")


def header_value(value: str) -> str:
    """A value as an HTTP header carries it: as is when it is header-safe (printable ASCII, no space at
    either end, not itself sentinel-shaped), else `=?base64?<base64 of its UTF-8>?=`."""
    safe = (
        value == value.strip()
        and all(0x20 <= ord(c) <= 0x7E for c in value)
        and not (value.startswith(_SENTINEL[0]) and value.endswith(_SENTINEL[1]))
    )
    if safe:
        return value
    return _SENTINEL[0] + base64.b64encode(value.encode()).decode() + _SENTINEL[1]


def _token(name: Any) -> bool:
    """An `x-mcp-header` name usable in `Mcp-Param-{name}` (an HTTP token's letters, digits and hyphens)."""
    return (
        isinstance(name, str) and bool(name) and all(c.isascii() and (c.isalnum() or c == "-") for c in name)
    )


def _rpc_code(response: httpx.Response) -> int | None:
    """The JSON-RPC error code of a refused request's body, if it has one."""
    try:
        body: Any = response.json()
    except ValueError:
        return None
    error = body.get("error") if isinstance(body, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, int) and not isinstance(code, bool) else None


def _client_refused(response: httpx.Response, reason: str | None, error_status: str | None) -> bool:
    """Google refused Pisa's OAuth client or its project, not this one call (see `_REFUSED_STATUSES`)."""
    if response.status_code == 403:
        return not rate_limited(response)
    return (
        error_status in _REFUSED_STATUSES or reason in _REFUSED_REASONS or _agentic(google_reason(response))
    )


def _tool_error_codes(structured: Any) -> tuple[int | None, str | None]:
    """A tool error's own codes, when its structured result carries Google's error model (google.rpc.Status:
    `code`, a number, and `status`, a code such as "INVALID_ARGUMENT"), under `error` or at its top. Never its
    `message` or `details`; a `status` that is not code-shaped is "other". (None, None) when there are none:
    the reference documents no structured error for a tool result."""
    if not isinstance(structured, dict):
        return None, None
    error = structured.get("error")
    found: dict[str, Any] = error if isinstance(error, dict) else structured
    code = found.get("code")
    status = found.get("status")
    return (
        code if isinstance(code, int) and not isinstance(code, bool) else None,
        log_code(status) if status not in (None, "") else None,
    )


def _agentic(text: str) -> bool:
    """Google's refusal of an OAuth client that is not marked for an AI-powered agent."""
    lowered = text.lower()
    return "agentic" in lowered or "ai-powered agent" in lowered or "ai agent" in lowered


def _reply(response: httpx.Response, rid: int) -> dict[str, Any] | None:
    """The reply to request `rid`: the result or error of that id, else a request asked inside the stream;
    a reply of another id is no answer (None)."""
    if "text/event-stream" in response.headers.get("content-type", ""):
        asked: dict[str, Any] | None = None
        for block in response.text.replace("\r\n", "\n").split("\n\n"):
            data = "\n".join(line[5:].lstrip() for line in block.split("\n") if line.startswith("data:"))
            try:
                event = json.loads(data) if data else None
            except ValueError:
                continue
            if isinstance(event, dict) and ("result" in event or "error" in event):
                if event.get("id") == rid:
                    return event
            elif isinstance(event, dict) and event.get("method") == "elicitation/create":
                asked = event  # a server request, never answered by Pisa (unless the result follows)
        return asked
    try:
        body: Any = response.json()
    except ValueError:
        return None
    if isinstance(body, list):  # a batch: the answer to this request
        body = next((b for b in body if isinstance(b, dict) and b.get("id") == rid), None)
    return body if isinstance(body, dict) and body.get("id") == rid else None


def _asks(result: Any) -> bool:
    """The result is Google's approval request, not the tool's answer."""
    return isinstance(result, dict) and (
        bool(result.get("inputRequests")) or result.get("resultType") in ("input_required", "inputRequired")
    )


def _prompt(tool: str, arguments: dict[str, Any], result: dict[str, Any]) -> GooglePrompt | None:
    """The approval request read as a prompt pisa can show: one form elicitation with a choice field and a
    request state. None for any other shape (never guessed at)."""
    body = result if result.get("inputRequests") else result.get("structuredContent") or result
    state = body.get("requestState")
    requests = body.get("inputRequests")
    items = list(requests.items()) if isinstance(requests, dict) else []
    if not isinstance(state, str) or not state or len(items) != 1:
        return None
    key, request = items[0]
    params = request.get("params") if isinstance(request, dict) else None
    if not isinstance(params, dict) or request.get("method", "elicitation/create") != "elicitation/create":
        return None
    if params.get("mode", "form") != "form":
        return None
    schema = params.get("requestedSchema") or {}
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict) or len(properties) != 1:
        return None
    name, spec = next(iter(properties.items()))
    choices: list[tuple[str, str]] = []
    if isinstance(spec, dict):
        for option in spec.get("oneOf") or spec.get("anyOf") or []:
            if isinstance(option, dict) and isinstance(option.get("const"), str):
                choices.append((option["const"], str(option.get("title") or option["const"])))
        names = spec.get("enumNames") or []
        for i, value in enumerate(spec.get("enum") or []):
            if isinstance(value, str):
                choices.append((value, str(names[i]) if i < len(names) else value))
    if not choices:
        return None
    spec_title = spec.get("title") if isinstance(spec, dict) else None
    title = str(params.get("title") or spec_title or schema.get("title") or "")
    message = str(params.get("message") or "")
    return GooglePrompt(
        tool, arguments, str(key), state, title[:300], message[:2000], tuple(choices), str(name)
    )
