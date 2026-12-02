"""A client for Google's Workspace MCP servers (Streamable HTTP, JSON-RPC 2.0): `initialize`, `tools/list`,
`tools/call`, with the bearer token, one retry with a fresh token on 401, waits on the rate limits, the daily
request count, and the same named `ConnectorError`s as the REST client.

The replies come as one JSON body or as a server-sent event stream; the session id the server gives at
`initialize` is carried on every call, and a session the server forgot (404) is opened again once.
A tool the server does not offer is a named error, never an empty result.

**Google's approval prompt** (MCP form elicitation; Google's guide: the server answers a call that needs the
user's confirmation with an approval request, and the client calls again with the person's answer and the
request's `requestState`). UNVERIFIED against the server (no test account yet): the shape read here is the
multi-round-trip one, a result with `inputRequests` (an `elicitation/create` form whose one field is the
choice, `approval_choice`) and `requestState`, answered by the same `tools/call` with `inputResponses` and
`requestState`. Any call can meet one; it raises `ApprovalRequired`. **Pisa never answers it by itself**: only
`relay` sends an answer, and only the person's (the caller passes their tap). A prompt of another shape (a URL
elicitation, a server request inside the event stream, which can't be held open while the person decides) is
`ApprovalRequired` with no prompt: never answered, the caller falls back.
"""

import asyncio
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
PROTOCOL_VERSION = "2025-06-18"
RECONNECT = "Connect Google again to keep mail and calendar in sync."  # the OAuth client is not an agent's
APPROVAL_NEEDED = "Google asks for the user's approval before this call."
CHOICE_FIELD = "approval_choice"  # the form's one field (Google's elicitation guide; UNVERIFIED)
URL_ELICITATION_REQUIRED = -32042  # MCP's error for a URL elicitation: never followed by Pisa
# the exact values of Google's choices (UNVERIFIED: Google's elicitation guide; a prompt offering neither is
# shown without that choice, and one Pisa can't place is never answered with it)
ONCE: frozenset[str] = frozenset({"allow_once"})
SAVED: frozenset[str] = frozenset({"allow_always"})
# the only calls a saved approval (Google keeps it 90 days) may cover: the reads Pisa's background sync and
# reconcile make. Never a write or a send: those need the person's fresh answer every time.
READ_TOOLS: frozenset[str] = frozenset({
    "search_threads", "get_thread", "list_calendars", "list_events",
})  # fmt: skip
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

    def choice(self, kind: Literal["once", "saved"]) -> str | None:
        """The value of Google's "allow once" choice, or of the one that saves the approval (Google: saved
        approvals expire after 90 days), matched exactly against the values Google's form offers (`ONCE`,
        `SAVED`), never by a word in a label. None when the prompt offers none, offers two, or the kind is
        `saved` and the prompt's call is not one of the reads a saved approval may cover (`READ_TOOLS`)."""
        known = ONCE if kind == "once" else SAVED
        if kind == "saved" and self.tool not in READ_TOOLS:
            return None
        found = [value for value, _ in self.choices if value in known]
        return found[0] if len(found) == 1 else None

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
    """The person's own answer to a prompt: `choice` is one of the prompt's values, or None for their "no".
    Made only where the person answered (a tap on the card, the app's prompt route), never by code."""

    prompt: GooglePrompt
    choice: str | None
    by: str = field(default="tap")


