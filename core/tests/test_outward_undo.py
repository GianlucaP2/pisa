"""The Undo of an outward calendar change bound to the signing policy (contract 2.8, security review SG-7): an
undo whose calendar change Google tells other people about (`send_updates` other than "none": it emails the
attendees again) runs, above `device`, only signed (contract 2.10, A1 in 0.1.16: a key held is no key proved,
`tests/test_signed_undo.py`). Unsigned, nothing goes to Google: 403 `signature_kind_required` with `required`
over REST (the approval's Undo, a sheet's Undo button, the ledger's Undo), the signing line on the user's
words ("annulla"). 0.1.16: a quiet undo (the owner's own event) asks the same as its approval's class.

The computer's undos at `presence` fail on the line before it: each put the call back, Anna emailed."""

import uuid
from datetime import date
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from pisa.domain import actions as action_rules
from tests.phone_signing import challenge, decide, resume, sign, signed_approval
from tests.test_acting import act, patches, row
from tests.test_acting import google as google  # the fixture
from tests.test_ledger_and_autonomy import decision
from tests.test_outward_calendar import ANNA, call, card, move_call
from tests.test_signing_policy import set_policy
from tests.test_unsigned_approvals import PHONE_KEYS
from tests.test_unsigned_approvals import cli as cli  # the fixtures
from tests.test_unsigned_approvals import phone as phone


def moved_with_anna(client: Any, db: psycopg.Connection, google: Any, said_on: str, phone_auth: Any) -> str:
    """«Call con Anna» moved to 16:00 on `said_on`'s words, its card approved by the phone's one tap: Anna is
    emailed once. The approval's id. At `presence` a tap is no yes (PK-2): the phone signs it with its key."""
    call(google, db, ANNA)
    move_call(client, said_on)
    approval_id = card(db)
    (phone_id,) = PHONE_KEYS
    floor = db.execute("SELECT floors->>'send' FROM signing_policy").fetchone()[0]  # type: ignore[index]
    if floor == "device":  # a policy at `device`: the tap is the yes
        done = decide(client, phone_auth, approval_id)
    else:
        body = signed_approval(client, phone_auth, PHONE_KEYS[phone_id], approval_id, "face")
        done = resume(client, phone_auth, approval_id, body)
    assert done.status_code == 200 and done.json()["status"] == "done", done.text
    ((_, _, params, _),) = patches(google)
    assert params["sendUpdates"] == ["all"]
    return approval_id


def signed_undo(client: Any, phone_auth: dict[str, str], approval_id: str) -> Any:
    """The phone's Undo signed over its `pisa-undo/1` challenge by its presence key (contract 2.10)."""
    (phone_id,) = PHONE_KEYS
    c = challenge(
        client, phone_auth, action="undo", approval_id=approval_id, interrupt_id=f"undo-{approval_id}"
    )
    body = {"nonce": c["nonce"], "signature": sign(PHONE_KEYS[phone_id], c["canonical"]), "keyId": "face"}
    return client.post(f"/v1/approvals/{approval_id}/undo", headers=phone_auth, json=body)


def undone_at(db: psycopg.Connection, approval_id: str) -> Any:
    (at,) = db.execute("SELECT undone_at FROM approvals WHERE id = %s", (uuid.UUID(approval_id),)).fetchone()  # type: ignore[misc]
    return at


def undo_sheet(db: psycopg.Connection, approval_id: str) -> str:
    """A «Fatto» sheet whose one button is the approval's Undo."""
    sheet = uuid.uuid4()
    button = {"id": "a1", "label": "Annulla: Call con Anna", "style": "undo", "do": "undo_approval",
              "ref": approval_id}  # fmt: skip
    db.execute(
        "INSERT INTO ritual_sheets (id, ritual, day, data, actions, created_at) VALUES "
        "(%s, 'closing', %s, '{}', %s, now())",
        (sheet, date(2026, 10, 20), Jsonb([button])),
    )
    return f"sheet:{sheet}"


def ledger_line(db: psycopg.Connection, clock: Any, approval_id: str) -> str:
    """The ledger's line of the approval (the user's words that asked for it), its Undo available."""
    return "decision:" + decision(db, "move_event", ref=approval_id, move="propose", at=clock.now)


# --- a computer at presence: refused, nothing sent ---------------------------------------------------------


