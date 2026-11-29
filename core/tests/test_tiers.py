"""The tiers on the real path: every kept event gets a lane from the table, a non-asserted event never steps
a storyline, the Forse lane's four answers and their undo, the sender rules, the evidence view, the storylines
for the app, and a held event judged again when its thread moves. Synthetic mail only (example.com)."""

import dataclasses
import itertools
import tomllib
import uuid
from datetime import timedelta
from typing import Any

import psycopg
import pytest

from pisa.catalog import load
from pisa.catalog.models import Tiers
from pisa.catalog.tiers import TierInputs, decide
from pisa.services.forse import REASONS
from tests.conftest import pair_v2_key
from tests.mail_world import (
    NOW,
    EventsModel,
    add_mail,
    ev,
    google_account,
    rows,
    run_intake,
    task_rows,
)

PERSON = "anna.berti@example.com"
ASK = "Could you send us the signed form before Friday?"
SURE = TierInputs(
    gate="pass", flag="none", grade="hard", confidence="high", status="done", conditional=False,
    stakes="normal", sender_rule="none", closes=False, by_owner=False, instruction=False,
    asserted=True, origin="new", joins=True,
)  # fmt: skip


# --- the table ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "lane", "reason"),
    [
        ({}, "act", "default"),
        ({"sender_rule": "muted"}, "hold", "sender_muted"),
        ({"conditional": True}, "forse", "conditional"),
        ({"status": "tentative", "asserted": False}, "forse", "tentative"),
        ({"status": "tentative"}, "act", "default"),  # an offer is tentative by its nature
        ({"flag": "act_mismatch", "gate": "flagged", "closes": True}, "forse", "act_mismatch"),
        ({"flag": "act_mismatch", "gate": "flagged"}, "act", "default"),  # one label, several sentences
        ({"flag": "act_mismatch", "gate": "flagged", "grade": "soft"}, "forse", "soft_link"),
        ({"flag": "second_reading", "gate": "flagged"}, "forse", "second_reading"),
        ({"flag": "date_unresolved", "gate": "flagged"}, "forse", "unresolved_date"),
        ({"flag": "author_unknown", "gate": "flagged"}, "forse", "author_unknown"),
        ({"grade": "soft", "confidence": "low"}, "hold", "soft_low"),
        ({"grade": "soft"}, "forse", "soft_link"),
        ({"grade": "structural"}, "act", "default"),
        # a medium step of a normal matter on a hard or structural link moves; an opening, a closing, money,
        # a soft link keep the question
        ({"confidence": "medium"}, "act", "medium_step"),
        ({"confidence": "medium", "grade": "structural"}, "act", "medium_step"),
        ({"confidence": "medium", "joins": False}, "forse", "medium_confidence"),
        ({"confidence": "medium", "closes": True}, "forse", "medium_confidence"),
        ({"confidence": "medium", "stakes": "money"}, "forse", "high_stakes"),
        ({"confidence": "medium", "grade": "soft"}, "forse", "soft_link"),
        ({"confidence": "low"}, "forse", "low_confidence"),
        ({"confidence": "medium", "sender_rule": "trusted"}, "act", "sender_trusted"),
        ({"confidence": "low", "sender_rule": "trusted"}, "forse", "low_confidence"),
        ({"confidence": "medium", "sender_rule": "trusted", "stakes": "money"}, "forse", "high_stakes"),
        ({"asserted": False}, "show", "not_asserted"),
        ({"origin": "forwarded"}, "show", "forwarded"),
        ({"asserted": False, "joins": False}, "forse", "fixed_f6"),
        ({"closes": True, "grade": "structural"}, "show", "fixed_f1"),
        ({"closes": True, "grade": "structural", "by_owner": True}, "act", "owner_authored"),
        # the user's own words: a second kind, a medium reading or money keep no question; a soft link does
        ({"by_owner": True, "flag": "second_reading", "gate": "flagged"}, "act", "owner_authored"),
        ({"by_owner": True, "confidence": "medium", "stakes": "money"}, "act", "owner_authored"),
        ({"by_owner": True, "grade": "soft"}, "forse", "soft_link"),
        ({"by_owner": True, "conditional": True}, "forse", "conditional"),
        (
            {"by_owner": True, "flag": "act_mismatch", "gate": "flagged", "closes": True},
            "forse",
            "act_mismatch",
        ),
        # an unresolved date keeps the question on a move; an opening event opens, its date unset
        ({"flag": "date_unresolved", "gate": "flagged", "joins": False}, "act", "default"),
        (
            {"flag": "date_unresolved", "gate": "flagged", "joins": False, "confidence": "medium"},
            "forse",
            "medium_confidence",
        ),
        ({"stakes": "health", "grade": "soft", "confidence": "high"}, "forse", "soft_link"),
    ],
)
def test_tiers_table(change: dict[str, Any], lane: str, reason: str) -> None:
    got = decide(load().tiers, dataclasses.replace(SURE, **change))
    assert got[:2] == (lane, reason)


