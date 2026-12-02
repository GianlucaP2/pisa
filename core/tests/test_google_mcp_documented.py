"""Google's Gmail MCP server as its tool reference documents it, and what Pisa reads of it: a draft's
read-back before a send (its files from the draft itself: `get_message` does not serve a draft's message),
a received mail's attachments and its sender's name (`addressDisplayNames`), a tool error logged by Google's
codes only, and the evidence of a task made from a mail read over MCP. All against `tests/mcp_fake.py`,
strict to the reference (developers.google.com/workspace/gmail/api/reference/mcp/tools_list/<tool>): no
network."""

import base64
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from typing import Any

import pytest
from structlog.testing import capture_logs

from pisa.connectors.google.drafts_mcp import McpDrafts
from pisa.connectors.google.errors import ConnectorError
from pisa.domain.actions import attachment_sign
from pisa.services import storyline_api
from pisa.services.google_sync import sync_gmail
from tests.gateway_env import run
from tests.mail_world import EventsModel, ev, run_intake, with_conn
from tests.mcp_fake import GMAIL_HOST, FakeMcp, invalid_input
from tests.test_google_mcp import T0, client_for, mcp_env, message

PDF = b"%PDF-1.4 the bill"
MARK = "zanzibarquokka"  # an unusual word in Google's own sentences: never in a log line


def package() -> str:
    mail = EmailMessage()
    mail["To"], mail["Subject"] = "claudio@x.example", "Documenti"
    mail.set_content("Ecco i documenti.")
    mail.add_attachment(PDF, maintype="application", subtype="pdf", filename="bolletta.pdf")
    return base64.urlsafe_b64encode(mail.as_bytes()).decode()


def tools(fake: FakeMcp, name: str) -> list[dict[str, Any]]:
    return [a for h, t, a in fake.calls if h == GMAIL_HOST and t == name]


# --- the fake is the reference ------------------------------------------------------------------------------


def test_the_fake_refuses_what_googles_read_schemas_refuse() -> None:
    """get_thread's MessageFormat has no RAW; get_message's and get_draft's have; an unknown argument or a
    missing required one is refused, as a tool error (`isError`) the client names."""
    assert invalid_input("get_thread", {"threadId": "t-1", "messageFormat": "FULL_CONTENT"}) is None
    assert invalid_input("get_thread", {"threadId": "t-1", "messageFormat": "RAW"}) is not None
    assert invalid_input("get_message", {"messageId": "m", "messageFormat": "RAW"}) is None
    assert invalid_input("get_message", {"messageId": "m", "messageFormat": "FULL"}) is not None
    assert invalid_input("get_draft", {"draftId": "d", "messageFormat": "RAW"}) is None
    assert invalid_input("get_thread", {"messageFormat": "MINIMAL"}) == "threadId is required"
    assert invalid_input("search_threads", {"query": "x", "labelIds": ["INBOX"]}) == "unknown field labelIds"
    assert invalid_input("search_threads", {"query": "x", "pageSize": 50, "includeTrash": False}) is None
    fake = FakeMcp()

    async def go() -> None:
        client, http = client_for(fake)
        async with http:
            await client.call("get_thread", {"threadId": "t-1", "messageFormat": "RAW"})

    with pytest.raises(ConnectorError) as refused:
        run(go)
    assert refused.value.message == "The Gmail call failed (get_thread)."
    assert fake.refused == [("get_thread", "messageFormat is not one of the tool's formats")]


# --- defect 1: the send's read-back -------------------------------------------------------------------------


def test_a_draft_s_read_back_takes_its_files_from_the_draft_never_from_get_message() -> None:
    """`get_message` "does not support retrieving draft messages" and Google's `Draft` lists no attachments:
    the files are read from the draft itself (`get_draft` RAW: the MIME Pisa made), signed by their bytes,
    and the read-back's other fields stay Google's (`get_draft` PLAIN_TEXT). Before, the read-back asked
    `get_message` for the draft's message and the send failed there."""
    fake = FakeMcp()

    async def go() -> Any:
        client, http = client_for(fake)
        async with http:
            drafts = McpDrafts(client)
            draft_id = await drafts.create(None, package())
            return await drafts.get(draft_id)

    held = run(go)
    assert held is not None and held.files == (attachment_sign("bolletta.pdf", PDF),) and held.signed
    assert (held.to, held.subject, held.whole) == (frozenset({"claudio@x.example"}), "Documenti", True)
    assert held.body.replace("\r\n", "\n").strip() == "Ecco i documenti."
    assert tools(fake, "get_message") == [] and not fake.refused
    assert [a["messageFormat"] for a in tools(fake, "get_draft")] == ["PLAIN_TEXT", "RAW"]


