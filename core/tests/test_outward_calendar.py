"""Outward calendar changes always go through a card (contract 2.8, security review SG-6, A1's ruling): a
calendar change Google tells other people about (`send_updates` other than "none": it emails the attendees)
never runs on the user's words or on a choice alone, whatever path asks for it and from whichever device. It
becomes one approval card in class `send`, under the send floor and D-166 (one yes, the latch, at most once):
a qualifying device's one tap or word yes runs it, anything else gets the signing sheet (SG-5). A quiet change
to the owner's own calendar (`send_updates` "none") runs on their words at `device` policy; above it (PK-3) it
is a card too.

The option chosen with its invited named and the direct `act()` fail on the line before it: both ran the
change, attendees emailed, with no card."""

import uuid
from typing import Any

import psycopg
import pytest

from pisa.domain.errors import PisaError
from tests.actions_fake import OWNER, ActionsGoogle, cached_event
from tests.assistant_env import rome
from tests.phone_signing import decide, resume, signed_approval
from tests.test_acting import PAOLA, act, patches, row
from tests.test_acting import google as google  # the fixture
from tests.test_acting_fixes import _option
from tests.test_approvals import dinner
from tests.test_signing_policy import set_policy
from tests.test_unsigned_approvals import PHONE_KEYS, told_states, typed
from tests.test_unsigned_approvals import cli as cli  # the fixtures
from tests.test_unsigned_approvals import phone as phone

ANNA = {"email": "anna@y.example", "displayName": "Anna"}
CALL = (rome(2026, 10, 20, 15), rome(2026, 10, 20, 15, 30))


def call(google: ActionsGoogle, db: psycopg.Connection, *attendees: dict[str, Any]) -> None:
    """«Call con Anna» today at 15:00: with Anna invited, or the owner's own (no one else)."""
    extra = {"attendees": [{"email": OWNER, "self": True}, *attendees]} if attendees else {}
    cached_event(db, google.event("ev-call", "Call con Anna", *CALL, **extra))


def move_call(client: Any, device_id: str) -> Any:
    actions = client.app.state.runtime.actions
    return act(client, actions.move_event, "la call con Anna", "oggi alle 16", None,
               said="sposta la call con Anna alle 16", device=uuid.UUID(device_id))  # fmt: skip


def choose(client: Any, db: Any, source: str, device_id: str) -> dict[str, Any]:
    """The user chooses option 2, which moves the dinner and names its one invited ("… e avviso 1
    invitato"): by voice ("la seconda"), or a tap in the app."""
    options = client.app.state.runtime.plan_options
    return act(client, options.apply, _option(client, db, 1), "o2", source, said="la seconda",
               device=uuid.UUID(device_id))  # fmt: skip


def signed_yes(client: Any, auth: Any, phone_id: str, approval_id: str) -> Any:
    """The phone's signed yes (its presence key) over the REST resume."""
    body = signed_approval(client, auth, PHONE_KEYS[phone_id], approval_id, "face")
    return resume(client, auth, approval_id, body)


def card(db: psycopg.Connection) -> str:
    (approval_id,) = [
        str(i) for (i,) in db.execute("SELECT id FROM approvals WHERE status = 'pending'").fetchall()
    ]
    return approval_id


# --- a computer at presence: a card, nothing sent ---------------------------------------------------------


def test_at_presence_a_computer_s_words_with_attendees_make_a_card_nothing_sent(  # type: ignore[no-untyped-def]
    client, db, google, phone, cli, monkeypatch
) -> None:
    """ "sposta la call con Anna alle 16" on the computer: Anna would be emailed, so a card, not a run. Its
    tap and its typed yes are below the send floor (SG-5): refused, the signing sheet; Google is never
    called."""
    set_policy(db, "presence")
    cli_id, cli_auth = cli
    call(google, db, ANNA)
    move_call(client, cli_id)
    approval_id = card(db)
    assert not patches(google) and row(db)[1:3] == ("pending", "proposal")
    refused = decide(client, cli_auth, approval_id)
    assert refused.status_code == 403, refused.text
    assert refused.json()["error"]["code"] == "signature_kind_required"
    told = told_states(client, monkeypatch)
    typed(client, cli_id, "sì", approval_id)
    assert told == [("signature_needed", {"required": "presence"})]
    assert row(db)[1] == "pending" and not patches(google)


