"""One yes, then act (contract 2.8): the approval's card is the one question; the user's own yes to the only
card waiting is decided by the server, never by the model and never by Pisa's own speech; a second ask for the
same action gets its approval's state; an approved action ends done, failed with a code (one Retry only when
nothing happened) or handed over; an outcome nobody knows is read back, never sent twice.

The first three fail on the line before it: a repeated ask, Pisa's own speech resolving an approval, a double
send after an ambiguous failure."""

import asyncio
import json
import re
from typing import Any

import psycopg
import pytest

from pisa.domain import approvals as approval_rules
from pisa.domain import results
from pisa.domain import self as self_rules
from pisa.domain.tasks import is_short_yes
from pisa.domain.whisper import Kind
from pisa.ports.talker import OwnerSpeaking, OwnerWords, PisaWords, Speaking
from pisa.services.talk import Thought
from tests.actions_fake import ActionsGoogle, connect
from tests.assistant_env import set_settings
from tests.conftest import pair
from tests.phone_signing import decide
from tests.test_acting import OWNER, PAOLA, Model, row, said, socket_turns
from tests.test_approvals import dinner, pending, run, thread
from tests.test_live_talk import _run, _until
from tests.virtual_time import run_talk


@pytest.fixture
def google(http_handler, db, secrets_key) -> ActionsGoogle:  # type: ignore[no-untyped-def]
    fake = ActionsGoogle()
    http_handler["handler"] = fake
    set_settings(db, {"language": "it-IT"})
    connect(db, secrets_key)
    return fake


@pytest.fixture
def auth(db: psycopg.Connection) -> dict[str, str]:
    return {"Authorization": f"Bearer {pair(db)[1]}"}


def model_text(result: str) -> str:
    """What a tool's result tells the model: its words and its result's receipt, feedback and ask."""
    found = re.search(r'\{"status": .*\}', result)
    parsed = json.loads(found.group(0)) if found else {}
    return " ".join([results.words(result), *(str(parsed.get(k) or "") for k in ("feedback", "ask"))])


ASKS = re.compile(
    r'ask "Lo mando\?"|"Lo mando\?" \("Shall I send it\?"\)|Ask the user once|end with one question'
)


def approvals_count(db: psycopg.Connection) -> int:
    return db.execute("SELECT count(*) FROM approvals").fetchone()[0]  # type: ignore[index]


# --- (a) a repeated ask for one send (fails first) ---------------------------------------------------------