def test_a_draft_without_files_reads_back_none_and_a_file_added_in_gmail_is_seen() -> None:
    fake = FakeMcp()

    async def go() -> Any:
        client, http = client_for(fake)
        async with http:
            drafts = McpDrafts(client)
            plain = EmailMessage()
            plain["To"], plain["Subject"] = "claudio@x.example", "Ciao"
            plain.set_content("A sabato.")
            draft_id = await drafts.create(None, base64.urlsafe_b64encode(plain.as_bytes()).decode())
            first = await drafts.get(draft_id)
            fake.drafts[draft_id]["attachments"] = [  # the user attached a file in Gmail meanwhile
                {
                    "filename": "altro.pdf",
                    "mimeType": "application/pdf",
                    "content": base64.b64encode(PDF).decode(),
                }
            ]
            return first, await drafts.get(draft_id)

    first, second = run(go)
    assert first.files == () and second.files == (attachment_sign("altro.pdf", PDF),)


# --- defect 2: a received mail's attachments, in either reading of FULL_CONTENT -----------------------------


@pytest.mark.parametrize("full_fields", ["listed", "all"])
def test_a_received_mail_s_pdf_is_stored_with_its_sender_s_name(db, secrets_key, clock, full_fields) -> None:  # type: ignore[no-untyped-def]
    """get_thread FULL_CONTENT: `sender` is the address, its name apart in `addressDisplayNames`; the files
    are `AttachmentMetadata` (id, mimeType, filename, partId: no size). FULL_CONTENT "returns all populated
    fields" but lists neither `threadId` nor `internalDate`: either way the PDF is stored by its part id and
    the sender keeps their name."""
    fake = FakeMcp()
    fake.full_fields = full_fields
    fake.add_message("t-bill", message(
        "m-bill", "t-bill", text="La fattura è in allegato.", sender="Anna Rossi <anna@example.org>",
        epoch=datetime(2026, 10, 20, 8, 42, 17, tzinfo=UTC).timestamp(),
        attachments=[{"id": "ANGjdJ-1", "partId": "1", "mimeType": "application/pdf",
                      "filename": "fattura.pdf"},
                     {"id": "ANGjdJ-2", "partId": "2", "mimeType": "image/png", "filename": "logo.png"}],
    ))  # fmt: skip

    async def go() -> Any:
        async with mcp_env(db, secrets_key, fake, clock) as (google, pool):
            return await sync_gmail(pool, google, now=T0)

    assert run(go).error is None
    reads = [m for m in tools(fake, "get_thread") if m["threadId"] == "t-bill"]
    assert reads and all(m == {"threadId": "t-bill", "messageFormat": "FULL_CONTENT"} for m in reads)
    assert not fake.refused
    assert db.execute("SELECT email_id, part_id, filename, mime, size FROM email_attachments").fetchall() == [
        ("m-bill", "1", "fattura.pdf", "application/pdf", 0)
    ]
    assert db.execute(
        "SELECT thread_id, from_name, from_address, sent_at FROM email_messages WHERE id = 'm-bill'"
    ).fetchone() == (
        "t-bill",
        "Anna Rossi",
        "anna@example.org",
        datetime(2026, 10, 20, 8, 42, 17, tzinfo=UTC),
    )


# --- defect 5: a tool error is logged by its codes ----------------------------------------------------------


