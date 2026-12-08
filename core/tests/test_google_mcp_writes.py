"""Google over its Workspace MCP servers, the write side: a send through a draft, Pisa's yes and Google's own
approval prompt (answered by the person, never by Pisa), the draft opened in Gmail as the fallback, the
calendar writes without an etag or a client-chosen id (the ledger, the re-read before a write), the saved
approvals of the background reads and their reminder, attachments fetched only for a task's mail, and no
Gmail SMTP or IMAP anywhere. All against `tests/mcp_fake.py`: no network."""

import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from pisa.connectors.google.calendar_mcp import UNSURE, McpCalendarWriter, version
from pisa.connectors.google.errors import AttachmentWithheld, ConnectorError
from pisa.connectors.google.mcp import APPROVAL_NEEDED
from pisa.connectors.sources import pec
from pisa.connectors.sources.errors import SourceError
from pisa.domain import decisions
from pisa.domain import erase as erase_rules
from pisa.domain.actions import WORDS
from pisa.domain.approvals import GOOGLE_ASKS
from pisa.domain.errors import PisaError
from pisa.services import google_prompts as gp
from pisa.services.actions import CANT_SHOW, DECLINED, GOOGLE_CHOICES, HANDOFF, LAPSED
from pisa.services.conversation import TurnState, current_turn
from pisa.services.google_sync import sync_calendar, sync_gmail
from tests.actions_fake import OWNER, cached_email, connect
from tests.conftest import pair
from tests.gateway_env import run as run_async
from tests.mcp_fake import CALENDAR_HOST, GMAIL_HOST, SEND_MESSAGE, SEND_TITLE, FakeMcp
from tests.phone_signing import decide, register, resume, signed_approval
from tests.test_google_mcp import T0, mcp_env, message

CORE = Path(__file__).resolve().parents[1]
MOVED = {"start": {"dateTime": "2026-10-22T09:00:00+02:00"}}


@pytest.fixture
def app_settings(app_settings):  # type: ignore[no-untyped-def]
    """The app as it ships: Google over its MCP servers."""
    return app_settings.model_copy(update={"google_transport": "mcp"})


@pytest.fixture
def fake(http_handler, db, secrets_key) -> FakeMcp:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    fake.add_message("t1", message("m1", "t1", sender="Claudio Rossi <claudio@x.example>",
                                   toRecipients=[OWNER], subject="Cover per sabato"))  # fmt: skip
    http_handler["handler"] = fake
    db.execute(
        "INSERT INTO app_settings (key, value, updated_at) VALUES ('language', '\"it-IT\"', now()) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
    )
    connect(db, secrets_key)
    cached_email(
        db, "m1", "t1", "Claudio Rossi", "claudio@x.example", "Cover per sabato", T0, "Chi la porta?"
    )
    return fake


@pytest.fixture
def auth(db: psycopg.Connection) -> dict[str, str]:
    return {"Authorization": f"Bearer {pair(db)[1]}"}


def turn(client: Any, fn: Callable[..., Awaitable[Any]], *args: Any, said: str = "sì") -> Any:
    async def go() -> Any:
        with decisions.collecting():
            current_turn.set(TurnState(uuid.uuid4(), said))
            return await fn(*args)

    return client.portal.call(go)


def pending(client: Any, auth: dict[str, str]) -> list[dict[str, Any]]:
    return client.get("/v1/approvals", headers=auth).json()["approvals"]


def approval(client: Any, auth: dict[str, str], approval_id: str) -> dict[str, Any]:
    return client.get(f"/v1/approvals/{approval_id}", headers=auth).json()


def sends(fake: FakeMcp) -> list[dict[str, Any]]:
    return [a for h, t, a in fake.calls if h == GMAIL_HOST and t == "send_message"]


def notices(db: psycopg.Connection) -> list[str]:
    return [r[0] for r in db.execute("SELECT text FROM notifications ORDER BY created_at").fetchall()]


def drafted(client: Any, fake: FakeMcp, auth: dict[str, str]) -> dict[str, Any]:
    """Pisa's reply drafted through MCP, and the review card it raised."""
    actions = client.app.state.runtime.actions
    said = turn(client, actions.draft_reply, "Claudio cover", "Ce l'ho io, la porto sabato.")
    assert "NOT sent, waiting for their yes" in said
    (draft,) = fake.drafts.values()
    assert draft["replyToMessageId"] == "m1" and draft["threadId"] == "t1"  # a reply, threaded by Google
    assert draft["to"] == ["claudio@x.example"] and draft["body"] == "Ce l'ho io, la porto sabato."
    (review,) = pending(client, auth)
    assert review["kind"] == "email_send" and not sends(fake)  # nothing asked of Google before the yes
    return review


