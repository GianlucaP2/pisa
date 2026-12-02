"""D (contract 2.8): an email approval that has a draft says which one (`draft_ref`, the draft's id) and
where it opens in Gmail (`gmail_url`), on `Approval` (list, detail, creation) and in the live interrupt's
metadata (`draftRef`, `gmailUrl`); null on every other approval and while no draft exists."""

import uuid
from datetime import datetime
from typing import Any

import pytest
from pisa_conformance.validate import errors

from pisa.services import approval_runs
from tests.conftest import pair_v2
from tests.test_approvals_v2 import auth, create, ended, interrupt_of
from tests.test_live_v2_socket import connect, opened
from tests.test_live_v2_socket import hello as live_hello

LINK = "https://mail.google.com/mail/u/0/#drafts?compose=example-message-id"
AT = datetime.fromisoformat("2026-10-29T10:00:00+01:00")


@pytest.fixture
def device(db: Any) -> tuple[str, str]:
    return pair_v2(db)


def draft(db: Any, *, url: str | None = LINK) -> uuid.UUID:
    draft_id = uuid.uuid4()
    db.execute(
        "INSERT INTO email_drafts (id, gmail_draft_id, thread_id, reply_to_id, in_reply_to, to_addresses, "
        "outsiders, subject, body, created_at, updated_at, gmail_url) VALUES (%s, 'g1', 't', 'm1', '<x>', "
        "ARRAY['anna@example.com'], ARRAY[]::text[], 'Re: Parcel', 'Hello Anna.', %s, %s, %s)",
        (draft_id, AT, AT, url),
    )
    return draft_id


def email_approval(client: Any, device_id: str, draft_id: uuid.UUID | str) -> dict[str, Any]:
    approvals = client.app.state.runtime.approvals
    return client.portal.call(  # type: ignore[no-any-return]
        lambda: approvals.create(
            "email_send",
            "Send the reply to Anna?",
            ["To: anna@example.com"],
            {"draft_id": str(draft_id), "version": 1, "lang": "en-US", "names": ["Anna"]},
            device_id=uuid.UUID(device_id),
            lang="en-US",
        )
    )


def test_an_email_approval_with_a_draft_carries_its_ref_and_gmail_url_everywhere(client, device, db) -> None:  # type: ignore[no-untyped-def]
    device_id, token = device
    draft_id = draft(db)
    made = email_approval(client, device_id, draft_id)
    assert made["draft_ref"] == str(draft_id) and made["gmail_url"] == LINK  # the view `create` returns
    listed = client.get("/v1/approvals", headers=auth(token)).json()["approvals"]
    assert [(a["draft_ref"], a["gmail_url"]) for a in listed] == [(str(draft_id), LINK)]
    shown = client.get(f"/v1/approvals/{made['id']}", headers=auth(token)).json()
    assert (shown["draft_ref"], shown["gmail_url"]) == (str(draft_id), LINK)
    assert client.get(f"/v1/drafts/{draft_id}", headers=auth(token)).json()["gmail_url"] == LINK


def test_a_draft_without_a_gmail_url_has_a_ref_and_a_null_url(client, device, db) -> None:  # type: ignore[no-untyped-def]
    device_id, token = device
    draft_id = draft(db, url=None)
    made = email_approval(client, device_id, draft_id)
    shown = client.get(f"/v1/approvals/{made['id']}", headers=auth(token)).json()
    assert (shown["draft_ref"], shown["gmail_url"]) == (str(draft_id), None)


def test_no_draft_means_null_ref_and_null_url(client, device, db) -> None:  # type: ignore[no-untyped-def]
    device_id, token = device
    calendar = create(client, device_id)
    assert client.get(f"/v1/approvals/{calendar}", headers=auth(token)).json()["draft_ref"] is None
    gone = email_approval(client, device_id, uuid.uuid4())  # a draft that was deleted (kept 90 days)
    for found in client.get("/v1/approvals?status=all", headers=auth(token)).json()["approvals"]:
        assert found["draft_ref"] is None and found["gmail_url"] is None, found["id"]
    assert client.get(f"/v1/approvals/{gone['id']}", headers=auth(token)).json()["gmail_url"] is None


def test_the_live_interrupt_carries_draft_ref_and_gmail_url_only_for_an_email_with_a_draft(  # type: ignore[no-untyped-def]
    client, device, db
) -> None:
    device_id, _ = device
    draft_id = draft(db)
    with connect(client, device[1]) as ws:
        app = opened(ws, live_hello(device_id))
        mail = email_approval(client, device_id, draft_id)["id"]
        cal = create(client, device_id)
        mail_frames = ended(app, f"pisa-approval:{mail}")
        cal_frames = ended(app, f"pisa-approval:{cal}")
        app.check()
    _, mail_interrupt = interrupt_of(mail_frames)
    _, cal_interrupt = interrupt_of(cal_frames)
    meta = mail_interrupt["metadata"]["pisa"]
    assert meta["draftRef"] == str(draft_id) and meta["gmailUrl"] == LINK
    assert (
        "draftRef" not in cal_interrupt["metadata"]["pisa"]
        and "gmailUrl" not in cal_interrupt["metadata"]["pisa"]
    )


def test_the_interrupt_schema_allows_the_two_fields_and_nothing_else_new() -> None:
    from pisa.domain import approval_sign

    base = {
        "interrupt_id": "int-x", "approval_id": "0" * 8 + "-0000-0000-0000-" + "0" * 12, "kind": "email_send",
        "requires_biometric": False, "digest_hex": "a" * 64, "recipients_count": 1, "undo_minutes": None,
        "expires_at": "2026-10-29T10:10:00+01:00", "server": "Qm7Zr2XcSynthetic0Id0000aB",
    }  # fmt: skip
    interrupt = approval_sign.interrupt_for(**base)
    interrupt["metadata"]["pisa"] |= {"draftRef": str(uuid.uuid4()), "gmailUrl": LINK}
    ref = "urn:pisa:contract:2:extensions#/$defs/ApprovalInterrupt"
    assert errors(interrupt, ref) == []
    interrupt["metadata"]["pisa"]["other"] = 1
    assert errors(interrupt, ref) != []


def test_the_outgoing_approval_defaults_to_no_link() -> None:
    from pisa.ports.push import OutgoingApproval

    out = OutgoingApproval("i", "email_send", "s", [], False, "2026-10-29T10:10:00+01:00", None)
    assert (out.draft_ref, out.gmail_url) == (None, None) and approval_runs.interrupt_of(out) is None