def test_at_presence_a_computer_s_choice_naming_the_invited_makes_a_card_nothing_sent(  # type: ignore[no-untyped-def]
    client, db, google, phone, cli
) -> None:
    """An option that named its invited was its own yes, and moved the dinner with Paola emailed (red before):
    now its calendar part waits on one card, and the computer's tap cannot approve it."""
    set_policy(db, "presence")
    cli_id, cli_auth = cli
    dinner(google, db, attendees=[{"email": OWNER, "self": True}, PAOLA])
    plan = choose(client, db, "voice", cli_id)
    assert not patches(google) and row(db)[1:3] == ("pending", "proposal")
    assert "waits for one yes" in plan["calendar"][0]
    refused = decide(client, cli_auth, card(db))
    assert refused.status_code == 403 and not patches(google)


# --- the phone at presence: the card, one signed yes ----------------------------------------------------


def test_at_presence_the_phone_s_choice_naming_the_invited_is_a_card_signed_yes_runs_it(  # type: ignore[no-untyped-def]
    client, db, google, phone
) -> None:
    """From the phone too, a tap on the option that names Paola makes the card (red before: it moved at once);
    its signed yes (PK-2: a tap would not do at presence) runs it: Paola is told once."""
    set_policy(db, "presence")
    phone_id, phone_auth = phone
    dinner(google, db, attendees=[{"email": OWNER, "self": True}, PAOLA])
    choose(client, db, "app", phone_id)
    assert not patches(google)
    done = signed_yes(client, phone_auth, phone_id, card(db))
    assert done.status_code == 200, done.text
    ((_, _, params, _),) = patches(google)
    assert params["sendUpdates"] == ["all"] and done.json()["status"] == "done"


def test_at_presence_the_phone_s_words_with_attendees_are_a_card_signed_yes_runs_it(  # type: ignore[no-untyped-def]
    client, db, google, phone
) -> None:
    set_policy(db, "presence")
    phone_id, phone_auth = phone
    call(google, db, ANNA)
    move_call(client, phone_id)
    assert not patches(google)
    done = signed_yes(client, phone_auth, phone_id, card(db))
    assert done.status_code == 200, done.text
    ((_, _, params, _),) = patches(google)
    assert params["sendUpdates"] == ["all"]


# --- a quiet change: unchanged ------------------------------------------------------------------------------


def test_at_presence_a_quiet_change_on_the_computer_s_words_waits_as_a_card(  # type: ignore[no-untyped-def]
    client, db, google, phone, cli
) -> None:
    """The owner's own event, no one to tell: at `device` the words move it at once; above it (PK-3) the
    words decide nothing and it waits as a card (see test_act_above_device)."""
    set_policy(db, "presence")
    cli_id, _ = cli
    call(google, db)
    move_call(client, cli_id)
    assert not patches(google) and row(db)[1:3] == ("pending", "words")


# --- act() itself never runs an outward change -------------------------------------------------------------


def test_act_never_runs_a_change_that_notifies_people(client, db, google, phone) -> None:  # type: ignore[no-untyped-def]
    """Whatever path asks: `ApprovalsService.act` with `send_updates` "all" is refused before anything is
    stored or sent (red before: it ran)."""
    phone_id, _ = phone
    dinner(google, db, attendees=[{"email": OWNER, "self": True}, PAOLA])
    payload = {
        "calendar_id": "primary", "event_id": "ev-dinner", "title": "Cena", "lang": "it-IT",
        "start": {"dateTime": rome(2026, 10, 20, 21).isoformat(), "timeZone": "Europe/Rome"},
        "end": {"dateTime": rome(2026, 10, 20, 22, 30).isoformat(), "timeZone": "Europe/Rome"},
        "before": {}, "updated": None, "etag": None, "when": "mar 20 ott alle 21:00",
        "old_when": "mar 20 ott alle 19:30", "send_updates": "all", "notified": ["Paola"],
    }  # fmt: skip
    approvals = client.app.state.runtime.approvals
    with pytest.raises(PisaError) as refused:
        client.portal.call(
            lambda: approvals.act(
                "calendar_move", "Sposto «Cena»", [], payload, device_id=uuid.UUID(phone_id), lang="it-IT"
            )
        )
    assert refused.value.code == "validation_failed"
    assert db.execute("SELECT count(*) FROM approvals").fetchone()[0] == 0  # type: ignore[index]
    assert not patches(google)
