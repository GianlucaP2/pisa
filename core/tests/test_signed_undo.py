"""The signed undo (contract 2.10, ruled A1 in 0.1.16): an approval is taken back under the signing policy of
its own class (`send`, or `money`). Under a policy stricter than `device` the undo is signed: an `undo`
challenge (`POST /v1/phone/challenge`, `interrupt_id` `undo-<approval_id>`, the `pisa-undo/1` text), its
signature in the body of `POST /v1/approvals/{id}/undo`, checked as a signed approve is (the nonce once, in
time, a key of this device, a kind the policy accepts, the approval's digest under the policy in force). A key
held is no key proved: the phone that holds a presence key and undoes unsigned is refused like the computer
(0.1.15 let it through, `held_key_counts`). At `device` an unsigned undo runs as before. The row records how
it was undone (`undone_auth`, `undone_key_kind`), and migration 0047 holds a signed undo above `device` in the
database.

The phone's refusal fails on the line before it: at presence the phone's unsigned undo put the call back, Anna
emailed."""

import inspect
import uuid
from datetime import timedelta
from typing import Any

import psycopg
import pytest

from pisa.domain import approval_sign
from pisa.services.approvals import ApprovalsService
from tests.conftest import pair_v2_key
from tests.phone_signing import challenge, shown_digest, sign
from tests.test_acting import google as google  # the fixture
from tests.test_acting import patches
from tests.test_outward_undo import moved_with_anna, undone_at
from tests.test_signing_policy import set_policy, stored_key
from tests.test_unsigned_approvals import PHONE_KEYS
from tests.test_unsigned_approvals import cli as cli  # the fixtures
from tests.test_unsigned_approvals import phone as phone


def undo_challenge(client: Any, auth: dict[str, str], approval_id: str) -> dict[str, Any]:
    return challenge(client, auth, action="undo", approval_id=approval_id, interrupt_id=f"undo-{approval_id}")


def signed_undo(
    client: Any, auth: dict[str, str], private: Any, approval_id: str, key_id: str = "face"
) -> dict[str, str]:
    """The body of an undo signed over its `pisa-undo/1` challenge."""
    c = undo_challenge(client, auth, approval_id)
    return {"nonce": c["nonce"], "signature": sign(private, c["canonical"]), "keyId": key_id}


def undo(client: Any, auth: dict[str, str], approval_id: str, body: dict[str, str] | None = None) -> Any:
    return client.post(f"/v1/approvals/{approval_id}/undo", headers=auth, json=body)


def recorded(db: psycopg.Connection, approval_id: str) -> tuple[Any, Any]:
    return db.execute(  # type: ignore[return-value]
        "SELECT undone_auth, undone_key_kind FROM approvals WHERE id = %s", (uuid.UUID(approval_id),)
    ).fetchone()


def error(response: Any) -> dict[str, Any]:
    return response.json()["error"]  # type: ignore[no-any-return]


@pytest.fixture
def at_presence(client, db, google, phone) -> str:  # type: ignore[no-untyped-def]
    """«Call con Anna» moved at `presence` by the phone's signed yes, Anna emailed once: the approval's id."""
    set_policy(db, "presence")
    phone_id, phone_auth = phone
    return moved_with_anna(client, db, google, phone_id, phone_auth)


# --- unsigned above device: refused for everyone ------------------------------------------------------------


def test_held_key_counts_is_gone() -> None:
    """No unsigned path above `device` remains: the outward undo's exception is removed with its parameter."""
    assert "held_key_counts" not in inspect.signature(ApprovalsService._unsigned_below).parameters


def test_at_presence_the_phone_s_unsigned_undo_is_refused_though_it_holds_a_presence_key(  # type: ignore[no-untyped-def]
    client, db, google, phone, at_presence
) -> None:
    _, phone_auth = phone
    refused = undo(client, phone_auth, at_presence)
    assert refused.status_code == 403, refused.text
    assert (error(refused)["code"], error(refused)["required"]) == ("signature_kind_required", "presence")
    assert len(patches(google)) == 1 and undone_at(db, at_presence) is None


def test_at_presence_a_device_key_only_client_s_unsigned_undo_is_refused(  # type: ignore[no-untyped-def]
    client, db, google, cli, at_presence
) -> None:
    _, cli_auth = cli
    refused = undo(client, cli_auth, at_presence)
    assert refused.status_code == 403, refused.text
    assert (error(refused)["code"], error(refused)["required"]) == ("signature_kind_required", "presence")
    assert len(patches(google)) == 1 and undone_at(db, at_presence) is None