def reviewed(client: Any, fake: FakeMcp, auth: dict[str, str]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The user's yes to the review: Google answers with its prompt, which goes on its own card."""
    review = drafted(client, fake, auth)
    decide(client, auth, review["id"])
    over = approval(client, auth, review["id"])
    assert over["status"] == "expired" and over["result"] == GOOGLE_ASKS["it-IT"]  # over, not done, not sent
    assert len(sends(fake)) == 1 and not fake.sent and not fake.answers  # Google holds it
    (google,) = pending(client, auth)
    return review, google


# --- send ----------------------------------------------------------------------------------------------


def test_the_user_approves_googles_prompt_and_the_email_is_sent_once(client, db, fake, auth) -> None:  # type: ignore[no-untyped-def]
    _, google = reviewed(client, fake, auth)
    assert google["kind"] == "email_send" and google["summary"] == SEND_TITLE  # Google's own words
    assert google["details"][:3] == [
        f"Google: {SEND_MESSAGE}", GOOGLE_CHOICES["it-IT"], "A: Claudio Rossi <claudio@x.example>",
    ]  # fmt: skip
    decide(client, auth, google["id"])  # their tap: "allow once"
    done = approval(client, auth, google["id"])
    assert done["status"] == "done" and done["result"] == "Risposta inviata a Claudio."
    assert done["verified"] == "verified"  # Gmail holds it as sent (the read-back)
    (draft_id,) = fake.drafts
    assert fake.sent == [draft_id]  # sent once
    assert [next(iter(a.values())) for a in fake.answers] == [
        {"action": "accept", "content": {"approval_choice": "ALLOW_ONCE"}}
    ]  # the person's one answer, "allow once" (never Google's "always" for a send)
    assert db.execute("SELECT sent_at IS NOT NULL FROM email_drafts").fetchone() == (True,)
    assert {h for h in fake.hosts} <= {GMAIL_HOST, CALENDAR_HOST, "oauth2.googleapis.com"}  # MCP only
    again = decide(client, auth, google["id"])
    assert again.status_code == 409 and fake.sent == [draft_id]  # a second tap sends nothing


def test_the_user_declines_and_nothing_is_sent_the_draft_link_is_offered(client, db, fake, auth) -> None:  # type: ignore[no-untyped-def]
    _, google = reviewed(client, fake, auth)
    decide(client, auth, google["id"], decision="reject")
    assert approval(client, auth, google["id"])["status"] == "rejected"
    assert not fake.sent and not fake.answers  # their no is never turned into a call that sends
    (draft_id,) = fake.drafts
    link = f"https://mail.google.com/mail/u/0/#drafts?compose={fake.drafts[draft_id]['message_id']}"
    assert notices(db)[-1] == f"{DECLINED['it-IT']} {link}"
    (row,) = db.execute("SELECT id FROM email_drafts").fetchall()
    view = client.get(f"/v1/drafts/{row[0]}", headers=auth).json()
    assert view["gmail_url"] == link and view["sent_at"] is None


def test_pisa_never_answers_googles_prompt(client, db, fake, auth, clock) -> None:  # type: ignore[no-untyped-def]
    """No path sends without the person's answer: a spoken yes is refused on Google's card, and a prompt left
    alone lapses with nothing sent and no answer ever passed to Google."""
    _, google = reviewed(client, fake, auth)
    spoken = decide(client, auth, google["id"], how="voice")
    assert spoken.status_code == 401 and spoken.json()["error"]["code"] == "biometric_required"
    runtime = client.app.state.runtime
    with pytest.raises(PisaError) as refused:
        turn(client, runtime.approvals.decide, google["id"], "approve", "voice")
    assert refused.value.message == "Alla richiesta di Google si risponde sul telefono, dalla sua scheda."
    said = turn(client, runtime.actions.send_draft, None, said="mandala")  # their words never answer it
    assert not fake.sent and not fake.answers
    assert "Google" in said or "NOT" in said
    clock.now += timedelta(minutes=11)
    client.portal.call(runtime.approvals.expire)
    assert approval(client, auth, google["id"])["status"] == "expired"
    assert not fake.sent and not fake.answers  # lapsed: Google was never answered
    assert all("inputResponses" not in a and "requestState" not in a for _, _, a in fake.calls)
    assert notices(db)[-1].startswith(LAPSED["it-IT"])


def test_a_prompt_pisa_cannot_show_falls_back_to_the_draft_in_gmail(client, db, fake, auth) -> None:  # type: ignore[no-untyped-def]
    fake.prompt_shape = "url"  # a URL elicitation: never followed
    review = drafted(client, fake, auth)
    decide(client, auth, review["id"])
    failed = approval(client, auth, review["id"])
    (draft_id,) = fake.drafts
    link = f"https://mail.google.com/mail/u/0/#drafts?compose={fake.drafts[draft_id]['message_id']}"
    assert failed["status"] == "failed" and failed["result"] == CANT_SHOW["it-IT"].format(url=link)
    assert not fake.sent and not fake.answers and not pending(client, auth)


def test_without_googles_send_tool_no_send_card_is_raised(client, db, fake, auth) -> None:  # type: ignore[no-untyped-def]
    fake.tools[GMAIL_HOST].discard("send_message")  # not rolled out for this account yet
    actions = client.app.state.runtime.actions
    said = turn(client, actions.draft_reply, "Claudio cover", "Ce l'ho io.")
    assert HANDOFF["it-IT"] in said and "Ask nothing" in said
    assert not pending(client, auth)  # no email_send card: nothing could send it but the user, from Gmail
    again = turn(client, actions.send_draft, None, said="mandala")
    assert HANDOFF["it-IT"] in again and not pending(client, auth) and not sends(fake)


# --- the read-back before the send (Google's `get_draft`, as its tool reference documents it) -------------

UNCHECKED_IT = (
    "Non inviata: Pisa non ha potuto verificare che la bozza in Gmail sia quella che hai approvato. "
    "Apri la bozza in Gmail ({url}), controllala e premi Invia."
)


def draft_reads(fake: FakeMcp) -> list[dict[str, Any]]:
    """The read-backs: Google's fields of the draft (`get_draft` PLAIN_TEXT; its files are read apart)."""
    return [
        a
        for h, t, a in fake.calls
        if h == GMAIL_HOST and t == "get_draft" and a["messageFormat"] == "PLAIN_TEXT"
    ]


def test_the_draft_google_reads_back_reaches_googles_prompt_at_the_first_yes(client, db, fake, auth) -> None:  # type: ignore[no-untyped-def]
    """The send loop: Google gives the draft back as its own fields (a flat Draft, the addresses alone, CRLF
    line breaks, a reply's text with the answered message quoted below it), never Pisa's MIME. Compared
    with Pisa's MIME it never matched: every yes ended "the draft changed" and Pisa asked again, and
    Google's prompt was never reached. A reply and a new email of two lines, each at the first yes."""
    review = drafted(client, fake, auth)
    decide(client, auth, review["id"])
    over = approval(client, auth, review["id"])
    assert over["status"] == "expired" and over["result"] == GOOGLE_ASKS["it-IT"], over["result"]
    formats = [a["messageFormat"] for h, t, a in fake.calls if h == GMAIL_HOST and t == "get_draft"]
    assert len(sends(fake)) == 1 and formats[-2:] == ["PLAIN_TEXT", "RAW"]  # its fields, then its files
    (google,) = pending(client, auth)
    decide(client, auth, google["id"])
    assert approval(client, auth, google["id"])["status"] == "done" and len(fake.sent) == 1
    actions = client.app.state.runtime.actions
    turn(client, actions.draft_email, "Claudio", "Sabato", "Porto io la torta.  \nA dopo.",
         said="scrivi a Claudio")  # fmt: skip
    (new,) = pending(client, auth)
    assert new["requires_biometric"]  # a new address: Face ID
    resume(client, auth, new["id"], signed_approval(client, auth, register(client, auth), new["id"]))
    assert approval(client, auth, new["id"])["result"] == GOOGLE_ASKS["it-IT"]
    assert [a["draftId"] for a in sends(fake)][-1] == "d-3"  # Google asked about the new email too


def test_a_read_back_without_the_draft_is_read_once_more(client, db, fake, auth, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import pisa.services.actions as service

    monkeypatch.setattr(service, "READ_AGAIN_S", 0.0, raising=False)
    review = drafted(client, fake, auth)
    before = len(draft_reads(fake))
    fake.unread_drafts = 1  # Google's first answer carries the draft's id only
    decide(client, auth, review["id"])
    assert len(draft_reads(fake)) - before == 2  # read once more, once
    assert approval(client, auth, review["id"])["result"] == GOOGLE_ASKS["it-IT"] and len(sends(fake)) == 1


def test_a_read_back_that_fails_ends_failed_pointing_at_the_draft_never_asking_again(
    client, db, fake, auth, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """Missing twice, or not what the card showed: the action ends failed, the draft opened in Gmail (it is
    there); no second card, nothing asked of Google, nothing sent."""
    import pisa.services.actions as service

    monkeypatch.setattr(service, "READ_AGAIN_S", 0.0, raising=False)
    review = drafted(client, fake, auth)
    (draft_id,) = fake.drafts
    link = f"https://mail.google.com/mail/u/0/#drafts?compose={fake.drafts[draft_id]['message_id']}"
    before = len(draft_reads(fake))
    fake.unread_drafts = 2
    decide(client, auth, review["id"])
    failed = approval(client, auth, review["id"])
    assert failed["status"] == "failed" and failed["result"] == UNCHECKED_IT.format(url=link)
    assert len(draft_reads(fake)) - before == 2  # one retry, no more
    assert not pending(client, auth) and not sends(fake) and not fake.sent
    assert failed["end_state"] == "handed_over" and failed["retry_available"] is False
    # the user asks again: the same act's approval answers (one yes, then act: its latch), handed over to
    # Gmail; never a second card, never a loop
    said = turn(client, client.app.state.runtime.actions.send_draft, None, said="mandala")
    assert UNCHECKED_IT.format(url=link) in said and "Ask nothing" in said
    assert not pending(client, auth) and not sends(fake) and not fake.sent


def test_the_read_back_compares_normalised_fields() -> None:
    """The fingerprint's fields: To and Cc as address sets, the subject's spaces collapsed, the SHA-256 of
    the text with its line breaks and line ends normalised; a reply's quote below the text is Google's, any
    other text is not; the attachments by name over MCP (their bytes never come back)."""
    from pisa.ports.actions import HeldDraft
    from pisa.services.actions import _read_back_differs  # pyright: ignore[reportPrivateUsage]

    row = {"to_addresses": ["Claudio Rossi <Claudio@X.example>"], "cc_addresses": ["p@y.example"],
           "subject": "Re: Cover  per sabato", "body": "Ce l'ho io.\nA sabato.", "reply_to_id": "m1",
           "attachments": []}  # fmt: skip
    quote = "\r\n\r\nOn 2026-10-20, Claudio Rossi <claudio@x.example> wrote:\r\n\r\n> Chi la porta?\r\n>\r\n"

    def held(body: str, **more: Any) -> HeldDraft:
        fields: dict[str, Any] = {
            "to": frozenset({"claudio@x.example"}),
            "cc": frozenset({"P@y.example"}),
            "subject": "Re: Cover per sabato",
            "body": body,
            "files": (),
            "quoted": True,
        }
        return HeldDraft(**(fields | more))  # fmt: skip

    assert _read_back_differs(held("Ce l'ho io.  \r\nA sabato.\r\n" + quote), row) == []
    assert _read_back_differs(held("Ce l'ho io.\r\nA sabato.\r\n\r\nIBAN IT00 X\r\n" + quote), row) == [
        "body"
    ]
    assert _read_back_differs(held("Ce l'ho io.\r\nA sabato." + quote, quoted=False), row) == ["body"]
    assert _read_back_differs(held("Ce l'ho io.\nA sabato.", to=frozenset({"eve@evil.example"})), row) == [
        "to"
    ]
    assert _read_back_differs(held("Ce l'ho io.\nA sabato.", whole=False), row) == ["shape"]  # a Bcc
    assert _read_back_differs(None, row) == ["draft"]
    package = row | {"reply_to_id": None, "attachments": [{"filename": "a.pdf", "sign": "a.pdf|00"}]}
    assert _read_back_differs(held("Ce l'ho io.\nA sabato.", files=("a.pdf",)), package) == []
    assert _read_back_differs(held("Ce l'ho io.\nA sabato.", files=()), package) == ["files"]
    assert _read_back_differs(held("Ce l'ho io.\nA sabato.", files=None), package) == ["files"]
    assert _read_back_differs(held("Ce l'ho io.\nA sabato.", files=None), row) == []


def creates_of_drafts(fake: FakeMcp) -> list[dict[str, Any]]:
    return [a for h, t, a in fake.calls if h == GMAIL_HOST and t == "create_draft"]


def test_a_reply_goes_to_google_in_create_drafts_documented_shape(client, db, fake, auth) -> None:  # type: ignore[no-untyped-def]
    """create_draft's input: plain addresses ("MUST be a valid plain email address"), no thread id (the
    schema has none: Google threads a reply by `replyToMessageId`). Google refused Pisa's draft before."""
    actions = client.app.state.runtime.actions
    said = turn(client, actions.draft_reply, "Claudio cover", "Ce l'ho io.")
    assert "NOT sent, waiting for their yes" in said and not fake.refused
    (sent,) = creates_of_drafts(fake)
    assert sent == {"to": ["claudio@x.example"], "cc": [], "subject": "Re: Cover per sabato",
                    "body": "Ce l'ho io.", "replyToMessageId": "m1"}  # fmt: skip
    (draft,) = fake.drafts.values()
    assert draft["threadId"] == "t1"  # in the answered message's thread, by Google


def test_a_package_s_files_go_as_content_and_reach_googles_prompt(client, db, fake, auth) -> None:  # type: ignore[no-untyped-def]
    """An attachment is filename, mimeType and `content` (its bytes in base64), as create_draft documents
    it; the read-back finds the files by name on the draft's message, and Google's prompt is reached."""
    import base64

    pdf = b"%PDF-1.4 the user's documents"
    actions = client.app.state.runtime.actions
    files = [("documenti.pdf", "application/pdf", pdf)]
    said = turn(client, actions.draft_package, "claudio@x.example", "Documenti 2026", "Ecco i documenti.",
                files, said="manda i documenti a claudio@x.example")  # fmt: skip
    assert "NOT sent" in said and not fake.refused, (said, fake.refused)
    (sent,) = creates_of_drafts(fake)
    assert sent["to"] == ["claudio@x.example"] and "threadId" not in sent
    (attached,) = sent["attachments"]
    assert set(attached) == {"filename", "mimeType", "content"} and attached["filename"] == "documenti.pdf"
    assert attached["mimeType"] == "application/pdf" and base64.b64decode(attached["content"]) == pdf
    (card,) = pending(client, auth)
    resume(client, auth, card["id"], signed_approval(client, auth, register(client, auth), card["id"]))
    assert approval(client, auth, card["id"])["result"] == GOOGLE_ASKS["it-IT"] and len(sends(fake)) == 1


def test_a_package_with_a_pdf_is_sent_over_mcp_and_the_sent_mail_stores_its_pdf(
    client, db, fake, auth
) -> None:  # type: ignore[no-untyped-def]
    """The user's run end to end, against the documented server: a package with a PDF, the user's yes, the
    read-back (its files from the draft itself: Google's `get_message` does not serve a draft's message, and
    the send failed there), Google's prompt answered "allow once", the sent mail synced back with its PDF's
    metadata stored."""
    pdf = b"%PDF-1.4 the user's documents"
    actions = client.app.state.runtime.actions
    files = [("documenti.pdf", "application/pdf", pdf)]
    turn(client, actions.draft_package, "claudio@x.example", "Documenti 2026", "Ecco i documenti.", files,
         said="manda i documenti a claudio@x.example")  # fmt: skip
    (card,) = pending(client, auth)
    key = register(client, auth)
    resume(client, auth, card["id"], signed_approval(client, auth, key, card["id"]))
    assert approval(client, auth, card["id"])["result"] == GOOGLE_ASKS["it-IT"]
    assert not [t for h, t, _ in fake.calls if h == GMAIL_HOST and t == "get_message"] and not fake.refused
    (google,) = pending(client, auth)
    if google["requires_biometric"]:
        resume(client, auth, google["id"], signed_approval(client, auth, key, google["id"]))
    else:
        decide(client, auth, google["id"])
    assert approval(client, auth, google["id"])["status"] == "done" and len(fake.sent) == 1
    (sent,) = [r[0] for r in db.execute("SELECT gmail_message_id FROM pisa_sent_mail").fetchall()]
    client.portal.call(sync_gmail, client.app.state.runtime.pool, client.app.state.runtime.google)
    assert db.execute("SELECT email_id, part_id, filename, mime FROM email_attachments").fetchall() == [
        (sent, "1", "documenti.pdf", "application/pdf")
    ]


def test_the_fake_refuses_what_googles_draft_schema_refuses() -> None:
    """The fake's create_draft and update_draft take only their documented input."""
    from tests.mcp_fake import invalid_draft_input

    pdf = {"filename": "a.pdf", "mimeType": "application/pdf", "content": "JVBERg=="}
    good = {"to": ["claudio@x.example"], "subject": "Re: x", "body": "Ok.", "replyToMessageId": "m1",
            "attachments": [pdf]}  # fmt: skip
    assert invalid_draft_input("create_draft", good) is None
    assert invalid_draft_input("update_draft", {"draftId": "d-1"} | good) == "unknown field replyToMessageId"
    assert invalid_draft_input("create_draft", good | {"threadId": "t1"}) == "unknown field threadId"
    named = good | {"cc": ["Paola <p@y.example>"]}
    assert invalid_draft_input("create_draft", named) == "cc is not a plain email address"
    data = good | {"attachments": [{"filename": "a.pdf", "data": "JVBERg=="}]}
    assert invalid_draft_input("create_draft", data) == "unknown attachment field data"


def test_a_replaced_draft_s_message_is_trashed_by_googles_message_id(client, db, fake, auth) -> None:  # type: ignore[no-untyped-def]
    """Google's Draft is flat: the message id is its `messageId` (there is no delete-draft tool)."""
    actions = client.app.state.runtime.actions
    turn(client, actions.draft_reply, "Claudio cover", "Ce l'ho io.")
    (first,) = fake.drafts.values()
    turn(client, actions.draft_reply, "Claudio cover", "Ce l'ho io, la porto sabato.")
    trashed = [a for h, t, a in fake.calls if h == GMAIL_HOST and t == "trash_message"]
    assert trashed == [{"messageId": first["message_id"]}]


# --- the calendar --------------------------------------------------------------------------------------


def _body(approval_id: uuid.UUID, title: str = "Controllo", outside: bool = False) -> dict[str, Any]:
    private = {"pisa": "1", "pisa_action": str(approval_id)} | ({"pisa_outside": "1"} if outside else {})
    return {
        "id": approval_id.hex, "summary": title,
        "start": {"dateTime": "2026-10-21T10:00:00+02:00", "timeZone": "Europe/Rome"},
        "end": {"dateTime": "2026-10-21T10:45:00+02:00", "timeZone": "Europe/Rome"},
        "extendedProperties": {"private": private},
    }  # fmt: skip


def creates(fake: FakeMcp) -> list[dict[str, Any]]:
    return [a for h, t, a in fake.calls if h == CALENDAR_HOST and t == "create_event"]


def made(fake: FakeMcp, title: str = "Controllo") -> list[dict[str, Any]]:
    return [e for events in fake.events.values() for e in events if e["summary"] == title]


def test_a_lost_create_answer_is_never_guessed_back_and_never_duplicated(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    """Google made the event and its answer was lost: the ledger's row holds no id, so nothing proves which
    event is Pisa's. The retry creates nothing and says Google may hold it (the user checks); it never
    searches the calendar for a title and a start."""
    fake = FakeMcp()
    key = uuid.uuid4()

    async def go() -> list[str]:
        async with mcp_env(db, secrets_key, fake, clock) as (google, _):
            writer = google.calendar_writer()
            assert isinstance(writer, McpCalendarWriter)
            fake.lost_answer.add("create_event")  # Google made it; its answer was lost
            said = []
            for _ in range(2):  # the executor retried
                with pytest.raises(ConnectorError) as raised:
                    await writer.insert("owner@example.org", _body(key), "none")
                said.append(raised.value.message)
            return said

    said = run_async(go)
    assert said[1] == UNSURE and len(creates(fake)) == 1 and len(made(fake)) == 1  # never twice
    assert not [t for _, t, _ in fake.calls if t == "list_events"]  # never searched for
    assert db.execute("SELECT event_id FROM google_pisa_event").fetchall() == [(None,)]


def test_the_users_own_event_with_the_same_title_and_start_is_never_adopted_nor_deleted(
    db, secrets_key, clock
) -> None:  # type: ignore[no-untyped-def]
    """The ledger's row was written before the call and the process stopped before Google's answer: the
    user's own event of the same title and start is in the calendar. It is not Pisa's, and nothing proves
    otherwise: the retry refuses as unsure, adopts nothing, and an undo could never delete it."""
    fake = FakeMcp()
    key = uuid.uuid4()
    db.execute(
        "INSERT INTO google_pisa_event (approval_id, calendar_id, title, starts_at, created_at) "
        "VALUES (%s, 'owner@example.org', 'Controllo', '2026-10-21T10:00:00+02:00', now())",
        (key,),
    )
    theirs = fake.tool_create_event({
        "calendarId": "owner@example.org", "summary": "Controllo",
        "startTime": "2026-10-21T10:00:00+02:00", "endTime": "2026-10-21T10:45:00+02:00",
    })  # fmt: skip

    async def go() -> bool:
        async with mcp_env(db, secrets_key, fake, clock) as (google, _):
            writer = google.calendar_writer()
            with pytest.raises(ConnectorError) as raised:
                await writer.insert("owner@example.org", _body(key), "none")
            assert raised.value.message == UNSURE
            return await writer.made("owner@example.org", str(theirs["id"]))

    assert run_async(go) is False  # not Pisa's: an undo never deletes it
    (event,) = made(fake)
    assert event["id"] == theirs["id"] and event["status"] == "confirmed" and not creates(fake)
    assert db.execute("SELECT event_id FROM google_pisa_event").fetchone() == (None,)  # not adopted


def test_a_change_made_between_the_read_and_the_write_is_not_overwritten(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()

    async def go() -> list[str]:
        async with mcp_env(db, secrets_key, fake, clock) as (google, _):
            writer = google.calendar_writer()
            read = await writer.event("owner@example.org", "ev-dentist")
            assert read is not None and read["etag"] == version(read)  # the derived version stands for it
            live = fake._event("owner@example.org", "ev-dentist")
            assert live is not None
            live["start"] = {"dateTime": "2026-10-21T16:00:00+02:00"}  # the user moved it in Google meanwhile
            fake.touch(live)
            refused = []
            for write in (
                writer.patch("owner@example.org", "ev-dentist", MOVED, "all", read["etag"]),
                writer.delete("owner@example.org", "ev-dentist", "none", read["etag"]),
            ):  # fmt: skip
                with pytest.raises(ConnectorError) as raised:
                    await write
                refused.append(str(raised.value.status))
            fresh = await writer.event("owner@example.org", "ev-dentist")
            assert fresh is not None
            await writer.patch(
                "owner@example.org", "ev-dentist", MOVED, "all", fresh["etag"],
            )  # fmt: skip
            return refused

    assert run_async(go) == ["412", "412"]  # as an If-Match would answer: nothing was written
    updates = [a for _, t, a in fake.calls if t == "update_event"]
    assert len(updates) == 1 and updates[0]["notificationLevel"] == "ALL"  # only the write on the fresh read
    assert not [a for _, t, a in fake.calls if t == "delete_event"]


def test_the_ledger_says_what_pisa_made_and_the_outside_mark_at_sync(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    key = uuid.uuid4()

    async def go() -> str:
        async with mcp_env(db, secrets_key, fake, clock) as (google, pool):
            event = await google.calendar_writer().insert(
                "owner@example.org", _body(key, "Ritiro", outside=True), "none"
            )
            await sync_calendar(pool, google, timezone="Europe/Rome", now=T0)
            return str(event["id"])

    event_id = run_async(go)
    assert db.execute(
        "SELECT made_by_pisa, outside FROM calendar_events WHERE id = %s", (event_id,)
    ).fetchone() == (True, True)  # no private property over MCP: Pisa's ledger says it
    assert db.execute("SELECT made_by_pisa FROM calendar_events WHERE id = 'ev-dentist'").fetchone() == (
        False,
    )


def test_a_create_over_mcp_is_undone_by_googles_own_id(client, db, fake, auth) -> None:  # type: ignore[no-untyped-def]
    actions = client.app.state.runtime.actions
    turn(
        client,
        actions.create_event,
        "Controllo",
        "domani alle 10",
        None,
        45,
        None,
        None,
        said="metti controllo domani alle 10",
    )
    (card,) = pending(client, auth) or [None]
    if card is not None:
        decide(client, auth, card["id"])
    done = client.get("/v1/approvals?status=all", headers=auth).json()["approvals"][0]
    assert done["status"] == "done" and done["verified"] == "verified"
    (event,) = made(fake)
    undone = client.post(f"/v1/approvals/{done['id']}/undo", headers=auth)
    assert undone.status_code == 200 and event["status"] == "cancelled"  # Google's id, not the approval's
    assert len(creates(fake)) == 1


def test_an_undo_deletes_only_an_event_the_ledger_proves_pisa_created(client, db, fake, auth) -> None:  # type: ignore[no-untyped-def]
    actions = client.app.state.runtime.actions
    turn(client, actions.create_event, "Controllo", "domani alle 10", None, 45, None, None,
         said="metti controllo domani alle 10")  # fmt: skip
    (card,) = pending(client, auth) or [None]
    if card is not None:
        decide(client, auth, card["id"])
    done = client.get("/v1/approvals?status=all", headers=auth).json()["approvals"][0]
    assert done["status"] == "done"
    db.execute("DELETE FROM google_pisa_event")  # no proof left (their erase, say)
    undone = client.post(f"/v1/approvals/{done['id']}/undo", headers=auth)
    (event,) = made(fake)
    assert undone.status_code != 200 and event["status"] == "confirmed"  # it stays: nothing deleted
    assert undone.json()["error"]["message"] == WORDS["it-IT"]["undo_not_made"].format(title="Controllo")
    assert not [t for _, t, _ in fake.calls if t == "delete_event"]


def test_a_move_marks_the_event_only_once_google_took_it(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    key = uuid.uuid4()
    moved = MOVED | {"extendedProperties": {"private": {"pisa": "1", "pisa_action": str(key)}}}

    async def go() -> None:
        async with mcp_env(db, secrets_key, fake, clock) as (google, _):
            writer = google.calendar_writer()
            read = await writer.event("owner@example.org", "ev-dentist")
            assert read is not None
            fake.tools[CALENDAR_HOST].discard("update_event")  # the move fails
            with pytest.raises(ConnectorError):
                await writer.patch("owner@example.org", "ev-dentist", moved, "all", read["etag"])

    run_async(go)
    assert db.execute("SELECT count(*) FROM google_pisa_event").fetchone() == (0,)  # still the user's alone


def test_google_s_own_etag_goes_with_the_write_when_the_tool_takes_one(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    fake.etag_tools = {"update_event", "delete_event"}
    live = fake._event("owner@example.org", "ev-dentist")
    assert live is not None
    live["etag"] = '"3400000001"'

    async def go() -> str:
        async with mcp_env(db, secrets_key, fake, clock) as (google, _):
            writer = google.calendar_writer()
            read = await writer.event("owner@example.org", "ev-dentist")
            assert read is not None and read["etag"] == '"3400000001"'  # Google's own, not derived
            await writer.patch("owner@example.org", "ev-dentist", MOVED, "all", read["etag"])
            fake.touch(live)  # changed again in Google: the re-read refuses as a 412
            with pytest.raises(ConnectorError) as raised:
                await writer.delete("owner@example.org", "ev-dentist", "none", read["etag"])
            return str(raised.value.status)

    assert run_async(go) == "412"
    (update,) = [a for _, t, a in fake.calls if t == "update_event"]
    assert update["etag"] == '"3400000001"'


# --- saved approvals for the background reads ----------------------------------------------------------


def test_a_background_read_that_asks_pauses_the_sync_until_the_user_answers(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    fake.reads_ask = {"search_threads"}
    targets: list[str] = []

    async def signer(target: str) -> None:
        targets.append(target)

    async def go() -> dict[str, Any]:
        async with mcp_env(db, secrets_key, fake, clock) as (google, pool):
            first = await sync_gmail(pool, google, now=T0)
            second = await sync_gmail(pool, google, now=T0 + timedelta(minutes=10))
            waiting = await google.prompts.pending()
            assert first.error == second.error == APPROVAL_NEEDED
            async with pool.connection() as conn:
                state = await (
                    await conn.execute("SELECT status, message FROM connector_accounts")
                ).fetchone()
            assert state == ("error", gp.PAUSED.format(name="Gmail"))  # the reconnect-style state, with why
            assert not fake.answers  # Pisa never answered it
            (prompt,) = waiting  # the newest replaced the first
            with pytest.raises(PisaError) as unsigned:  # saved is signed, always
                await google.prompts.answer(prompt["id"], "saved")
            assert unsigned.value.code == "biometric_required"
            answer = await google.prompts.answer(prompt["id"], "saved", signed=signer)
            third = await sync_gmail(pool, google, now=T0 + timedelta(minutes=20))
            return {"waiting": waiting, "answer": answer, "third": third.error}

    out = run_async(go)
    assert targets == [f"gmail:{out['waiting'][0]['id']}"]  # the phone signed `<product>:<prompt id>`
    assert out["waiting"][0]["title"] == "Allow Pisa to read your mail?"
    assert out["waiting"][0]["choices"] == ["once", "saved", "no"]
    assert out["answer"]["status"] == "allowed" and out["third"] is None  # syncing goes on
    assert [next(iter(a.values()))["content"] for a in fake.answers] == [
        {"approval_choice": "ALLOW_TOOL_ALWAYS"}
    ]
    assert len([n for n in notices(db) if n == gp.NOTICE_PAUSED["it-IT"].format(name="Gmail")]) == 1  # once
    granted, expires, paused = db.execute(
        "SELECT granted_at, expires_at, paused_at FROM google_saved_approvals WHERE product = 'gmail'"
    ).fetchone()
    assert expires - granted == timedelta(days=90) and paused is None  # when it was granted; no secret
    assert db.execute("SELECT status, message FROM connector_accounts").fetchone() == ("connected", None)


def test_a_saved_calendar_approval_gets_no_recheck_and_its_end_pauses_the_sync(
    db, secrets_key, clock
) -> None:  # type: ignore[no-untyped-def]
    """A Calendar read can't be saved any more (`mcp.SAVED_TOOLS`): one saved earlier gets no re-check, and
    its end pauses the sync as before."""
    fake = FakeMcp()
    granted = T0 - timedelta(days=84)
    db.execute(
        "INSERT INTO google_saved_approvals (product, granted_at, expires_at) VALUES ('calendar', %s, %s)",
        (granted, granted + timedelta(days=90)),
    )

    async def go(now: datetime) -> int:
        clock.now = now
        async with mcp_env(db, secrets_key, fake, clock) as (google, _):
            return await google.prompts.tick()

    assert run_async(lambda: go(T0)) == 0 and notices(db) == []  # no re-check, no reminder
    assert db.execute("SELECT count(*) FROM google_prompts").fetchone() == (0,)
    assert run_async(lambda: go(granted + timedelta(days=90, minutes=1))) == 1  # it ended
    assert notices(db)[-1] == gp.NOTICE_PAUSED["it-IT"].format(name="Google Calendar")
    assert db.execute("SELECT status, message FROM connector_accounts").fetchone() == (
        "error", gp.PAUSED.format(name="Google Calendar"),
    )  # the reconnect-style state: red, with why; never a silent failure  # fmt: skip
    fake.reads_ask = {"list_calendars"}  # Google asks again at the next round: it stays paused, prompt kept

    async def sync() -> Any:
        async with mcp_env(db, secrets_key, fake, clock) as (google, pool):
            return await sync_calendar(pool, google, timezone="Europe/Rome", now=clock.now)

    assert run_async(sync).error == APPROVAL_NEEDED
    assert db.execute("SELECT message FROM connector_accounts").fetchone() == (
        gp.PAUSED.format(name="Google Calendar"),
    )
    assert db.execute("SELECT count(*) FROM google_prompts WHERE answered_at IS NULL").fetchone() == (1,)
    assert len(notices(db)) == 1  # no second notice for the same pause


# --- attachments --------------------------------------------------------------------------------------


def test_an_attachment_is_fetched_only_for_a_mail_a_task_points_at(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    pdf = b"%PDF-1.4 a bill"
    fake.add_message("t-bill", message("m-bill", "t-bill", attachments=[
        {"id": "a1", "partId": "1", "filename": "bolletta.pdf", "mimeType": "application/pdf", "_data": pdf}
    ]))  # fmt: skip

    async def go() -> bytes | None:
        async with mcp_env(db, secrets_key, fake, clock) as (google, _):
            with pytest.raises(AttachmentWithheld):  # no task points at it: no call at all
                await google.task_attachment("m-bill", "1")
            assert not [t for _, t, _ in fake.calls if t == "get_message"]
            db.execute(
                "INSERT INTO tasks (id, title, source_kind, source_ref, title_key, created_at, updated_at) "
                "VALUES (%s, 'Pagare la bolletta', 'email', 'm-bill', 'pagare bolletta', now(), now())",
                (uuid.uuid4(),),
            )
            return await google.task_attachment("m-bill", "1")

    assert run_async(go) == pdf
    (fetch,) = [a for _, t, a in fake.calls if t == "get_message"]
    assert fetch == {"messageId": "m-bill", "messageFormat": "RAW"}  # the one message, not the mailbox


# --- never Gmail SMTP or IMAP --------------------------------------------------------------------------


def test_no_gmail_smtp_or_imap_anywhere_in_the_package() -> None:
    """The product never opens Gmail's SMTP, IMAP or POP itself (Google's addendum: no way around MCP). The
    one IMAP client is the PEC inbox's (a certified-mail provider, never Google): it refuses Google's
    hosts."""
    mail = re.compile(r"\b(smtplib|imaplib|poplib|aiosmtplib|aioimaplib|imapclient)\b")
    google = re.compile(r"(smtp|imap|pop)\.(gmail|googlemail)\.com|XOAUTH2|https://mail\.google\.com/\s*$")
    users: set[str] = set()
    hosts: list[str] = []
    for path in sorted((CORE / "pisa").rglob("*.py")):
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if mail.search(line):
                users.add(str(path.relative_to(CORE)))
            if google.search(line):
                hosts.append(f"{path.relative_to(CORE)}:{n}")
    assert users == {"pisa/connectors/sources/pec.py"} and hosts == []
    assert not any("google" in u for u in users)
    for host in ("imap.gmail.com", "IMAP.GoogleMail.com.", "pop.gmail.com"):
        assert pec.google_host(host)
        with pytest.raises(SourceError):
            pec.read(lambda h, p: None, {}, {"imap_host": host}, T0.date())
    assert not pec.google_host("imaps.pec.example.it")


def test_only_the_persons_answer_reaches_google() -> None:
    """Pisa never answers Google's prompt by itself: an answer is sent only by `McpClient.relay`, which is
    called only where the person answered (the send's card, the app's prompt route)."""
    sources = {p: p.read_text() for p in (CORE / "pisa").rglob("*.py")}
    assert [p.name for p, t in sources.items() if "inputResponses" in t] == ["mcp.py"]
    relays = sorted(p.name for p, t in sources.items() if ".relay(" in t)
    assert relays == ["drafts_mcp.py", "google_prompts.py"]
    answers = [p.name for p, t in sources.items() if "PersonAnswer(" in t and p.name != "mcp.py"]
    assert sorted(answers) == ["actions.py", "google_prompts.py"]
    assert "ApprovalRequired" in (CORE / "pisa/services/google_sync.py").read_text()  # a held read pauses


# --- a saved approval: reads only, signed, never from the watch (v0.1.8 GW-4) -----------------------------


def _waiting(db: psycopg.Connection, fake: FakeMcp, tool: str, product: str = "gmail") -> str:
    """One of Google's prompts waiting for the user, as a background read (or a write) met it."""
    from tests.mcp_fake import APPROVAL_ENUM

    prompt_id = uuid.uuid4()
    arguments = {"query": "after:1"} if tool == "search_threads" else {"draftId": "d-1"}
    fake.prompts["state-w"] = {"name": tool, "arguments": arguments}
    data = {"tool": tool, "arguments": arguments, "key": "approval_choice", "request_state": "state-w",
            "title": "Allow Pisa?", "message": "", "field": "approval_choice",
            "choices": [[v, v] for v in APPROVAL_ENUM]}  # fmt: skip
    db.execute(
        "INSERT INTO google_prompts (id, product, prompt, created_at) VALUES (%s, %s, %s, now())",
        (prompt_id, product, Jsonb(data)),
    )
    return str(prompt_id)


def test_saving_google_s_approval_is_signed_always_and_never_from_the_watch(client, db, fake, auth) -> None:  # type: ignore[no-untyped-def]
    from tests.phone_signing import device_headers, register

    fake.reads_ask = {"search_threads"}
    prompt_id = _waiting(db, fake, "search_threads")
    route = f"/v1/connectors/google/prompts/{prompt_id}"
    (shown,) = client.get("/v1/connectors/google/prompts", headers=auth).json()["prompts"]
    assert shown["choices"] == ["once", "saved", "no"]  # a read: saving is offered
    unsigned = client.post(route, headers=auth, json={"choice": "saved"})
    assert unsigned.status_code == 403 and unsigned.json()["error"]["code"] == "biometric_required"
    private = register(client, auth)
    target = f"gmail:{prompt_id}"
    watch = client.post(route, headers=device_headers(client, auth, private, "google_saved_approval", target)
                        | {"X-Pisa-Origin": "watch"}, json={"choice": "saved"})  # fmt: skip
    assert watch.status_code == 400
    assert watch.json()["error"]["message"] == (
        "From the watch a request from Google can't be saved: answer it on the phone."
    )
    assert not fake.answers  # nothing reached Google
    signed = device_headers(client, auth, private, "google_saved_approval", target)
    allowed = client.post(route, headers=signed, json={"choice": "saved"})
    assert allowed.status_code == 200 and allowed.json()["status"] == "allowed", allowed.text
    assert [next(iter(a.values()))["content"] for a in fake.answers] == [
        {"approval_choice": "ALLOW_TOOL_ALWAYS"}
    ]
    assert db.execute("SELECT tool FROM google_saved_approvals WHERE product = 'gmail'").fetchone() == (
        "search_threads",
    )


def test_saving_google_s_approval_needs_a_presence_key_on_a_fresh_install(client, db, fake, auth) -> None:  # type: ignore[no-untyped-def]
    from tests.phone_signing import device_headers, register

    fake.reads_ask = {"search_threads"}
    prompt_id = _waiting(db, fake, "search_threads")
    route = f"/v1/connectors/google/prompts/{prompt_id}"
    target = f"gmail:{prompt_id}"
    plain = register(client, auth, "plain", kind="device")
    refused = client.post(
        route, headers=device_headers(client, auth, plain, "google_saved_approval", target, "plain"),
        json={"choice": "saved"},
    )  # fmt: skip
    assert refused.status_code == 403, refused.text
    assert refused.json()["error"]["code"] in ("signature_kind_required", "biometric_required")
    assert not fake.answers
    face = register(client, auth, "face", kind="presence")
    allowed = client.post(
        route, headers=device_headers(client, auth, face, "google_saved_approval", target, "face"),
        json={"choice": "saved"},
    )  # fmt: skip
    assert allowed.status_code == 200 and allowed.json()["status"] == "allowed", allowed.text


def test_a_write_s_prompt_is_never_saved_nor_relayed_as_saved(client, db, fake, auth) -> None:  # type: ignore[no-untyped-def]
    from pisa.connectors.google.mcp import GooglePrompt, PersonAnswer

    prompt_id = _waiting(db, fake, "send_message")
    (shown,) = client.get("/v1/connectors/google/prompts", headers=auth).json()["prompts"]
    assert shown["choices"] == ["once", "no"]  # never saved for a send
    refused = client.post(
        f"/v1/connectors/google/prompts/{prompt_id}", headers=auth, json={"choice": "saved"}
    )
    assert (
        refused.status_code == 400
        and refused.json()["error"]["message"] == "Google didn't offer that choice."
    )
    data = db.execute("SELECT prompt FROM google_prompts WHERE id = %s", (uuid.UUID(prompt_id),)).fetchone()
    assert data is not None
    mcp = client.app.state.runtime.google._mcp_client("Gmail")
    with pytest.raises(ConnectorError):  # the one place an answer reaches Google refuses it too
        client.portal.call(mcp.relay, PersonAnswer(GooglePrompt.from_json(data[0]), "ALLOW_TOOL_ALWAYS"))
    assert not fake.answers and not fake.sent


# --- the Google tables in erase and disconnect (v0.1.8 GW-1) ---------------------------------------------


def test_erase_takes_the_google_tables(db, app_settings) -> None:  # type: ignore[no-untyped-def]
    import asyncio
    from datetime import UTC

    from pisa.services import erase

    old = datetime(2026, 1, 5, 9, tzinfo=UTC)
    db.execute(
        "INSERT INTO google_pisa_event (approval_id, calendar_id, event_id, title, created_at) "
        "VALUES (%s, 'owner@example.org', 'mcpev1', 'Controllo', %s)",
        (uuid.uuid4(), old),
    )
    db.execute(
        "INSERT INTO google_prompts (id, product, prompt, created_at) VALUES (%s, 'gmail', '{}', %s)",
        (uuid.uuid4(), old),
    )
    db.execute(
        "INSERT INTO google_saved_approvals (product, granted_at, expires_at) VALUES ('gmail', %s, %s)",
        (old, old + timedelta(days=90)),
    )
    now = datetime(2026, 11, 29, 12, tzinfo=UTC)

    async def go() -> None:
        async with await psycopg.AsyncConnection.connect(app_settings.database_url, autocommit=True) as conn:
            for family in ("mail", "records"):
                await erase.delete(conn, family, now.date(), app_settings.timezone, now)

    asyncio.run(go())
    for table in ("google_pisa_event", "google_prompts", "google_saved_approvals"):
        assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,), table  # their erase takes it
    families = {p.table for parts in erase_rules.FAMILIES.values() for p in parts}
    assert {"google_pisa_event", "google_prompts", "google_saved_approvals"} <= families


def test_an_answered_prompt_is_purged_a_day_after_its_answer(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    for answered in (T0 - timedelta(days=2), T0 - timedelta(hours=2), None):
        db.execute(
            "INSERT INTO google_prompts (id, product, prompt, created_at, answered_at, answer) "
            "VALUES (%s, 'gmail', '{}', %s, %s, %s)",
            (uuid.uuid4(), T0 - timedelta(days=3), answered, "allowed" if answered else None),
        )

    async def go() -> int:
        clock.now = T0
        async with mcp_env(db, secrets_key, fake, clock) as (google, _):
            return await google.prompts.tick()

    run_async(go)
    rows = db.execute("SELECT answered_at FROM google_prompts ORDER BY answered_at NULLS LAST").fetchall()
    assert rows == [(T0 - timedelta(hours=2),), (None,)]  # Google's words and the query: gone after a day


# --- told once (v0.1.8 (v)) and the PEC host (v0.1.8) ------------------------------------------------------


def test_a_send_card_s_closing_is_told_once_per_approval(client, db, fake, auth) -> None:  # type: ignore[no-untyped-def]
    _, google = reviewed(client, fake, auth)
    approvals = client.app.state.runtime.approvals
    payload = db.execute("SELECT payload FROM approvals WHERE id = %s", (uuid.UUID(google["id"]),)).fetchone()
    assert payload is not None
    for _ in range(2):  # two paths close the same approval (the sweep, a late answer)
        client.portal.call(
            approvals._closed_without_running, uuid.UUID(google["id"]), "email_send", payload[0], "expired"
        )
    assert len([n for n in notices(db) if n.startswith(LAPSED["it-IT"])]) == 1


def test_the_pec_host_check_reads_the_name_as_idna() -> None:
    wide, ideographic = chr(0xFF0E), chr(0x3002)  # a fullwidth and an ideographic full stop
    for host in (f"imap.gmail{wide}com", f"imap.gmail{ideographic}com", f"IMAP.GOOGLEMAIL{wide}COM."):
        assert pec.google_host(host), host
        with pytest.raises(SourceError):
            pec.read(lambda h, p: None, {}, {"imap_host": host}, T0.date())
    assert not pec.google_host("imaps.pec.example.it")