def test_at_presence_a_computer_s_undo_of_an_outward_move_is_refused_nothing_sent(  # type: ignore[no-untyped-def]
    client, db, clock, google, phone, cli
) -> None:
    """The approval's Undo, a sheet's Undo button and the ledger's Undo, tapped on the computer that holds
    only its device key: each is 403 `signature_kind_required` (`required` presence), Google is not called
    again and the change can still be undone (red before: the first put it back, Anna emailed)."""
    set_policy(db, "presence")
    phone_id, phone_auth = phone
    _, cli_auth = cli
    approval_id = moved_with_anna(client, db, google, phone_id, phone_auth)
    line = ledger_line(db, clock, approval_id)
    refused = client.post(f"/v1/approvals/{approval_id}/undo", headers=cli_auth)
    assert refused.status_code == 403, refused.text
    error = refused.json()["error"]
    assert (error["code"], error["required"]) == ("signature_kind_required", "presence")
    tapped = client.post(f"/v1/sheets/{undo_sheet(db, approval_id)}/actions/a1", headers=cli_auth)
    assert tapped.status_code == 403, tapped.text
    assert tapped.json()["error"]["code"] == "signature_kind_required"
    ledger = client.post(f"/v1/ledger/{line}/undo", headers=cli_auth)
    assert ledger.status_code == 403, ledger.text
    assert ledger.json()["error"]["code"] == "signature_kind_required"
    assert len(patches(google)) == 1 and undone_at(db, approval_id) is None


def test_at_presence_a_computer_s_annulla_is_refused_and_the_phone_s_undo_runs(  # type: ignore[no-untyped-def]
    client, db, google, phone, cli
) -> None:
    """The computer's words moved the call (its card approved on the phone); its "annulla" is below the send
    floor: the signing line, nothing sent (red before: it put the call back). The phone's signed Undo then
    runs, Anna told: sendUpdates all (0.1.16: its unsigned Undo is refused, `tests/test_signed_undo.py`)."""
    set_policy(db, "presence")
    _, phone_auth = phone
    cli_id, _ = cli
    approval_id = moved_with_anna(client, db, google, cli_id, phone_auth)
    actions = client.app.state.runtime.actions
    said = act(client, actions.undo_last_change, said="annulla", device=uuid.UUID(cli_id))
    assert said == f"Not undone: {action_rules.word('it-IT', 'face_id')}"
    assert len(patches(google)) == 1 and undone_at(db, approval_id) is None
    undone = signed_undo(client, phone_auth, approval_id)
    assert undone.status_code == 200, undone.text
    (_, (_, _, params, _)) = patches(google)
    assert params["sendUpdates"] == ["all"] and undone_at(db, approval_id) is not None


# --- at device: the computer's undo runs -------------------------------------------------------------------


def test_at_device_the_computer_s_undo_of_an_outward_move_runs(client, db, google, cli) -> None:  # type: ignore[no-untyped-def]
    set_policy(db, "device")
    cli_id, cli_auth = cli
    approval_id = moved_with_anna(client, db, google, cli_id, cli_auth)
    undone = client.post(f"/v1/approvals/{approval_id}/undo", headers=cli_auth)
    assert undone.status_code == 200, undone.text
    (_, (_, _, params, _)) = patches(google)
    assert params["sendUpdates"] == ["all"]


# --- a quiet undo: its approval's class too (0.1.16) -------------------------------------------------------


def test_at_presence_a_quiet_undo_from_the_computer_is_refused_and_the_phone_s_signed_undo_runs(  # type: ignore[no-untyped-def]
    client, db, google, phone, cli
) -> None:
    """The owner's own event, no one to tell: the computer moved it on its words (at `device`: above it the
    words are a card, PK-3), the policy since raised to presence. 0.1.16 (A1): its unsigned Undo is below the
    `send` floor (was: it ran, as a quiet undo was not bound to the policy); the phone's signed Undo puts it
    back."""
    set_policy(db, "device")
    cli_id, cli_auth = cli
    _, phone_auth = phone
    call(google, db)
    move_call(client, cli_id)
    approval_id = row(db)[0]
    set_policy(db, "presence")
    refused = client.post(f"/v1/approvals/{approval_id}/undo", headers=cli_auth)
    assert refused.status_code == 403, refused.text
    assert refused.json()["error"]["required"] == "presence" and len(patches(google)) == 1
    undone = signed_undo(client, phone_auth, str(approval_id))
    assert undone.status_code == 200, undone.text
    (_, (_, _, params, _)) = patches(google)
    assert params["sendUpdates"] == ["none"]