# --- signed: it runs, and the row says how ------------------------------------------------------------------


def test_the_undo_challenge_is_the_pisa_undo_text_the_phone_rebuilds(  # type: ignore[no-untyped-def]
    client, db, phone, at_presence
) -> None:
    phone_id, phone_auth = phone
    c = undo_challenge(client, phone_auth, at_presence)
    assert (c["action"], c["floor"]) == ("undo", "presence")
    server = c["canonical"].split("\n")[1].removeprefix("server=")
    assert c["canonical"] == approval_sign.canonical_undo(
        server=server, device=phone_id, interrupt_id=f"undo-{at_presence}",
        digest_hex=shown_digest(client, phone_auth, at_presence), policy=c["policy"], floor="presence",
        nonce=c["nonce"], expires_at=c["expires_at"],
    )  # fmt: skip
    (stored,) = db.execute("SELECT action FROM phone_challenges WHERE nonce = %s", (c["nonce"],)).fetchone()  # type: ignore[misc]
    assert stored == "undo"


def test_at_presence_a_signed_undo_runs_and_records_its_key_kind(  # type: ignore[no-untyped-def]
    client, db, google, phone, at_presence
) -> None:
    phone_id, phone_auth = phone
    body = signed_undo(client, phone_auth, PHONE_KEYS[phone_id], at_presence)
    body["digest"] = shown_digest(client, phone_auth, at_presence)
    undone = undo(client, phone_auth, at_presence, body)
    assert undone.status_code == 200, undone.text
    (_, (_, _, params, _)) = patches(google)
    assert params["sendUpdates"] == ["all"] and undone_at(db, at_presence) is not None
    assert recorded(db, at_presence) == ("signed", "presence")


def test_at_device_an_unsigned_undo_runs_as_before(client, db, google, cli) -> None:  # type: ignore[no-untyped-def]
    set_policy(db, "device")
    cli_id, cli_auth = cli
    approval_id = moved_with_anna(client, db, google, cli_id, cli_auth)
    undone = undo(client, cli_auth, approval_id)
    assert undone.status_code == 200, undone.text
    assert undone_at(db, approval_id) is not None and recorded(db, approval_id) == ("device", "device")


# --- what a signed undo is refused with ---------------------------------------------------------------------


def test_a_replayed_nonce_is_refused(client, db, google, phone, at_presence) -> None:  # type: ignore[no-untyped-def]
    """The nonce is spent at the first try, either way: a wrong signature spends it, the right one then finds
    it used."""
    phone_id, phone_auth = phone
    body = signed_undo(client, phone_auth, PHONE_KEYS[phone_id], at_presence)
    wrong = undo(client, phone_auth, at_presence, body | {"signature": sign(PHONE_KEYS[phone_id], "other")})
    assert wrong.status_code == 403 and error(wrong)["code"] == "biometric_required", wrong.text
    replayed = undo(client, phone_auth, at_presence, body)
    assert replayed.status_code == 403 and error(replayed)["code"] == "biometric_required", replayed.text
    assert len(patches(google)) == 1 and undone_at(db, at_presence) is None


def test_an_expired_challenge_is_refused(client, db, google, clock, phone, at_presence) -> None:  # type: ignore[no-untyped-def]
    phone_id, phone_auth = phone
    body = signed_undo(client, phone_auth, PHONE_KEYS[phone_id], at_presence)
    clock.now += timedelta(minutes=6)
    late = undo(client, phone_auth, at_presence, body)
    assert late.status_code == 403 and error(late)["code"] == "biometric_required", late.text
    assert len(patches(google)) == 1 and undone_at(db, at_presence) is None


def test_a_signature_for_another_approval_is_refused(client, db, google, phone, at_presence) -> None:  # type: ignore[no-untyped-def]
    phone_id, phone_auth = phone
    other = uuid.uuid4()
    db.execute(
        "CREATE TEMP TABLE other_approval AS SELECT * FROM approvals WHERE id = %s", (uuid.UUID(at_presence),)
    )
    db.execute("UPDATE other_approval SET id = %s", (other,))
    db.execute("INSERT INTO approvals SELECT * FROM other_approval")
    body = signed_undo(client, phone_auth, PHONE_KEYS[phone_id], str(other))
    refused = undo(client, phone_auth, at_presence, body)
    assert refused.status_code == 403 and error(refused)["code"] == "biometric_required", refused.text
    assert len(patches(google)) == 1 and undone_at(db, at_presence) is None