def test_a_tool_error_is_logged_with_google_s_codes_never_its_words() -> None:
    """A tool's failure comes as a result with `isError` (HTTP 200): one warning, `google_mcp_tool_error`,
    with the service, the tool and only the codes of a structured error (google.rpc.Status: `code`,
    `status`), never the text."""
    fake = FakeMcp()
    said = [{"type": "text", "text": f"Precondition failed: {MARK} anna@example.org"}]
    errors = [
        {"content": said, "isError": True,
         "structuredContent": {"error": {"code": 400, "status": "FAILED_PRECONDITION", "message": MARK}}},
        {"content": said, "isError": True},
        {"content": said, "isError": True,
         "structuredContent": {"error": {"code": "x", "status": f"{MARK} !"}}},
    ]  # fmt: skip

    async def go() -> list[str]:
        client, http = client_for(fake)
        failed: list[str] = []
        async with http:
            for error in errors:
                fake.tool_error = error
                try:
                    await client.call("get_thread", {"threadId": "t-1", "messageFormat": "MINIMAL"})
                except ConnectorError as exc:
                    failed.append(exc.message)
        return failed

    with capture_logs() as logs:
        failed = run(go)
    assert failed == ["The Gmail call failed (get_thread)."] * 3
    assert [e for e in logs if e["event"] == "google_mcp_tool_error"] == [
        {"event": "google_mcp_tool_error", "log_level": "warning", "service": "gmail", "tool": "get_thread",
         "code": 400, "error_status": "FAILED_PRECONDITION"},
        {"event": "google_mcp_tool_error", "log_level": "warning", "service": "gmail", "tool": "get_thread",
         "code": None, "error_status": None},
        {"event": "google_mcp_tool_error", "log_level": "warning", "service": "gmail", "tool": "get_thread",
         "code": None, "error_status": "other"},
    ]  # fmt: skip
    assert MARK not in repr(logs) and "anna@" not in repr(logs)


# --- evidence.quote: a task made from a mail read over MCP ------------------------------------------------

ASK = "Could you send us the signed form before Friday?"


def test_a_task_from_a_mail_read_over_mcp_quotes_the_source_s_own_span(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    """An MCP-read mail, the extraction (a fake model that retypes the words) and the task it makes: the
    task's evidence carries `quote`, the source's own span (never the model's retyping), the counterpart's
    name from Google's `addressDisplayNames`, and the source. `basis` is the model's one line, never a
    quote."""
    fake = FakeMcp()
    fake.add_message("t-form", message(
        "m-form", "t-form", text=f"Hello,\n\n{ASK}\n\nThanks", subject="Form",
        sender="Anna Berti <anna.berti@example.com>", epoch=T0.timestamp() - 3600,
    ))  # fmt: skip

    async def sync() -> Any:
        async with mcp_env(db, secrets_key, fake, clock) as (google, pool):
            return await sync_gmail(pool, google, now=T0)

    assert run(sync).error is None
    model = EventsModel()
    retyped = "Could you  send us the signed form before Friday"  # the model's copy: a space more
    model.say("Form", [ev("request_to_owner", retyped, debtor="owner")])
    run_intake(db, secrets_key, model, now=T0 + timedelta(hours=1))
    (task_id,) = [str(r[0]) for r in db.execute("SELECT id FROM tasks").fetchall()]

    async def evidence(conn: Any) -> dict[str, Any]:
        return await storyline_api.task_evidence(conn, task_id, "Europe/Rome", T0 + timedelta(hours=1))

    (item,) = with_conn(db, evidence)["items"]
    span = ASK.rstrip("?")
    assert item["quote"] == span != retyped  # the source's own characters, never the model's copy
    chunks = [r[0] for r in db.execute(
        "SELECT c.text FROM source_chunk c JOIN source_item i ON i.id = c.item_id "
        "WHERE i.source_ref = 'm-form' ORDER BY c.idx"
    ).fetchall()]  # fmt: skip
    assert any(span in chunk for chunk in chunks)  # the mail's own text, as the sync stored it
    assert item["by"] == {"role": "counterpart", "name": "Anna Berti"}
    assert item["source"]["kind"] == "mail" and item["source"]["label"] == "Form"
    assert item["source"]["route"].startswith(f"/v1/items/{item['source']['ref']}/evidence")
    assert item["basis"] != item["quote"]