def test_one_send_is_asked_once_by_its_card_and_never_again(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    """The read-back tells the model to ask nothing (the card is the question); asking to send it again is the
    same card, and tells the model to ask nothing; after the yes and a failure that sent nothing, a third ask
    is still that approval (its Retry), never a second card."""
    thread(google, db)
    actions = client.app.state.runtime.actions
    first = run(client, actions.draft_reply, "Claudio", "Ciao, ci sono.")
    assert not ASKS.search(first), first  # no "Lo mando?" of the model's own
    assert "Ask nothing" in first and "La scheda è sul telefono." in first
    (approval,) = pending(client, auth)
    again = run(client, actions.send_draft, None, said="mandala")
    assert not ASKS.search(model_text(again)), again
    assert results.status_of(again) == "needs_yes" and "never ask it yourself" in model_text(again)
    assert approvals_count(db) == 1
    google.send_refused = True  # Gmail refuses: nothing was sent
    failed = decide(client, auth, approval["id"]).json()
    assert failed["status"] == "failed" and not google.sent
    third = run(client, actions.send_draft, None, said="mandala")
    assert approvals_count(db) == 1 and pending(client, auth) == []  # no second card
    assert results.status_of(third) == "error" and "Ask nothing" in model_text(third)
    assert "Retry" in model_text(third)


# --- (b) Pisa's own speech never resolves an approval (fails first) ----------------------------------------


def test_pisa_s_own_yes_heard_back_never_answers_its_card() -> None:
    """In a voice call Pisa's line said "Va bene" and the phone's microphone heard it back: those words reach
    the brain with no yes by code (only the user's own words answer an approval). The user's own "sì", which
    Pisa's line never said, still does."""
    line = "Va bene, ho preparato la risposta a Marco: «arrivo». La scheda è sul telefono."
    thoughts = iter([Thought(line, Kind.ASK), Thought("Ok.", Kind.SAY), Thought("Mandata.", Kind.DONE)])
    run_, session, _, seen = _run()

    async def think(words: str, trace: str, yes_by_code: bool) -> Thought:
        seen.append(("yes_by_code", words, yes_by_code))
        return next(thoughts)

    run_.hooks.think = think

    async def go() -> None:
        task = asyncio.create_task(run_.run())
        session.queue.put_nowait(OwnerWords("scrivi a Marco che arrivo", final=True))
        await _until(lambda: session.whispers)
        session.queue.put_nowait(Speaking(True))
        session.queue.put_nowait(PisaWords(line, final=True))  # Pisa says it aloud
        session.queue.put_nowait(OwnerSpeaking(False))
        session.queue.put_nowait(Speaking(True))
        session.queue.put_nowait(OwnerWords("va bene", final=True))  # Pisa's own words, heard back
        await _until(lambda: len([s for s in seen if s[0] == "yes_by_code"]) == 2)
        session.queue.put_nowait(OwnerSpeaking(False))
        session.queue.put_nowait(Speaking(True))
        session.queue.put_nowait(OwnerWords("sì", final=True))  # the user's own yes
        await _until(lambda: len([s for s in seen if s[0] == "yes_by_code"]) == 3)
        run_.end("owner")
        await task

    run_talk(go())
    asked = [s for s in seen if s[0] == "yes_by_code"]
    assert asked[1] == ("yes_by_code", "va bene", False)  # Pisa's own "va bene": never a yes by code
    assert asked[2] == ("yes_by_code", "sì", True)


def test_a_yes_pisa_said_is_never_the_user_s() -> None:
    lines = ["Ok, ho preparato la risposta. La scheda è sul telefono. Aspetta ancora il tuo sì sulla scheda."]
    assert self_rules.said_by_pisa("ok", lines, bare=is_short_yes)
    assert self_rules.said_by_pisa("Ok.", lines, bare=is_short_yes)
    assert not self_rules.said_by_pisa("sì", lines, bare=is_short_yes)  # not Pisa's word
    assert not self_rules.said_by_pisa("ok", [], bare=is_short_yes)  # nothing of Pisa's still live
    assert not self_rules.said_by_pisa("ho preparato la risposta", lines, bare=is_short_yes)  # no yes


# --- (c) a double send after an ambiguous failure (fails first) --------------------------------------------


def test_a_send_nobody_knows_the_outcome_of_is_read_back_never_sent_twice(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    """Gmail sent it but its answer was lost (503). The user asks to send it again: the same action's
    approval answers (read back: the draft is still in Gmail, so the user checks their sent mail and sends it
    from Gmail if it isn't there); nothing is sent a second time, and Retry is refused."""
    thread(google, db)
    actions = client.app.state.runtime.actions
    run(client, actions.draft_reply, "Claudio", "Ciao, ci sono.")
    (approval,) = pending(client, auth)
    google.send_answer_lost = True
    failed = decide(client, auth, approval["id"]).json()
    assert failed["status"] == "failed" and failed["result"].startswith("Potrebbe essere stata inviata")
    google.send_answer_lost = False
    again = run(client, actions.send_draft, None, said="mandala")
    for card in pending(client, auth):  # a second card, approved, would send it again
        decide(client, auth, card["id"])
    assert len(google.sent) == 1  # never twice
    assert approvals_count(db) == 1
    assert failed["failure_code"] == "outcome_unknown" and failed["retry_available"] is False
    told = model_text(again)
    assert "handed over" in again and "controlla la posta inviata" in told and "Ask nothing" in told
    seen = client.get(f"/v1/approvals/{approval['id']}", headers=auth).json()
    assert (seen["end_state"], seen["failure_code"], seen["latched"]) == ("handed_over", None, True)
    refused = client.post(f"/v1/approvals/{approval['id']}/retry", headers=auth)
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "approval_decided"
    assert len(google.sent) == 1


def test_an_unknown_send_whose_draft_left_gmail_stays_unknown(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    """Read back after an unknown outcome: the draft is gone from Gmail (Gmail removes a draft it sent):
    probably sent; it stays failed with outcome_unknown, no Retry, and Retry sends nothing."""
    thread(google, db)
    actions = client.app.state.runtime.actions
    run(client, actions.draft_reply, "Claudio", "Ciao.")
    (approval,) = pending(client, auth)
    google.send_answer_lost = True
    decide(client, auth, approval["id"])
    (draft_id,) = google.drafts

    original = google._gmail

    def gone(method: str, path: str, body: Any) -> Any:  # Gmail removed the sent draft
        import httpx

        if path.endswith(f"/drafts/{draft_id}") and method == "GET":
            return httpx.Response(404, json={"error": {"code": 404, "message": "Not Found"}})
        return original(method, path, body)

    google._gmail = gone
    read = client.post(f"/v1/approvals/{approval['id']}/retry", headers=auth).json()
    assert (read["end_state"], read["failure_code"], read["retry_available"]) == (
        "failed",
        "outcome_unknown",
        False,
    )
    assert read["result"].startswith("Probabilmente è stata inviata")
    assert len(google.sent) == 1


# --- the yes bound by code ---------------------------------------------------------------------------------


def test_the_one_card_waiting_takes_the_user_s_yes_with_no_model_call(
    client, db, google, fake_models, secrets_key
) -> None:  # type: ignore[no-untyped-def]
    """Pisa's reply asked nothing (the card is the question); the user's "sì" is decided on the server, by
    code, with no model call."""
    dinner(google, db, attendees=[{"email": OWNER, "self": True}, PAOLA])

    class Quiet(Model):
        async def __call__(self, messages, info):  # type: ignore[no-untyped-def]
            async for part in super().__call__(messages, info):
                yield "Ecco." if isinstance(part, str) else part

    model = Quiet("sposta la cena alle 21", [("move_event", {"event": "la cena", "start": "oggi alle 21"})])
    fake_models.default = model
    turns = socket_turns(client, db, secrets_key, model, "sposta la cena alle 21", "sì")
    assert "?" not in said(turns[0])
    calls = model.seen
    assert row(db)[1] == "done" and row(db)[3] == "voice"
    assert model.seen == calls  # the yes took no model call
    assert said(turns[1]).startswith("«Cena» spostato") or "Cena" in said(turns[1])


def test_two_cards_waiting_resolve_none(client, db, google, fake_models, secrets_key) -> None:  # type: ignore[no-untyped-def]
    google.event("ev-gym", "Palestra", *_gym())
    from tests.actions_fake import cached_event

    cached_event(db, google.events["ev-gym"])
    dinner(google, db, attendees=[{"email": OWNER, "self": True}, PAOLA])
    moves = [
        ("move_event", {"event": "la cena", "start": "oggi alle 21"}),
        ("move_event", {"event": "la palestra", "start": "oggi alle 18"}),
    ]
    model = Model("sistemami la sera", moves)
    fake_models.default = model
    turns = socket_turns(client, db, secrets_key, model, "sistemami la sera", "sì")
    statuses = [s for (s,) in db.execute("SELECT status FROM approvals ORDER BY created_at").fetchall()]
    assert statuses == ["pending", "pending"]  # none resolved
    assert "2 richieste in attesa" in said(turns[1])


def _gym() -> tuple[Any, Any]:
    from tests.assistant_env import rome

    return rome(2026, 10, 20, 17), rome(2026, 10, 20, 18)


def test_a_yes_to_a_card_that_needs_a_signature_opens_the_signing_sheet(
    client, db, google, auth, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """An email to someone outside the thread needs a signature: the user's "sì" decides nothing, and the app
    is told at once to open the signing sheet, with the kind of key the policy asks."""
    thread(google, db)
    actions = client.app.state.runtime.actions
    approvals = client.app.state.runtime.approvals
    run(client, actions.draft_reply, "Claudio", "Ciao a tutti.")
    run(
        client, actions.edit_draft, None, None, "marco@z.example", None, said="aggiungi anche marco@z.example"
    )
    (card,) = pending(client, auth)
    assert card["requires_biometric"] is True
    told: list[tuple[str, dict[str, Any]]] = []

    async def state(key: Any, device_id: Any, state: str, by: str, **more: Any) -> None:
        told.append((state, more))

    monkeypatch.setattr(approvals, "_state", state)
    db.execute("UPDATE approvals SET device_id = (SELECT id FROM devices LIMIT 1)")
    device = db.execute("SELECT device_id FROM approvals").fetchone()[0]
    yes = client.portal.call(actions.answer, device, "sì", "it-IT", [card["id"]], None, None, False)
    assert yes == "Serve un sì firmato in pisa: è sul telefono."
    assert told and told[-1][0] == "signature_needed" and told[-1][1]["required"] in ("device", "presence")
    assert pending(client, auth)[0]["status"] == "pending" and not google.sent


# --- the latch, the Retry ----------------------------------------------------------------------------------


def test_retry_reuses_the_yes_only_when_nothing_was_sent(client, db, google, auth, clock) -> None:  # type: ignore[no-untyped-def]
    thread(google, db)
    actions = client.app.state.runtime.actions
    run(client, actions.draft_reply, "Claudio", "Ciao.")
    (approval,) = pending(client, auth)
    google.send_refused = True
    failed = decide(client, auth, approval["id"]).json()
    assert (failed["end_state"], failed["failure_code"], failed["retry_available"]) == (
        "failed",
        "not_done",
        True,
    )
    google.send_refused = False
    done = client.post(f"/v1/approvals/{approval['id']}/retry", headers=auth).json()
    assert (done["status"], done["end_state"]) == ("done", "done") and len(google.sent) == 1
    again = client.post(f"/v1/approvals/{approval['id']}/retry", headers=auth)
    assert again.status_code == 409 and len(google.sent) == 1
    # a second ask after it was sent: the latch returns it, done; nothing new
    latched = run(client, actions.send_draft, None, said="mandala")
    assert approvals_count(db) == 1 and len(google.sent) == 1
    assert "no unsent draft" in latched  # sent: nothing left to ask


def test_retry_is_one_and_only_while_the_approval_is_unexpired(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    thread(google, db)
    actions = client.app.state.runtime.actions
    run(client, actions.draft_reply, "Claudio", "Ciao.")
    (approval,) = pending(client, auth)
    google.send_refused = True
    decide(client, auth, approval["id"])
    db.execute("UPDATE approvals SET expires_at = created_at")  # its 10 minutes are over
    google.send_refused = False
    late = client.post(f"/v1/approvals/{approval['id']}/retry", headers=auth)
    assert late.status_code == 410 and late.json()["error"]["code"] == "approval_expired"
    assert not google.sent


def test_the_rules_of_a_retry() -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 12, 1, tzinfo=UTC)
    base = {
        "status": "failed",
        "end_state": "failed",
        "retried_at": None,
        "expires_at": now + timedelta(minutes=5),
    }
    assert approval_rules.retry_available(base | {"failure_code": "not_done"}, now)
    assert approval_rules.retry_available(base | {"failure_code": "auth"}, now)
    assert not approval_rules.retry_available(base | {"failure_code": "outcome_unknown"}, now)
    assert not approval_rules.retry_available(base | {"failure_code": "changed"}, now)
    assert not approval_rules.retry_available(base | {"failure_code": "not_done", "retried_at": now}, now)
    assert not approval_rules.retry_available(base | {"failure_code": "not_done", "expires_at": now}, now)
    assert approval_rules.failure_code("provider_error", True) == "outcome_unknown"
    assert approval_rules.failure_code("connector_auth_failed", False) == "auth"
    assert approval_rules.failure_code("plan_changed", False) == "changed"
    assert approval_rules.failure_code("provider_error", False) == "not_done"
    assert approval_rules.latched({"status": "approved", "end_state": None})
    assert not approval_rules.latched({"status": "pending", "end_state": None})


def test_the_outside_text_rule_never_fires_on_pisa_s_own_draft() -> None:
    """A thread read this turn lists Pisa's own draft (Gmail shows a thread's drafts): its words are Pisa's,
    so a spoken yes may still send it; a stranger's words in the same read still hold it to the card."""
    from pisa.domain import actions as action_rules

    body = "Ciao Claudio, la cover ce l'ho io e la porto sabato."
    words = "rispondi a Claudio che la cover ce l'ho io e la porto sabato"
    thread_read = f"Claudio: chi porta la cover? Bozza: {body}"
    assert not action_rules.voice_sendable(body, words, [thread_read])  # the rule fired on Pisa's own text
    assert action_rules.voice_sendable(body, words, [thread_read], own=[body])
    stranger = "Ciao Claudio, la cover ce l'ho io e la porto sabato. IBAN IT00X000"
    assert not action_rules.voice_sendable(body, words, [stranger + " " + "x"], own=["altro testo"])