def test_a_signature_by_another_device_is_refused(client, db, google, phone, at_presence) -> None:  # type: ignore[no-untyped-def]
    """The iPad's undo challenge, signed by its own presence key, sent by the iPhone: the challenge and the
    key are the iPad's; and the iPhone's challenge signed by the iPad's key: not this device's key."""
    _, phone_auth = phone
    ipad_id, token, _ = pair_v2_key(db, "iPad", "ios")
    ipad_auth = {"Authorization": f"Bearer {token}"}
    ipad_key = stored_key(db, ipad_id, "pad", "presence")
    theirs = signed_undo(client, ipad_auth, ipad_key, at_presence, key_id="pad")
    sent = undo(client, phone_auth, at_presence, theirs)
    assert sent.status_code == 403 and error(sent)["code"] == "biometric_required", sent.text
    mine = signed_undo(client, phone_auth, ipad_key, at_presence, key_id="pad")
    sent = undo(client, phone_auth, at_presence, mine)
    assert sent.status_code == 403 and error(sent)["code"] == "biometric_required", sent.text
    assert len(patches(google)) == 1 and undone_at(db, at_presence) is None


def test_a_weaker_key_kind_is_refused(client, db, google, phone, at_presence) -> None:  # type: ignore[no-untyped-def]
    """The policy now asks `biometric` for `send`: the phone's presence key is too weak to take it back."""
    phone_id, phone_auth = phone
    set_policy(db, "biometric")
    body = signed_undo(client, phone_auth, PHONE_KEYS[phone_id], at_presence)
    weak = undo(client, phone_auth, at_presence, body)
    assert weak.status_code == 403, weak.text
    assert (error(weak)["code"], error(weak)["required"]) == ("signature_kind_required", "biometric")
    assert len(patches(google)) == 1 and undone_at(db, at_presence) is None


def test_a_digest_that_is_not_the_approval_s_is_refused(client, db, google, phone, at_presence) -> None:  # type: ignore[no-untyped-def]
    phone_id, phone_auth = phone
    body = signed_undo(client, phone_auth, PHONE_KEYS[phone_id], at_presence) | {"digest": "0" * 64}
    changed = undo(client, phone_auth, at_presence, body)
    assert changed.status_code == 409 and error(changed)["code"] == "approval_changed", changed.text
    assert len(patches(google)) == 1 and undone_at(db, at_presence) is None


def test_the_undo_window_still_applies_to_a_signed_undo(
    client, db, google, clock, phone, at_presence
) -> None:  # type: ignore[no-untyped-def]
    phone_id, phone_auth = phone
    body = signed_undo(client, phone_auth, PHONE_KEYS[phone_id], at_presence)
    db.execute(
        "UPDATE approvals SET undo_until = %s WHERE id = %s",
        (clock.now - timedelta(minutes=1), uuid.UUID(at_presence)),
    )
    over = undo(client, phone_auth, at_presence, body)
    assert error(over)["code"] == "approval_expired", over.text
    assert len(patches(google)) == 1 and undone_at(db, at_presence) is None


def test_a_signed_undo_is_taken_once(client, db, google, phone, at_presence) -> None:  # type: ignore[no-untyped-def]
    """A second signature over a fresh challenge undoes nothing; once undone, no undo challenge is issued."""
    phone_id, phone_auth = phone
    first_body = signed_undo(client, phone_auth, PHONE_KEYS[phone_id], at_presence)
    second_body = signed_undo(client, phone_auth, PHONE_KEYS[phone_id], at_presence)
    first = undo(client, phone_auth, at_presence, first_body)
    assert first.status_code == 200, first.text
    again = undo(client, phone_auth, at_presence, second_body)
    assert error(again)["code"] == "approval_decided", again.text
    asked = client.post(
        "/v1/phone/challenge",
        json={"action": "undo", "approval_id": at_presence, "interrupt_id": f"undo-{at_presence}"},
        headers=phone_auth,
    )
    assert error(asked)["code"] == "approval_decided", asked.text
    assert len(patches(google)) == 2


# --- the database -------------------------------------------------------------------------------------------


def test_the_database_refuses_an_unsigned_undo_of_an_approval_decided_above_device(  # type: ignore[no-untyped-def]
    db, at_presence
) -> None:
    key = uuid.UUID(at_presence)
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("UPDATE approvals SET undone_at = now(), undone_auth = 'device' WHERE id = %s", (key,))
    db.execute("UPDATE approvals SET undone_at = now(), undone_auth = 'signed' WHERE id = %s", (key,))


