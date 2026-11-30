"""Google API failures, each naming the real cause (never a token or a secret)."""

import re
from typing import Any

import httpx

from pisa.failures import redact

_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_.]{0,63}")  # a code Google names (invalid_grant, SERVICE_DISABLED)
OTHER = "other"  # what a log says for a "code" that is not one: Google's words are never logged


class ConnectorError(Exception):
    """A Google call failed. `auth` is True when the saved authorization itself is no longer accepted.
    `error_code`: Google's own error code (OAuth's `error`), for the log; never its description."""

    def __init__(
        self, message: str, status: int | None = None, *, auth: bool = False, error_code: str | None = None
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.auth = auth
        self.error_code = error_code


def _code(value: Any) -> str | None:
    if value is None or value == "":
        return None
    return value if isinstance(value, str) and _CODE.fullmatch(value) else OTHER


def log_code(value: Any) -> str:
    """What a log may say for a cause: a code-shaped value as it is, anything else "other" (never words)."""
    return _code(value) or OTHER


def _body(response: httpx.Response) -> dict[str, Any]:
    try:
        body: Any = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def oauth_error(response: httpx.Response) -> str | None:
    """An OAuth endpoint's `error` code ("invalid_grant"), never its `error_description` (free text)."""
    error = _body(response).get("error")
    return _code(error) if not isinstance(error, dict) else None


def api_error_codes(response: httpx.Response) -> tuple[str | None, str | None]:
    """A Google API error's codes: its `reason` (the `ErrorInfo` detail's, else the first of `errors`) and its
    `error.status` ("PERMISSION_DENIED"). Never its `message` or its metadata."""
    error = _body(response).get("error")
    if not isinstance(error, dict):
        return None, None
    reason: Any = None
    for found in [*(error.get("details") or []), *(error.get("errors") or [])]:
        if isinstance(found, dict) and found.get("reason"):
            reason = found["reason"]
            break
    return _code(reason), _code(error.get("status"))


class AttachmentWithheld(Exception):
    """Over Google's MCP server an attachment is fetched only for a mail a task points at: not this one (no
    call was made; the bills scan leaves it for later, or for the user to share)."""


def google_reason(response: httpx.Response) -> str:
    """Google's own short explanation from an error body (e.g. "Gmail API has not been used in project…"),
    anything key-like masked."""
    try:
        body: Any = response.json()
    except ValueError:
        return ""
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        text = error.get("message") or error.get("status") or ""
    elif isinstance(error, str):  # OAuth endpoints: {"error": "invalid_grant", "error_description": "…"}
        description = body.get("error_description")
        text = f"{error}: {description}" if isinstance(description, str) and description else error
    else:
        text = ""
    return redact(str(text)).strip().rstrip(".")[:200]


RATE_LIMIT_WAITS_S = (2.0, 5.0, 15.0)  # Google's per-user limits are per second/minute: wait, then retry
RETRY_AFTER_MAX_S = 60.0  # a longer Retry-After is waited this long at most (the round gives up after)


def rate_limited(response: httpx.Response) -> bool:
    """Google throttled the call: 429, or a 403 whose reason names a rate limit or a quota per minute."""
    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    reason = google_reason(response).lower()
    return "rate limit" in reason or "quota exceeded" in reason or "ratelimitexceeded" in reason


def retry_wait(response: httpx.Response, default: float) -> float:
    """How long to wait before the retry: Google's Retry-After seconds (at most `RETRY_AFTER_MAX_S`), else the
    default step."""
    retry_after = response.headers.get("Retry-After", "")
    return min(float(retry_after), RETRY_AFTER_MAX_S) if retry_after.isdigit() else default


def status_error(response: httpx.Response, service: str, *, reason: bool = True) -> ConnectorError:
    """The named error for a failed Google answer (status 400 or more, after the 401 refresh and the
    rate-limit waits): `service` is "Gmail" or "Google Calendar". `reason` False: the status only, never
    the server's own words (the MCP servers': what reaches the model is fixed text)."""
    said = google_reason(response) if reason else ""
    detail = f": {said}" if said else ""
    if response.status_code == 429:
        return ConnectorError(f"Google throttled the {service} calls (HTTP 429{detail}).", 429)
    if response.status_code == 403:
        return ConnectorError(f"Google refused the {service} call (HTTP 403{detail}).", 403)
    return ConnectorError(
        f"The {service} call failed (HTTP {response.status_code}{detail}).", response.status_code
    )
