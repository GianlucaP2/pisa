"""Google over its Workspace MCP servers, the connection: a draft's attachment as Google's tools take it (and
the mail it becomes, stored with its PDF's metadata), the transport switched under a connected account, an
OAuth client the servers refuse (403, or 400), and what the logs say of a refusal: Google's codes, never its
words. All against `tests/mcp_fake.py`: no network.

Google's shapes (Gmail MCP server, tool reference: developers.google.com/workspace/gmail/api/reference/mcp/
tools_list/create_draft and .../get_thread): a draft's `Attachment` is `filename`, `mimeType`, `content`
(base64, required), `inline`; a read message's `AttachmentMetadata` is `id`, `mimeType`, `filename`,
`partId`."""

import base64
from email.message import EmailMessage
from typing import Any

import httpx
from structlog.testing import capture_logs

from pisa.connectors.google.mcp import RECONNECT, ApprovalRequired, PersonAnswer
from pisa.domain.errors import PisaError
from pisa.services.google_sync import sync_gmail
from tests.gateway_env import run
from tests.google_fake import SERVER_AUTH_CODE, load
from tests.mcp_fake import CALENDAR_HOST, GMAIL_HOST, FakeMcp
from tests.test_google_mcp import T0, mcp_env

PDF = b"%PDF-1.4 the bill"
MARK = "zanzibarquokka"  # an unusual word in Google's own sentences: never in a log line
TOKEN_HOST = "oauth2.googleapis.com"


class GoogleDrafts(FakeMcp):
    """Google's draft tools as documented: an attachment's bytes are its `content` (required); one without
    them carries nothing, and the mail goes out without it. A sent draft becomes a mail of the mailbox, its
    attachments listed as `get_thread` lists them (metadata, no bytes)."""

    def tool_create_draft(self, args: dict[str, Any]) -> dict[str, Any]:
        kept = [
            a for a in args.get("attachments") or [] if isinstance(a.get("content"), str) and a["content"]
        ]
        return super().tool_create_draft(args | {"attachments": kept})

    def tool_send_message(self, args: dict[str, Any]) -> dict[str, Any]:
        sent = super().tool_send_message(args)
        draft = self.drafts[str(args["draftId"])]
        self.add_message(f"t-{sent['id']}", {
            "id": sent["id"], "subject": draft.get("subject", ""), "sender": "owner@example.org",
            "toRecipients": list(draft.get("to") or []), "ccRecipients": [], "date": "2026-10-20",
            "snippet": "", "plaintextBody": draft.get("body", ""), "htmlBody": "",
            "attachments": [
                {"id": f"ANGjdJ-{n}", "partId": str(n + 1), "mimeType": a.get("mimeType", ""),
                 "filename": a.get("filename", ""), "_data": base64.b64decode(a["content"])}
                for n, a in enumerate(draft.get("attachments") or [])
            ],
            "labelIds": ["SENT", "INBOX"], "_epoch": T0.timestamp() - 600,
        })  # fmt: skip
        return sent


def mail_with_a_pdf() -> str:
    mail = EmailMessage()
    mail["To"], mail["Subject"] = "owner@example.org", "La bolletta"
    mail.set_content("In allegato.")
    mail.add_attachment(PDF, maintype="application", subtype="pdf", filename="bolletta.pdf")
    return base64.urlsafe_b64encode(mail.as_bytes()).decode()


def test_a_draft_s_attachment_reaches_google_as_its_content_and_the_sent_mail_stores_its_pdf(
    db, secrets_key, clock
) -> None:  # type: ignore[no-untyped-def]
    fake = GoogleDrafts()

    async def go() -> str:
        async with mcp_env(db, secrets_key, fake, clock) as (google, pool):
            drafts = google.drafts()
            draft_id = await drafts.create(None, mail_with_a_pdf())
            try:
                sent = await drafts.send(draft_id)
            except ApprovalRequired as held:  # Google asks the person; their answer, passed on
                assert held.prompt is not None
                sent = await drafts.answer(PersonAnswer(held.prompt, "allow_once"))
            await sync_gmail(pool, google, now=T0)
            return sent

    sent = run(go)
    (attachment,) = next(iter(fake.drafts.values()))["attachments"]
    assert attachment == {
        "filename": "bolletta.pdf", "mimeType": "application/pdf", "content": base64.b64encode(PDF).decode()
    }  # Google's field names: the bytes are the `content`  # fmt: skip
    assert db.execute("SELECT email_id, part_id, filename, mime, size FROM email_attachments").fetchall() == [
        (sent, "1", "bolletta.pdf", "application/pdf", 0)
    ]  # as `get_thread` lists it: its part id, name and type; Google gives no size