class ApprovalRequired(ConnectorError):
    """Google holds the call until the person answers its approval prompt. `prompt` None: a prompt Pisa can't
    show and hold (another shape): never answered, the caller falls back."""

    def __init__(self, prompt: GooglePrompt | None, service: str) -> None:
        super().__init__(APPROVAL_NEEDED, 428)
        self.prompt = prompt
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
        self._session: str | None = None
        self._tools: frozenset[str] | None = None
        self._inputs: dict[str, frozenset[str]] = {}  # a tool's argument names, from its input schema
        self._lock = asyncio.Lock()  # one initialize at a time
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
                        self._inputs[str(tool["name"])] = (
                            frozenset(props) if isinstance(props, dict) else frozenset()
                        )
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

    async def relay(self, answer: PersonAnswer, *, write: bool = True) -> dict[str, Any]:
        """The same call again, carrying the person's answer to Google's prompt (their choice, or their no as
        `decline`). The only place an answer reaches Google: it is never made up here."""
        prompt = answer.prompt
        if answer.choice is not None and answer.choice not in {v for v, _ in prompt.choices}:
            raise ConnectorError("That is not one of the choices Google offered.")
        if (
            answer.choice is not None
            and answer.choice not in ONCE
            and answer.choice != prompt.choice("saved")
        ):
            raise ConnectorError("Pisa passes on only Google's allow once, or a saved approval for a read.")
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
        return await self._call(prompt.tool, params, write=write)

    async def _call(
        self, tool: str, params: dict[str, Any], *, write: bool, limit: int | None = None
    ) -> dict[str, Any]:
        await self.require(tool)
        if self._budget is not None:
            await self._budget.charge(tool, write=write)
        try:
            result = await self._rpc("tools/call", params, limit=limit)
        except ConnectorError as err:
            if not isinstance(err, ApprovalRequired):
                external_failure(self._log_name, f"tools/call {tool}", err.status, err.message)
            raise
        if _asks(result) or _asks(result.get("structuredContent")):
            raise ApprovalRequired(_prompt(tool, dict(params.get("arguments") or {}), result), self._service)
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

    async def _ensure(self) -> None:
        async with self._lock:
            if self._session is not None:
                return
            await self._initialize()

    async def _initialize(self) -> None:
        body = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "pisa", "version": __version__},
        }
        response = await self._exchange(self._message("initialize", body), session=False)
        # a server that keeps no session sends no id: the calls then carry none
        self._session = response.headers.get("Mcp-Session-Id") or ""
        self._read(response, self._next_id)
        await self._exchange({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _message(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        return {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}

    async def _rpc(self, method: str, params: dict[str, Any], *, limit: int | None = None) -> dict[str, Any]:
        await self._ensure()
        message = self._message(method, params)
        response = await self._exchange(message, limit=limit)
        return self._read(response, message["id"])

    async def _exchange(
        self, message: dict[str, Any], *, session: bool = True, limit: int | None = None
    ) -> httpx.Response:
        """One POST with the token refresh, the rate-limit waits and the named errors; a forgotten session is
        opened again once."""
        cap = MAX_RESPONSE_BYTES if limit is None else limit
        response = await self._post(message, force=False, session=session, limit=cap)
        for wait in RATE_LIMIT_WAITS_S:
            if not rate_limited(response):
                break
            await self._sleep(retry_wait(response, wait))
            response = await self._post(message, force=False, session=session, limit=cap)
        if response.status_code == 401:
            response = await self._post(message, force=True, session=session, limit=cap)
            if response.status_code == 401:
                raise ConnectorError(
                    f"Google rejected Pisa's access to {self._service} (HTTP 401).", 401, auth=True
                )
        if response.status_code == 404 and session and self._session:
            self._session = None  # the server forgot it: open one again, then the same call
            await self._ensure()
            response = await self._post(message, force=False, session=session, limit=cap)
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

    async def _post(
        self, message: dict[str, Any], *, force: bool, session: bool, limit: int = MAX_RESPONSE_BYTES
    ) -> httpx.Response:
        token = await self._token(force)
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
        }
        if session and self._session:
            headers["Mcp-Session-Id"] = self._session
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
    if "text/event-stream" in response.headers.get("content-type", ""):
        found: dict[str, Any] | None = None
        asked: dict[str, Any] | None = None
        for block in response.text.replace("\r\n", "\n").split("\n\n"):
            data = "\n".join(line[5:].lstrip() for line in block.split("\n") if line.startswith("data:"))
            try:
                event = json.loads(data) if data else None
            except ValueError:
                continue
            if isinstance(event, dict) and ("result" in event or "error" in event):
                found = event
                if event.get("id") == rid:
                    return event
            elif isinstance(event, dict) and event.get("method") == "elicitation/create" and found is None:
                asked = event  # a server request, never answered by Pisa (unless the result follows)
        return found if found is not None else asked
    try:
        body: Any = response.json()
    except ValueError:
        return None
    if isinstance(body, list):  # a batch: the answer to this request
        body = next((b for b in body if isinstance(b, dict) and b.get("id") == rid), None)
    return body if isinstance(body, dict) else None


def _asks(result: Any) -> bool:
    """The result is Google's approval request, not the tool's answer."""
    return isinstance(result, dict) and (
        bool(result.get("inputRequests")) or result.get("resultType") in ("input_required", "inputRequired")
    )


def _prompt(tool: str, arguments: dict[str, Any], result: dict[str, Any]) -> GooglePrompt | None:
    """The approval request read as a prompt Pisa can show: one form elicitation with a choice field and a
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
    title = str(params.get("title") or schema.get("title") or "")
    message = str(params.get("message") or "")
    return GooglePrompt(
        tool, arguments, str(key), state, title[:300], message[:2000], tuple(choices), str(name)
    )
