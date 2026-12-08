"""PK-3 (E1, A1's ruling): above the `device` signing policy the user's words are no decision for an
owner-only, undoable change either. `ApprovalsService.act` (which ran a quiet change of the owner's own at
once, as `done`, from any device token) now makes it a pending card, the same one the other cards use
(origin `words`), and runs nothing: the phone signs it like any card, an unsigned yes is refused. At
`device` the words still run it, recording `decided_policy = 'device'` (migration 0045). Money, Pisa's code
and outward changes are unchanged."""

import uuid
from typing import Any

import psycopg
import pytest

from pisa.domain.errors import PisaError
from tests.actions_fake import OWNER
from tests.conftest import pair_v2_key
from tests.phone_signing import decide, resume, signed_approval
from tests.test_acting import google as google  # the fixture
from tests.test_acting import patches
from tests.test_approvals import dinner
from tests.test_outward_calendar import PAOLA, call, move_call
from tests.test_signing_policy import set_policy, stored_key
from tests.test_unsigned_approvals import cli as cli  # the fixtures

POLICIES = ["presence", "biometric"]


def phone_at(db: psycopg.Connection, kind: str) -> tuple[str, dict[str, str], Any]:
    """An iPhone holding a key of `kind`."""
    device_id, token, _ = pair_v2_key(db, "iPhone", "ios")
    return device_id, {"Authorization": f"Bearer {token}"}, stored_key(db, device_id, "face", kind)


def rows(db: psycopg.Connection) -> list[tuple[Any, ...]]:
    return db.execute(
        "SELECT status, origin, decided_auth, decided_key_kind, decided_policy, id FROM approvals"
    ).fetchall()


def own_move_payload() -> dict[str, Any]:
    from tests.assistant_env import rome

    return {
        "calendar_id": "primary", "event_id": "ev-call", "title": "Call con Anna", "lang": "it-IT",
        "start": {"dateTime": rome(2026, 10, 20, 16).isoformat(), "timeZone": "Europe/Rome"},
        "end": {"dateTime": rome(2026, 10, 20, 16, 30).isoformat(), "timeZone": "Europe/Rome"},
        "before": {}, "updated": None, "etag": None, "when": "mar 20 ott alle 16:00",
        "old_when": "mar 20 ott alle 15:00", "send_updates": "none", "notified": [],
    }  # fmt: skip


# --- typed words (the conversation tool) -----


@pytest.mark.parametrize("policy", POLICIES)
def test_above_device_typed_words_make_a_pending_card_nothing_runs(client, db, google, policy) -> None:  # type: ignore[no-untyped-def]
    set_policy(db, policy)
    phone_id, _, _ = phone_at(db, policy)
    call(google, db)
    out = move_call(client, phone_id)
    assert not patches(google)
    ((status, origin, auth, key_kind, decided_policy, _),) = rows(db)
    assert (status, origin, auth, key_kind, decided_policy) == ("pending", "words", None, None, None)
    assert "needs_yes" in out and "NOT done" in out  # the model is told a card waits (existing text)


@pytest.mark.parametrize("policy", POLICIES)
def test_above_device_signed_approve_of_that_card_runs_it_and_records(client, db, google, policy) -> None:  # type: ignore[no-untyped-def]
    set_policy(db, policy)
    phone_id, auth, private = phone_at(db, policy)
    call(google, db)
    move_call(client, phone_id)
    approval_id = str(rows(db)[0][5])
    body = signed_approval(client, auth, private, approval_id, "face")
    done = resume(client, auth, approval_id, body)
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "done" and len(patches(google)) == 1
    ((status, _, decided_auth, key_kind, decided_policy, _),) = rows(db)
    assert (status, decided_auth, key_kind, decided_policy) == ("done", "signed", policy, policy)


@pytest.mark.parametrize("policy", POLICIES)
def test_above_device_unsigned_approve_of_that_card_is_refused(client, db, google, policy) -> None:  # type: ignore[no-untyped-def]
    set_policy(db, policy)
    phone_id, auth, _ = phone_at(db, policy)
    call(google, db)
    move_call(client, phone_id)
    approval_id = str(rows(db)[0][5])
    refused = decide(client, auth, approval_id)
    assert refused.status_code == 403, refused.text
    assert refused.json()["error"]["code"] == "signature_kind_required"
    assert rows(db)[0][0] == "pending" and not patches(google)