# --- the transport switched ---------------------------------------------------------------------------


def transport_of(db) -> Any:  # type: ignore[no-untyped-def]
    row = db.execute("SELECT value FROM app_settings WHERE key = 'google_connected_transport'").fetchone()
    return row[0] if row else None


def test_a_transport_switched_under_the_account_asks_to_connect_google_again_and_calls_nothing(
    db, secrets_key, clock
) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    db.execute("INSERT INTO app_settings (key, value) VALUES ('google_connected_transport', '\"rest\"')")

    async def go() -> Any:
        async with mcp_env(db, secrets_key, fake, clock) as (google, pool):
            first = await sync_gmail(pool, google, now=T0)
            second = await sync_gmail(pool, google, now=T0)
            return first, second

    first, second = run(go)
    assert first.error == RECONNECT and second.ran is False  # paused until the user connects again
    row = db.execute("SELECT needs_reconnect, status, message FROM connector_accounts").fetchone()
    assert row == (True, "error", RECONNECT)  # the existing "Connect Google again" state
    assert fake.hosts == []  # neither the token service nor a server: no refused call, no retry


def test_an_account_with_no_transport_kept_takes_the_running_one_and_a_connection_keeps_its_own(
    db, secrets_key, clock
) -> None:  # type: ignore[no-untyped-def]
    class Exchanging(FakeMcp):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.url.host == TOKEN_HOST and b"authorization_code" in request.content:
                return httpx.Response(200, json=load("token_exchange.json"))
            return super().__call__(request)

    fake = Exchanging()

    async def go() -> Any:
        async with mcp_env(db, secrets_key, fake, clock) as (google, pool):
            result = await sync_gmail(pool, google, now=T0)  # connected before the transport was kept
            kept = transport_of(db)
            db.execute("UPDATE app_settings SET value = '\"rest\"' WHERE key = 'google_connected_transport'")
            await google.connect(SERVER_AUTH_CODE)  # connected again, over MCP
            return result, kept

    result, kept = run(go)
    assert result.error is None and kept == "mcp"
    assert transport_of(db) == "mcp"


# --- a client the MCP servers refuse --------------------------------------------------------------------


class Refusing(FakeMcp):
    """Every call to a server answers Google's refusal (`status`, `body`)."""

    def __init__(self, status: int, body: dict[str, Any]) -> None:
        super().__init__()
        self.refusal = (status, body)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host in (GMAIL_HOST, CALENDAR_HOST):
            self.hosts.append(request.url.host)
            return httpx.Response(self.refusal[0], json=self.refusal[1])
        return super().__call__(request)


def refusal(code: int, status: str, reason: str | None) -> dict[str, Any]:
    error: dict[str, Any] = {
        "code": code,
        "message": f"Gmail MCP API has not been used in project {MARK} before or it is disabled.",
        "status": status,
    }
    if reason:
        error["details"] = [{
            "@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason, "domain": "googleapis.com",
            "metadata": {"service": "gmailmcp.googleapis.com", "activationUrl": f"https://example.org/{MARK}"},
        }]  # fmt: skip
    return {"error": error}


def refused_twice(db, secrets_key, clock, fake: FakeMcp) -> tuple[Any, Any, list[Any]]:  # type: ignore[no-untyped-def]
    async def go() -> Any:
        async with mcp_env(db, secrets_key, fake, clock) as (google, pool):
            return await sync_gmail(pool, google, now=T0), await sync_gmail(pool, google, now=T0)

    with capture_logs() as logs:
        first, second = run(go)
    return first, second, logs