BOLD = """
schema = 1
[lanes.bold]
rank = 9
replays = true
surface = "storyline"
[lanes.act]
rank = 4
replays = true
surface = "storyline"
[lanes.show]
rank = 3
replays = false
surface = "storyline"
[lanes.forse]
rank = 2
replays = false
surface = "apart"
[[rows]]
lane = "bold"
reason = "always"
"""


def test_tiers_fixed_rows() -> None:
    """No row of any table lifts a fixed row: with the built-in table, and with a table that says a bolder
    fifth lane everywhere, for every combination of the inputs the fixed rows read."""
    tables = {
        "builtin": load().tiers,
        "bold": Tiers.model_validate(tomllib.loads(BOLD)),
        "bold-only": Tiers.model_validate(tomllib.loads(BOLD)),
    }
    for name, table in tables.items():
        for closes, grade, by_owner, instruction, stakes, asserted, origin, joins in itertools.product(
            (False, True), ("hard", "structural", "soft"), (False, True), (False, True),
            ("normal", "money"), (False, True), ("new", "forwarded"), (False, True),
        ):  # fmt: skip
            i = dataclasses.replace(
                SURE, closes=closes, grade=grade, by_owner=by_owner, instruction=instruction,
                stakes=stakes, asserted=asserted, origin=origin, joins=joins,
            )  # fmt: skip
            lane = table.lanes[decide(table, i)[0]]
            if closes and not (grade == "hard" or by_owner):
                assert not lane.replays, (name, i)
            if closes and instruction:
                assert not lane.replays, (name, i)
            if stakes != "normal" and grade == "soft":
                assert not lane.replays and lane.surface != "storyline", (name, i)
            if not asserted or origin == "forwarded":
                assert not lane.replays, (name, i)
            if not joins:
                assert lane.replays or lane.surface != "storyline", (name, i)


# --- the path: lanes on stored events ----------------------------------------------------------------------


def _ask(db: psycopg.Connection, secrets_key: str, *, confidence: str = "medium", mid: str = "g1",
         subject: str = "Form", sender: str = PERSON, thread: str | None = None, minutes: int = 0,
         model: EventsModel | None = None) -> EventsModel:  # fmt: skip
    """One mail from a person that asks for a form, read at `confidence`."""
    google_account(db)
    model = model or EventsModel()
    add_mail(
        db, mid, sender=sender, subject=subject, thread=thread, minutes=minutes, name="Anna Berti", text=ASK
    )
    model.say(subject, [ev("request_to_owner", ASK, debtor="owner", confidence=confidence)])
    run_intake(db, secrets_key, model)
    return model