# --- spoken words (a voice yes to an option, and act() itself with the voice auth) -----


@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize("auth_how", ["words", "voice"])
def test_above_device_act_with_spoken_or_typed_auth_is_a_card(client, db, google, policy, auth_how) -> None:  # type: ignore[no-untyped-def]
    set_policy(db, policy)
    phone_id, _, _ = phone_at(db, policy)
    call(google, db)
    approvals = client.app.state.runtime.approvals
    view = client.portal.call(
        lambda: approvals.act(
            "calendar_move",
            "Sposto «Call con Anna»",
            [],
            own_move_payload(),
            device_id=uuid.UUID(phone_id),
            lang="it-IT",
            auth=auth_how,  # type: ignore[arg-type]
        )
    )
    assert view["status"] == "pending" and not patches(google)
    ((status, origin, *_),) = rows(db)
    assert (status, origin) == ("pending", "words")


# --- at the device policy: unchanged -----


def test_at_device_the_words_still_run_it_and_record_the_policy(client, db, google, cli) -> None:  # type: ignore[no-untyped-def]
    set_policy(db, "device")
    cli_id, _ = cli
    call(google, db)
    move_call(client, cli_id)
    assert len(patches(google)) == 1
    ((status, origin, auth, _, decided_policy, _),) = rows(db)
    assert (status, origin, auth, decided_policy) == ("done", "words", "words", "device")


# --- rails unchanged -----


@pytest.mark.parametrize("policy", ["device", "presence"])
def test_outward_change_is_still_refused_by_act(client, db, google, policy) -> None:  # type: ignore[no-untyped-def]
    set_policy(db, policy)
    phone_id, _, _ = phone_at(db, policy)
    dinner(google, db, attendees=[{"email": OWNER, "self": True}, PAOLA])
    approvals = client.app.state.runtime.approvals
    with pytest.raises(PisaError) as refused:
        client.portal.call(
            lambda: approvals.act(
                "calendar_move",
                "Sposto",
                [],
                own_move_payload() | {"send_updates": "all", "notified": ["Paola"]},
                device_id=uuid.UUID(phone_id),
                lang="it-IT",
            )
        )
    assert refused.value.code == "validation_failed" and not rows(db)


def test_money_is_still_refused_by_act(client, db, google) -> None:  # type: ignore[no-untyped-def]
    set_policy(db, "presence")
    phone_id, _, _ = phone_at(db, "presence")
    approvals = client.app.state.runtime.approvals
    with pytest.raises(PisaError) as refused:
        client.portal.call(
            lambda: approvals.act(
                "calendar_move",
                "Sposto",
                [],
                own_move_payload() | {"amount": "5 EUR"},
                device_id=uuid.UUID(phone_id),
                lang="it-IT",
            )
        )
    assert refused.value.code == "biometric_required" and not rows(db)


# --- the Ghost Run's fix after their yes (move_on_yes): a card waits, said as waiting -----


def test_the_move_waits_card_words_are_the_approved_ones() -> None:
    from pisa.domain import actions as words

    assert words.word("en-US", "move_waits_card", title="Call") == (
        "The move of Call is waiting for your yes on the card on your phone."
    )
    assert words.word("it-IT", "move_waits_card", title="Call") == (
        "Lo spostamento di Call aspetta il tuo sì nella scheda sul telefono."
    )


@pytest.mark.parametrize("policy", POLICIES)
def test_above_device_move_on_yes_says_the_move_waits_for_the_card(client, db, google, policy) -> None:  # type: ignore[no-untyped-def]
    from pisa.domain import actions as words
    from tests.assistant_env import rome

    set_policy(db, policy)
    phone_id, _, _ = phone_at(db, policy)
    call(google, db)
    actions = client.app.state.runtime.actions
    moved, said = client.portal.call(
        lambda: actions.move_on_yes(
            "primary", "ev-call", rome(2026, 10, 20, 16), "voice", device=uuid.UUID(phone_id)
        )
    )
    ((status, *_),) = rows(db)
    assert status == "pending" and not patches(google) and not moved
    lang = client.portal.call(lambda: actions._owner.lang(actions._pool))
    assert said == words.word(lang, "move_waits_card", title="Call con Anna")