def test_a_disabled_api_s_403_asks_to_connect_google_again_once_and_logs_its_codes(
    db, secrets_key, clock
) -> None:  # type: ignore[no-untyped-def]
    fake = Refusing(403, refusal(403, "PERMISSION_DENIED", "SERVICE_DISABLED"))
    first, second, logs = refused_twice(db, secrets_key, clock, fake)
    assert first.error == RECONNECT and second.ran is False
    assert db.execute("SELECT needs_reconnect, message FROM connector_accounts").fetchone() == (
        True,
        RECONNECT,
    )
    assert fake.hosts.count(GMAIL_HOST) == 1  # refused once: no 403 retry loop
    refused = [e for e in logs if e["event"] == "google_mcp_refused"]
    assert refused == [
        {"event": "google_mcp_refused", "log_level": "warning", "service": "gmail", "status": 403,
         "reason": "SERVICE_DISABLED", "error_status": "PERMISSION_DENIED"}
    ]  # fmt: skip
    assert MARK not in repr(logs)  # Google's sentence and its metadata: never logged


def test_an_unauthorised_client_s_400_asks_to_connect_google_again(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = Refusing(400, refusal(400, "FAILED_PRECONDITION", None))
    first, second, logs = refused_twice(db, secrets_key, clock, fake)
    assert first.error == RECONNECT and second.ran is False
    assert fake.hosts.count(GMAIL_HOST) == 1
    refused = [
        (e["status"], e["reason"], e["error_status"]) for e in logs if e["event"] == "google_mcp_refused"
    ]
    assert refused == [(400, None, "FAILED_PRECONDITION")]
    assert MARK not in repr(logs)


def test_a_bad_request_is_a_failed_call_not_a_reconnect(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = Refusing(400, refusal(400, "INVALID_ARGUMENT", None))
    first, _, logs = refused_twice(db, secrets_key, clock, fake)
    assert first.error is not None and first.error != RECONNECT
    assert db.execute("SELECT needs_reconnect FROM connector_accounts").fetchone() == (False,)
    assert MARK not in repr(logs)


# --- a failed OAuth exchange ----------------------------------------------------------------------------


def test_a_refused_code_exchange_logs_google_s_error_code_and_status_never_its_description(
    db, secrets_key, clock
) -> None:  # type: ignore[no-untyped-def]
    class Refused(FakeMcp):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.url.host == TOKEN_HOST:
                return httpx.Response(400, json={
                    "error": "invalid_grant", "error_description": f"Bad Request for {MARK}@example.org",
                })  # fmt: skip
            return super().__call__(request)

    async def go() -> None:
        async with mcp_env(db, secrets_key, Refused(), clock) as (google, _):
            try:
                await google.connect(SERVER_AUTH_CODE)
            except PisaError:
                return
            raise AssertionError("the exchange was refused")

    with capture_logs() as logs:
        run(go)
    rejected = [e for e in logs if e["event"] == "google_code_rejected"]
    assert rejected == [{"event": "google_code_rejected", "log_level": "warning", "status": 400,
                         "error": "invalid_grant"}]  # fmt: skip
    assert MARK not in repr(logs)


def test_an_exchange_error_that_is_not_a_code_is_logged_as_other(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    class Refused(FakeMcp):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.url.host == TOKEN_HOST:
                return httpx.Response(401, json={"error": f"a sentence about {MARK}"})
            return super().__call__(request)

    async def go() -> None:
        async with mcp_env(db, secrets_key, Refused(), clock) as (google, _):
            try:
                await google.connect(SERVER_AUTH_CODE)
            except PisaError:
                return

    with capture_logs() as logs:
        run(go)
    assert [(e["status"], e["error"]) for e in logs if e["event"] == "google_code_rejected"] == [
        (401, "other")
    ]
    assert MARK not in repr(logs)


def test_a_reconnect_logs_a_code_never_the_cause_s_words(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    async def go() -> None:
        async with mcp_env(db, secrets_key, FakeMcp(), clock) as (google, pool):
            async with pool.connection() as conn:
                await google.mark_reconnect(conn, f"Google said: token revoked for {MARK}@example.org")
                await google.mark_reconnect(conn, RECONNECT, code="invalid_grant")

    with capture_logs() as logs:
        run(go)
    marks = [e for e in logs if e["event"] == "google_needs_reconnect"]
    assert marks == [
        {"event": "google_needs_reconnect", "log_level": "warning", "code": "other"},
        {"event": "google_needs_reconnect", "log_level": "warning", "code": "invalid_grant"},
    ]
    assert MARK not in repr(logs)