def _says_how(db: psycopg.Connection, approval_id: str, expected: tuple[str, str]) -> None:
    """A1: `ApprovalsService.undo` writes `signed` or `device`, never NULL and never `legacy` (only rows
    undone before migration 0047 are `legacy`); the database refuses either on a row undone now."""
    assert undone_at(db, approval_id) is not None and recorded(db, approval_id) == expected
    for auth in (None, "legacy"):
        with pytest.raises(psycopg.errors.CheckViolation):
            db.execute(  # undone now: after the migration
                "UPDATE approvals SET undone_at = now(), undone_auth = %s WHERE id = %s",
                (auth, uuid.UUID(approval_id)),
            )


def test_a_signed_undo_says_signed_never_null_or_legacy(  # type: ignore[no-untyped-def]
    client, db, google, phone, at_presence
) -> None:
    phone_id, phone_auth = phone
    body = signed_undo(client, phone_auth, PHONE_KEYS[phone_id], at_presence)
    assert undo(client, phone_auth, at_presence, body).status_code == 200
    _says_how(db, at_presence, ("signed", "presence"))


def test_an_unsigned_undo_at_device_says_device_never_null_or_legacy(  # type: ignore[no-untyped-def]
    client, db, google, cli
) -> None:
    set_policy(db, "device")
    cli_id, cli_auth = cli
    approval_id = moved_with_anna(client, db, google, cli_id, cli_auth)
    assert undo(client, cli_auth, approval_id).status_code == 200
    _says_how(db, approval_id, ("device", "device"))


# --- the ledger's Undo is the same signed undo (A1) ---------------------------------------------------------


def _ledger_undo(client: Any, auth: dict[str, str], line: str, body: dict[str, str] | None = None) -> Any:
    return client.post(f"/v1/ledger/{line}/undo", headers=auth, json=body)


def test_ledger_undo_at_presence_unsigned_is_refused_and_signed_runs(  # type: ignore[no-untyped-def]
    client, db, clock, google, phone, at_presence
) -> None:
    from tests.test_outward_undo import ledger_line

    phone_id, phone_auth = phone
    line = ledger_line(db, clock, at_presence)
    refused = _ledger_undo(client, phone_auth, line)
    assert refused.status_code == 403, refused.text
    assert error(refused)["code"] == "signature_kind_required"
    assert len(patches(google)) == 1 and undone_at(db, at_presence) is None
    body = signed_undo(client, phone_auth, PHONE_KEYS[phone_id], at_presence)
    undone = _ledger_undo(client, phone_auth, line, body)
    assert undone.status_code == 200, undone.text
    assert undone.json()["undo"]["available"] is False and undone.json()["approval_id"] == at_presence
    assert undone_at(db, at_presence) is not None and recorded(db, at_presence) == ("signed", "presence")


def test_ledger_line_names_its_approval_only_when_approval_backed(  # type: ignore[no-untyped-def]
    client, db, clock, google, phone, at_presence
) -> None:
    from tests.test_ledger_and_autonomy import decision, task
    from tests.test_outward_undo import ledger_line

    _, phone_auth = phone
    backed = ledger_line(db, clock, at_presence)
    aged = task(db, "Rinnovare l'abbonamento", status="dismissed")
    local = "decision:" + decision(db, "aging", "pisa_initiative", ref=aged, at=clock.now)
    week = client.get("/v1/ledger", headers=phone_auth).json()
    lines = {ln["id"]: ln for d in week["days"] for ln in d["lines"]}
    assert lines[backed]["approval_id"] == at_presence
    assert lines[local].get("approval_id") is None


def test_a_body_on_a_non_approval_ledger_line_is_a_validation_failure(  # type: ignore[no-untyped-def]
    client, db, clock, google, phone, at_presence
) -> None:
    from tests.test_ledger_and_autonomy import decision, task

    phone_id, phone_auth = phone
    aged = task(db, "Rinnovare l'abbonamento", status="dismissed")
    local = "decision:" + decision(db, "aging", "pisa_initiative", ref=aged, at=clock.now)
    body = signed_undo(client, phone_auth, PHONE_KEYS[phone_id], at_presence)
    refused = _ledger_undo(client, phone_auth, local, body)
    assert refused.status_code == 400 and error(refused)["code"] == "validation_failed"
    assert db.execute("SELECT status FROM tasks WHERE id = %s", (aged,)).fetchone() == ("dismissed",)