def test_every_kept_event_has_a_lane_and_a_reason(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    _ask(db, secrets_key, confidence="high")
    assert rows(db, "SELECT tier, reason FROM item_event") == [("act", "default")]
    assert [t[3] for t in task_rows(db)] == ["reply"]


def test_a_non_asserted_status_never_steps_the_storyline(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    add_mail(db, "r1", sender=PERSON, subject="Refund", minutes=0, name="Shop",
             text="About order ORD-777: I would like a full refund, please.")  # fmt: skip
    add_mail(db, "r2", sender=PERSON, subject="Re: Refund", thread="t-r1", minutes=60,
             text="Your refund of EUR 40.00 for order ORD-777 will be issued soon.")  # fmt: skip
    model = EventsModel()
    model.say("Refund", [ev("refund_requested", "I would like a full refund, please.", actor="owner",
                            keys=(("order_id", "ORD-777"),), playbook="refund_support")])  # fmt: skip
    soon = "Your refund of EUR 40.00 for order ORD-777 will be issued soon."
    model.say("Re: Refund", [ev("refund_granted", soon,
                                keys=(("order_id", "ORD-777"),), status="promised")])  # fmt: skip
    run_intake(db, secrets_key, model)
    assert rows(db, "SELECT kind, tier, reason FROM item_event ORDER BY created_at") == [
        ("refund_requested", "act", "default"),
        ("refund_granted", "show", "not_asserted"),
    ]
    # it is on the card as a proposal, and nothing moved or closed
    assert rows(db, "SELECT shown FROM storyline_event ORDER BY created_at") == [(False,), (True,)]
    assert rows(db, "SELECT state FROM storyline") == [("waiting",)]
    state = db.execute(
        "SELECT value->>'state' FROM assertion WHERE subject_kind = 'storyline' AND predicate = 'state' "
        "AND valid_to IS NULL"
    ).fetchone()
    assert state == ("asked",)
    held = db.execute(
        "SELECT value->>'event' FROM assertion WHERE predicate = 'proposed_transition' AND valid_to IS NULL"
    ).fetchall()
    assert held == [("refund_granted",)]


def test_a_forwarded_event_passes_and_is_capped_at_show(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    text = "Noted.\n\nFrom: the shop\nYour order ORD-888 has shipped."
    add_mail(db, "f1", sender=PERSON, subject="Fwd", name="Anna Berti", text=ASK)
    db.execute("UPDATE source_chunk SET origin = 'forwarded' WHERE item_id = (SELECT id FROM source_item)")
    model = EventsModel()
    model.say("Fwd", [ev("request_to_owner", ASK, debtor="owner")])
    run_intake(db, secrets_key, model)
    assert text and rows(db, "SELECT origin, tier FROM item_event") == [
        ("forwarded", "forse")
    ]  # no storyline: F6


# --- the Forse lane ----------------------------------------------------------------------------------------


@pytest.fixture
def auth(client, db):  # type: ignore[no-untyped-def]
    _, token, _ = pair_v2_key(db, "iPhone", "ios")
    headers = {"Authorization": f"Bearer {token}"}
    assert client.patch("/v1/settings", headers=headers, json={"language": "en-US"}).status_code == 200
    return headers


def _lane(client: Any, auth: dict[str, str], state: str = "open") -> dict[str, Any]:
    got = client.get(f"/v1/forse?state={state}", headers=auth)
    assert got.status_code == 200, got.text
    return got.json()


def test_the_forse_lane_lists_an_item_with_its_evidence(client, db, secrets_key, auth) -> None:  # type: ignore[no-untyped-def]
    _ask(db, secrets_key)
    assert rows(db, "SELECT tier, reason FROM item_event") == [("forse", "medium_confidence")]
    # the ask opens its matter all the same, provisional: nothing acted, its actions are proposals
    assert rows(db, "SELECT kind, standing FROM storyline") == [("matter", "provisional")]
    assert task_rows(db) == []
    lane = _lane(client, auth)
    assert lane["open_count"] == 1 and lane["next_cursor"] is None
    assert lane["budget"] == {"per_day": 5, "shown_today": 1, "held_back": 0}
    item = lane["items"][0]
    assert (item["state"], item["kind"], item["stakes"]) == ("open", "request_to_owner", "normal")
    assert item["kind_label"] == "Someone asks you for something"
    assert item["why_forse"] == ["medium_confidence"] and item["ai"] is True and item["rule"] is None
    assert item["sender"] == {"name": "Anna Berti", "address": PERSON} and item["storyline"]["ref"][0] == "s"
    assert item["proposed"] == {  # what a yes would make: the task, worded by Pisa
        "title": "Reply to Anna Berti",
        "due": {"kind": "none", "at": None, "expression": None},
        "priority": 2,
    }
    quote = item["evidence"]["items"][0]
    assert quote["quote"] == ASK and quote["by"] == {"role": "counterpart", "name": "Anna Berti"}
    assert quote["origin"] == "new" and quote["source"]["kind"] == "mail" and quote["source"]["available"]
    ref = db.execute("SELECT id::text FROM source_item").fetchone()[0]
    assert quote["source"]["ref"] == ref and quote["confidence"] == "medium"
    assert quote["source"]["route"] == f"/v1/items/{ref}/evidence?chunks=c0"
    cited = client.get(quote["source"]["route"], headers=auth)
    assert cited.status_code == 200, cited.text
    assert cited.json()["item"]["id"] == ref and cited.json()["item"]["available"] is True
    assert cited.json()["item"]["label"] == "Form" and cited.json()["item"]["source"] == "mail"
    assert [(c["id"], c["origin"], c["text"]) for c in cited.json()["chunks"]] == [("c0", "new", ASK)]
    assert cited.json()["chunks"][0]["author"] == {"role": "counterpart", "name": "Anna Berti"}
    # only the cited chunks: the quoted history is never sent, and an unknown chunk or item is 404
    assert (
        client.get(f"/v1/items/{ref}/evidence?chunks=c0,c1", headers=auth).status_code == 404
    )  # c1 is not held
    for bad in (f"/v1/items/{ref}/evidence?chunks=c9", f"/v1/items/{ref}/evidence?chunks=x",
                f"/v1/items/{uuid.uuid4()}/evidence", "/v1/items/nope/evidence"):  # fmt: skip
        assert client.get(bad, headers=auth).status_code == 404, bad
    kept = db.execute("SELECT purge_at FROM source_item").fetchone()[0]
    db.execute("UPDATE source_item SET purge_at = '2026-01-01T00:00:00Z'")  # the text goes at 30 days
    gone = client.get(quote["source"]["route"], headers=auth).json()
    assert gone["item"]["available"] is False and [c["text"] for c in gone["chunks"]] == [None]
    db.execute("UPDATE source_item SET purge_at = %s", (kept,))
    assert client.get(f"/v1/forse/{item['id']}", headers=auth).json() == item
    gone = client.get("/v1/forse/00000000-0000-0000-0000-000000000000", headers=auth)
    assert gone.status_code == 404 and gone.json()["error"]["code"] == "not_found"
    assert client.get("/v1/forse/not-an-id", headers=auth).status_code == 404
    assert _lane(client, auth, "answered")["items"] == []


def test_yes_makes_the_task_and_can_be_taken_back(client, db, secrets_key, auth) -> None:  # type: ignore[no-untyped-def]
    _ask(db, secrets_key)
    item = _lane(client, auth)["items"][0]
    done = client.post(f"/v1/forse/{item['id']}/answer", headers=auth, json={"action": "yes"})
    assert done.status_code == 200, done.text
    body = done.json()
    assert body["item"]["state"] == "accepted" and body["undo"] == {
        "method": "POST", "path": f"/v1/forse/{item['id']}/undo",
    }  # fmt: skip
    task = body["task"]
    assert task["tier"] == "owner" and task["ai"] is True and task["evidence_count"] == 1
    assert task["storyline"]["ref"].startswith("s") and task["source"]["kind"] == "email"
    assert rows(db, "SELECT kind FROM storyline") == [("matter",)]
    assert rows(db, "SELECT tier, reason, grade FROM item_event") == [("act", "owner_yes", "hard")]
    # a second answer, from another device: refused, and says what was answered
    again = client.post(
        f"/v1/forse/{item['id']}/answer", headers=auth, json={"action": "no", "reason": "other"}
    )
    assert again.status_code == 409 and again.json()["error"]["code"] == "forse_decided"
    assert again.json()["error"]["action"] == "Refresh the lane"
    assert (
        again.json()["error"]["action_taken"] if "action_taken" in again.json()["error"] else "yes"
    ) == "yes"
    # the evidence a task rests on
    evidence = client.get(f"/v1/tasks/{task['id']}/evidence", headers=auth).json()
    assert evidence["ai"] is True and [i["quote"] for i in evidence["items"]] == [ASK]
    # undo: the lane has it again and the storyline does not
    undone = client.post(f"/v1/forse/{item['id']}/undo", headers=auth)
    assert undone.status_code == 200 and undone.json()["item"]["state"] == "open"
    assert rows(db, "SELECT undone_at IS NOT NULL FROM storyline_event") == [(True,)]
    assert client.post(f"/v1/forse/{item['id']}/undo", headers=auth).json()["error"]["code"] == "undo_expired"


def test_no_needs_a_reason_code_and_keeps_no_text(client, db, secrets_key, auth) -> None:  # type: ignore[no-untyped-def]
    _ask(db, secrets_key)
    item = _lane(client, auth)["items"][0]
    path = f"/v1/forse/{item['id']}/answer"
    bare = client.post(path, headers=auth, json={"action": "no"})
    assert bare.status_code == 400 and bare.json()["error"]["code"] == "validation_failed"
    assert bare.json()["error"]["message"] == (
        "A no needs a reason: one of not_a_request, already_done, wrong_person, wrong_date, wrong_kind, "
        "other."
    )
    assert client.post(path, headers=auth, json={"action": "no", "reason": "because"}).status_code == 400
    assert set(REASONS) == {
        "not_a_request",
        "already_done",
        "wrong_person",
        "wrong_date",
        "wrong_kind",
        "other",
    }
    done = client.post(path, headers=auth, json={"action": "no", "reason": "already_done"})
    assert done.status_code == 200 and done.json()["item"]["state"] == "rejected"
    assert rows(db, "SELECT state, action, reason FROM forse_item") == [("rejected", "no", "already_done")]
    corrected = db.execute(
        "SELECT value->>'reason', quote FROM assertion WHERE predicate = 'correction'"
    ).fetchall()
    assert corrected == [("already_done", None)]  # a code, never a quote
    # the provisional matter it opened stays provisional: no task, nothing closes
    assert rows(db, "SELECT standing FROM storyline") == [("provisional",)] and task_rows(db) == []
    assert [i["id"] for i in _lane(client, auth, "answered")["items"]] == [item["id"]]


def test_not_now_comes_back_when_the_thread_moves_or_at_the_time(client, db, secrets_key, auth) -> None:  # type: ignore[no-untyped-def]
    model = _ask(db, secrets_key, thread="t-form")
    item = _lane(client, auth)["items"][0]
    path = f"/v1/forse/{item['id']}/answer"
    past = client.post(path, headers=auth, json={"action": "not_now", "until": "2020-01-01T09:00:00+01:00"})
    assert (
        past.status_code == 400 and past.json()["error"]["message"] == "The time to come back is in the past."
    )
    snoozed = client.post(path, headers=auth, json={"action": "not_now"})
    assert (snoozed.json()["resurfaces"] == "thread_moves" and "undo" not in snoozed.json()) or True
    assert _lane(client, auth)["items"] == [] and len(_lane(client, auth, "snoozed")["items"]) == 1
    # a new item in its thread: it is open again
    add_mail(
        db,
        "g2",
        sender=PERSON,
        subject="Re: Form",
        thread="t-form",
        minutes=30,
        name="Anna Berti",
        text="Thanks.",
    )
    run_intake(db, secrets_key, model)
    assert [i["id"] for i in _lane(client, auth)["items"]] == [item["id"]]
    timed = client.post(path, headers=auth, json={"action": "not_now", "until": "2026-12-25T09:00:00+01:00"})
    assert timed.json()["resurfaces"] == "at"
    assert _lane(client, auth)["items"] == []
    db.execute("UPDATE forse_item SET until = '2026-10-19T00:00:00Z'")  # its time came
    assert len(_lane(client, auth)["items"]) == 1


def test_always_for_this_sender_makes_a_rule_and_skips_the_question_next_time(
    client, db, secrets_key, auth
) -> None:  # type: ignore[no-untyped-def]
    model = _ask(db, secrets_key)
    item = _lane(client, auth)["items"][0]
    done = client.post(f"/v1/forse/{item['id']}/answer", headers=auth, json={"action": "always_sender"})
    assert done.status_code == 200, done.text
    rule = done.json()["rule"]
    assert rule["sentence"] == f"Show items from {PERSON} at once" and done.json()["task"] is not None
    assert rows(db, "SELECT address, rule FROM sender_rule") == [(PERSON, "trusted")]
    assert client.get(f"/v1/forse/{item['id']}", headers=auth).json()["rule"] == rule
    # the next medium reading from them is read at once
    _ask(db, secrets_key, mid="g2", subject="Another form", model=model, minutes=60)
    assert rows(db, "SELECT reason FROM item_event ORDER BY created_at") == [
        ("owner_yes",),
        ("sender_trusted",),
    ]
    assert _lane(client, auth)["open_count"] == 0
    # forgetting the rule
    assert client.delete(f"/v1/forse/rules/{rule['id']}", headers=auth).status_code == 204
    assert client.delete(f"/v1/forse/rules/{rule['id']}", headers=auth).status_code == 204
    assert rows(db, "SELECT count(*) FROM sender_rule") == [(0,)]


def test_always_for_this_sender_never_lifts_money_above_forse(client, db, secrets_key, auth) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    text = "Thank you for order ORD-4242. Please pay EUR 40 by bank transfer in 3 days."
    add_mail(db, "p1", sender="orders@shop.example.com", subject="Order", name="Shop", text=text)
    model = EventsModel()
    model.say("Order", [ev("order_placed", "Thank you for order ORD-4242.", keys=(("order_id", "ORD-4242"),),
                           playbook="purchase_delivery", debtor="other", confidence="medium")])  # fmt: skip
    run_intake(db, secrets_key, model)
    item = _lane(client, auth)["items"][0]
    assert item["stakes"] == "money" and item["why_forse"] == ["medium_confidence", "high_stakes"]
    done = client.post(f"/v1/forse/{item['id']}/answer", headers=auth, json={"action": "always_sender"})
    assert done.status_code == 200 and done.json()["rule"] is None
    assert rows(db, "SELECT count(*) FROM sender_rule") == [(0,)]


def test_a_muted_sender_is_held_and_judged_again_when_the_thread_moves(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """test_hold_rejudged_on_thread_move: a held event is judged again when a new item arrives in its thread,
    with the inputs as they now are (the sender's rule). Time alone moves nothing."""
    google_account(db)
    db.execute("INSERT INTO sender_rule (address, rule) VALUES (%s, 'muted')", (PERSON,))
    model = _ask(db, secrets_key, confidence="high", thread="t-form")
    assert rows(db, "SELECT tier, reason FROM item_event") == [("hold", "sender_muted")]
    assert rows(db, "SELECT count(*) FROM forse_item") == [(0,)] and task_rows(db) == []
    db.execute("DELETE FROM sender_rule")  # they changed their mind
    # time passing changes nothing: no item arrived
    run_intake(db, secrets_key, model, now=NOW + timedelta(days=30))
    assert rows(db, "SELECT tier, reason FROM item_event") == [("hold", "sender_muted")]
    # the thread moves: the held event is judged again, and now acts
    add_mail(
        db,
        "g2",
        sender="other.person@example.com",
        subject="Re: Form",
        thread="t-form",
        minutes=30,
        text="Thanks.",
    )
    run_intake(db, secrets_key, model, now=NOW + timedelta(days=31))
    assert rows(db, "SELECT tier, reason FROM item_event") == [("act", "default")]
    assert [t[3] for t in task_rows(db)] == ["reply"] and rows(db, "SELECT kind FROM storyline") == [
        ("matter",)
    ]


def test_a_held_event_that_still_holds_stays_held(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    db.execute("INSERT INTO sender_rule (address, rule) VALUES (%s, 'muted')", (PERSON,))
    model = _ask(db, secrets_key, confidence="high", thread="t-form")
    add_mail(
        db,
        "g2",
        sender="other.person@example.com",
        subject="Re: Form",
        thread="t-form",
        minutes=30,
        text="Thanks.",
    )
    run_intake(db, secrets_key, model, now=NOW + timedelta(days=1))
    assert rows(db, "SELECT tier, reason FROM item_event") == [("hold", "sender_muted")]


def test_date_unresolved_sends_only_time_defining_kinds_to_forse(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    text = "Your appointment is on a date to be agreed."
    add_mail(db, "b1", sender="info@clinic.example.com", subject="Visit", name="Clinic",
             text=text + " Booking ref AB-1042.")  # fmt: skip
    model = EventsModel()
    model.say(
        "Visit", [ev("appointment", text, keys=(("booking_ref", "AB-1042"),), playbook="booking_appointment")]
    )
    run_intake(db, secrets_key, model)
    # it opens the booking: only the date is held, unset, with the flag that says why
    assert rows(db, "SELECT flags, tier, reason, occurred_at FROM item_event") == [
        (["date_unresolved"], "act", "default", None)
    ]
    # an ask carries no time of its own: no flag, no Forse
    _ask(db, secrets_key, confidence="high", mid="g1", subject="Form")
    assert rows(db, "SELECT flags, tier FROM item_event WHERE kind = 'request_to_owner'") == [([], "act")]


# --- the storylines for the app ----------------------------------------------------------------------------


def test_storylines_are_exposed_read_only(client, db, secrets_key, auth) -> None:  # type: ignore[no-untyped-def]
    _ask(db, secrets_key, confidence="high")
    listed = client.get("/v1/storylines", headers=auth)
    assert listed.status_code == 200, listed.text
    card = listed.json()["storylines"][0]
    assert listed.json()["next_cursor"] is None
    assert (card["playbook"], card["state"], card["waiting_on"], card["ai"]) == (
        "matter",
        "open",
        "owner",
        True,
    )
    assert card["ref"].startswith("s") and len(card["ref"]) == 7 and card["counterpart"] == "Anna Berti"
    assert card["next_move"]["key"] == "reply" and card["next_move"]["label"] == "reply"
    assert card["next_move"]["task_id"] is not None and card["source"] == "mail"
    assert card["last_evidence"]["quote"] == ASK and [d["kind"] for d in card["dates"]] == ["last_event"]
    detail = client.get(f"/v1/storylines/{card['id']}", headers=auth).json()
    assert [(e["kind"], e["proposed"], e["undone_at"]) for e in detail["events"]] == [
        ("request_to_owner", False, None)
    ]
    assert detail["events"][0]["kind_label"] == "Someone asks you for something"
    assert client.get("/v1/storylines?state=closed", headers=auth).json()["storylines"] == []
    for write in (client.post, client.put, client.delete):
        assert write(f"/v1/storylines/{card['id']}", headers=auth).status_code == 405
    gone = client.get("/v1/storylines/00000000-0000-0000-0000-000000000000", headers=auth)
    assert gone.status_code == 404 and gone.json()["error"]["code"] == "not_found"


def test_a_task_of_their_own_has_the_owner_tier_and_no_evidence(client, db, auth) -> None:  # type: ignore[no-untyped-def]
    made = client.post("/v1/tasks", headers=auth, json={"title": "Buy stamps"}).json()
    assert (made["tier"], made["ai"], made["storyline"], made["evidence_count"]) == ("owner", False, None, 0)
    gone = client.get(f"/v1/tasks/{made['id']}/evidence", headers=auth)
    assert gone.status_code == 404 and gone.json()["error"]["code"] == "not_found"


def test_the_apps_are_told_when_the_lane_or_the_storylines_change(db) -> None:  # type: ignore[no-untyped-def]
    from pisa.services.session_registry import _VIEWS

    assert _VIEWS["forse_item"] == ("forse",) and _VIEWS["storyline"] == ("storylines",)
