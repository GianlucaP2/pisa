"""Overdue with late withdrawal (`pisa.perception.store.overdue`, T5.4): the check, on the valid time it is
given, marks an expectation past its window `missed` and raises one `overdue` surprise (none for `on_miss =
ignore`); a late arrival that meets it withdraws the surprise (`withdrawn_at`, `met_by`); a check again raises
nothing new; an expectation no replay derives any more clears its alarm; the contradiction rows keep their
shape; and every raise, withdrawal and clearing writes a journal row of codes only."""

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest

from pisa.perception import when as whenmod
from pisa.perception.store import expectation, overdue, questions, replay
from pisa.perception.store.blobs import BlobStore
from pisa.perception.tools.prompt import Card
from tests.perception_examples import FAKE_ROOT_SECRET
from tests.test_perception_copass import TYPES, courier, joins, mail, run, step, words_of
from tests.test_perception_expectations import fresh_store, ordered, record, rows

# the purchase of `ordered` awaits its shipment from 13 Nov 08:00 to 17 Nov 08:00 (P1D/P5D), a Tuesday; the
# grace of one business day (W7-1) runs to Wednesday 18 Nov 08:00
DUE = datetime(2026, 11, 17, 8, tzinfo=UTC)
MISS = datetime(2026, 11, 18, 8, tzinfo=UTC)
ZONE = "Europe/Rome"
# every kind the store can ask: the product's catalog releases four of them (D15); the overdue question's own
# rules (it guards an alarm, a no arms the line) are tested here
ALL_KINDS = replace(questions.load_config(), kinds=questions.KINDS)


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    with fresh_store(test_database_url, "_overdue") as c:
        yield c


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)


def check(conn: psycopg.Connection, now: datetime) -> overdue.Checked:
    with conn.transaction():
        return overdue.check(conn, now, TYPES, ZONE)


def alarms(conn: psycopg.Connection) -> list[dict[str, Any]]:
    return overdue.surprises(conn)


def journal(conn: psycopg.Connection) -> list[list[str]]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT codes FROM perception.change_log WHERE op = 'surprise' AND agent = %s ORDER BY seq",
            (overdue.AGENT,),
        ).fetchall()
    ]


def test_nothing_is_missed_before_the_window_ends(conn: psycopg.Connection, blobs: BlobStore) -> None:
    ordered(conn, blobs)
    assert overdue.next_due(conn, TYPES, ZONE) == MISS
    assert check(conn, DUE - timedelta(seconds=1)) == overdue.Checked()
    # W7-1: past the window's end, inside the grace: still nothing
    assert check(conn, MISS - timedelta(seconds=1)) == overdue.Checked()
    assert alarms(conn) == []


def test_a_window_past_its_end_is_missed_and_raises_one_overdue(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = ordered(conn, blobs)
    done = check(conn, MISS)
    # the shipment is missed and raises its alarm; the delivery slot (on_miss = ignore) is missed silently
    assert ("expect.0", "shipped", "missed") in rows(conn, matter)
    assert ("expect.2", "delivery_slot_set", "missed") in rows(conn, matter)
    assert len(done.missed) == 2 and len(done.raised) == 1
    (alarm,) = alarms(conn)
    shipped = next(x for x in expectation.stored(conn, [matter]) if x.event_type == "shipped")
    assert alarm["matter"] == matter and alarm["expectation"] == shipped.id
    assert alarm["opened_by"] == shipped.opened_by and alarm["slot"] == "shipped"
    # the due time is the window's end; the alarm's own time is the check's (W7-1: on the valid-time axis)
    assert (alarm["due_at"], alarm["state"], alarm["withdrawn_at"], alarm["met_by"]) == (
        DUE,
        "open",
        None,
        None,
    )
    assert alarm["detected_at"] == MISS
    assert shipped.missed_at == MISS  # the time the check was given, never a clock
    assert journal(conn) == [["overdue", "shipped", "ask"]]
    # the same check again raises nothing new
    assert check(conn, MISS + timedelta(hours=1)) == overdue.Checked()
    assert len(alarms(conn)) == 1 and overdue.next_due(conn, TYPES, ZONE) is None


def test_a_late_arrival_withdraws_the_alarm(conn: psycopg.Connection, blobs: BlobStore) -> None:
    matter = ordered(conn, blobs)
    check(conn, MISS + timedelta(hours=1))
    # the courier's record of 14 Nov arrives on 20 Nov: the shipment came in its window, learnt late
    fp = record(conn, blobs, courier("1", "in_transit", "2026-11-14T10:00:00Z"))
    assert fp.joined == "purchase"
    # W7-1: the replay that placed the late event (on its ingest, inside `record`) withdrew the alarm, as of
    # the valid time of the evidence that met it, never the time the replay ran
    (alarm,) = alarms(conn)
    shipped = conn.execute("SELECT n.id FROM perception.node n WHERE n.type = 'event.shipped'").fetchone()
    assert shipped is not None
    assert alarm["state"] == "withdrawn" and alarm["met_by"] == shipped[0]
    assert alarm["withdrawn_at"] == datetime(2026, 11, 14, 10, tzinfo=UTC)
    assert ("expect.0", "shipped", "met") in rows(conn, matter)
    assert journal(conn)[-1] == ["overdue", "shipped", "withdrawn"]
    # the delivery is awaited from the shipment's time, and a check after its window raises its own alarm
    delivered = next(
        x for x in expectation.stored(conn, [matter]) if x.event_type == "delivered|at_pickup_point"
    )
    assert delivered.end == datetime(2026, 11, 18, 10, tzinfo=UTC)
    # its grace runs to 19 Nov 10:00 (Thursday): nothing before, the alarm after
    assert check(conn, datetime(2026, 11, 19, 9, 59, tzinfo=UTC)).raised == ()
    raised = check(conn, datetime(2026, 11, 20, 12, tzinfo=UTC)).raised
    assert len(raised) == 1 and {a["slot"]: a["state"] for a in alarms(conn)} == {
        "shipped": "withdrawn",
        "delivered|at_pickup_point": "open",
    }


def test_an_alarm_whose_expectation_is_no_longer_derived_is_cleared(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = ordered(conn, blobs)
    check(conn, MISS)
    (alarm,) = alarms(conn)
    with conn.transaction():
        cleared = expectation.rebuild(conn, matter, [])
    assert cleared.cleared == (alarm["id"],) and len(cleared.deleted) == 2
    (after,) = alarms(conn)
    assert after["state"] == "cleared" and after["cleared_at"] is not None
    assert journal(conn)[-1] == ["overdue", "shipped", "cleared"]


def test_a_surprise_row_has_its_kind_s_shape(conn: psycopg.Connection, blobs: BlobStore) -> None:
    """An overdue names its matter and expectation and no facet; a contradiction cannot be withdrawn."""
    matter = ordered(conn, blobs)
    event = conn.execute("SELECT id FROM perception.node WHERE class = 'event'").fetchone()
    assert event is not None
    base = (uuid4(), b"\x01" * 32, matter, "shipped", matter, event[0], b"\x02" * 32, uuid4())
    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        conn.execute(  # an overdue with no expectation
            "INSERT INTO perception.surprise (id, kind, scope, scope_key, matter_id, slot, node_a, node_b, "
            "idem, op_id, due_at) VALUES (%s, 'overdue', 'matter', %s, %s, %s, %s, %s, %s, %s, now())",
            base,
        )
    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        conn.execute(  # a contradiction with no facets
            "INSERT INTO perception.surprise (id, kind, scope, scope_key, matter_id, slot, node_a, node_b, "
            "idem, op_id) VALUES (%s, 'contradiction', 'role', %s, %s, %s, %s, %s, %s, %s)",
            base,
        )


def test_the_check_reads_no_clock(conn: psycopg.Connection, blobs: BlobStore) -> None:
    """The same store checked at a past instant misses nothing that ends later, whatever the server's time."""
    ordered(conn, blobs)
    assert check(conn, datetime(2026, 11, 1, tzinfo=UTC)) == overdue.Checked()
    assert all(x.state == "open" for x in expectation.stored(conn))
    assert overdue.next_due(conn, TYPES, ZONE) is not None


# -- W7-1: the grace, an alarm of a state the matter left ------------------------------------------------


def test_the_grace_counts_business_days_in_the_user_s_zone() -> None:
    rome = whenmod.zone_of(ZONE)
    assert rome is not None
    friday = datetime(2026, 11, 20, 16, tzinfo=UTC)  # 17:00 in Rome
    assert overdue.grace_end(friday, 1, rome) == datetime(2026, 11, 23, 16, tzinfo=UTC)  # Monday
    saturday = datetime(2026, 11, 21, 9, tzinfo=UTC)
    assert overdue.grace_end(saturday, 1, rome) == datetime(2026, 11, 23, 9, tzinfo=UTC)
    tuesday = datetime(2026, 11, 17, 8, tzinfo=UTC)
    assert overdue.grace_end(tuesday, 0, rome) == tuesday
    assert overdue.grace_end(tuesday, 2, rome) == datetime(2026, 11, 19, 8, tzinfo=UTC)
    # the zone decides the day: Friday 23:30 UTC is Saturday 00:30 in Rome, so one business day is Monday
    late_friday = datetime(2026, 11, 20, 23, 30, tzinfo=UTC)
    assert overdue.grace_end(late_friday, 1, rome) == datetime(2026, 11, 22, 23, 30, tzinfo=UTC)
    # a playbook line's grace, else the default
    assert overdue.grace_of(TYPES, "matter.purchase", "expect.0") == TYPES.matters["purchase"].expect[0].grace
    assert overdue.grace_of(TYPES, "matter.purchase", "expect.99") == overdue.DEFAULT_GRACE
    assert all(x.grace == overdue.DEFAULT_GRACE == 1 for m in TYPES.matters.values() for x in m.expect)


def test_the_user_s_day_ends_at_midnight_in_their_zone_not_in_utc() -> None:
    """The one day boundary of the night step and every daily job (the valve, the night's pass, the
    questions it writes): midnight in the user's zone, never 00:00 UTC."""
    rome = whenmod.zone_of(ZONE)
    assert rome is not None
    # 23:30 UTC on 30 November is 00:30 on 1 December in Rome: that day ends at 23:00 UTC on 1 December
    assert overdue.day_end(datetime(2026, 11, 30, 23, 30, tzinfo=UTC), rome) == datetime(
        2026, 12, 1, 23, tzinfo=UTC
    )
    # 22:30 UTC is still 30 November in Rome: its night is at 23:00 UTC, an hour before 00:00 UTC
    assert overdue.day_end(datetime(2026, 11, 30, 22, 30, tzinfo=UTC), rome) == datetime(
        2026, 11, 30, 23, tzinfo=UTC
    )
    # summer time: midnight in Rome is 22:00 UTC
    assert overdue.day_end(datetime(2026, 7, 1, 12, tzinfo=UTC), rome) == datetime(2026, 7, 1, 22, tzinfo=UTC)


def test_a_held_step_keeps_the_alarm_and_a_step_that_left_the_state_withdraws_it(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """The shipment is missed. A mail says the parcel was refused at the door (another step, believed but
    held for its grade, unanswered): the alarm stands (W7-1, A1). Once the matter has left the state by a
    step that implies the awaited one, the alarm is withdrawn, met by that step, as of its evidence's valid
    time."""
    matter = ordered(conn, blobs)
    check(conn, MISS)
    obs = mail(
        "<o2@lumen-oak.example>",
        "The parcel of your order was refused at the door.",
        when="2026-11-19T10:00:00Z",
    )
    made = run(
        conn,
        blobs,
        obs,
        joins(matter, ("s1", "delivery_refused")),
        cards=[Card(str(matter), "matter.purchase")],
    )
    (alarm,) = alarms(conn)
    assert (alarm["slot"], alarm["state"]) == ("shipped", "open")
    assert ("expect.0", "shipped", "missed") in rows(conn, matter)
    # the step leaves the state (as an answered or applied one does): the rebuild withdraws the alarm
    refused = made["n1"]
    with conn.transaction():
        derived = [
            replace(x, state="cancelled", left_by=refused) if x.rule_ref == "expect.0" else x
            for x in expectation.derive(
                matter, TYPES.matters["purchase"], replay.replay(TYPES.matters["purchase"],
                replay.load(conn, matter)).records, {}, None,
            )
        ]  # fmt: skip
        expectation.rebuild(conn, matter, derived)
    (alarm,) = alarms(conn)
    assert (alarm["state"], alarm["met_by"]) == ("withdrawn", refused)
    assert alarm["withdrawn_at"] == datetime(2026, 11, 19, 10, tzinfo=UTC)
    assert journal(conn)[-1] == ["overdue", "shipped", "withdrawn"]


def test_only_a_key_facet_ties_a_cue_s_role_to_another_matter() -> None:
    assert overdue.key_roles(TYPES, "matter.purchase", ("order.order_number", "seller.name")) == ["order"]
    assert overdue.key_roles(TYPES, "matter.sale", ("order.order_number", "parcel.tracking_number")) == [
        "order",
        "parcel",
    ]
    assert overdue.key_roles(TYPES, "matter.appointment", ("place.name", "venue.name")) == []


def test_a_step_that_came_by_another_route_raises_no_alarm(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """The purchase awaits its shipment; the order (the entity, by its key) is bound in a second purchase
    whose courier route saw the shipment in time: the step came, under another matter, so the shipment is
    missed silently, never alarmed (W7-1)."""
    matter = ordered(conn, blobs)
    text = "Order LO-48213 is on its way."
    key = {**words_of(text, "s1", "LO-48213"), "slot": "key"}
    obs = mail("<o3@lumen-oak.example>", text, when="2026-11-14T10:00:00Z")
    plan = [
        step("n1", "graph.create_node", type="order", evidence=[{"segment": "s1"}],
             facets=[{"name": "order_number", "value": key}]),
        step("n2", "graph.create_edge", **{"from": str(matter), "to": "$n1", "type": "role", "label": "order",
                                           "evidence": [{"segment": "s1"}]}),
        step("n3", "graph.create_node", type="matter.purchase", evidence=[{"segment": "s1", "slot": "kind"}]),
        step("n4", "graph.create_node", type="event.shipped", evidence=[{"segment": "s1"}],
             attrs={"relation": "opens"}),
        step("n5", "graph.create_edge", **{"from": "$n4", "to": "$n3", "type": "part_of",
                                           "evidence": [{"segment": "s1"}]}),
        step("n6", "graph.create_edge", **{"from": "$n3", "to": "$n1", "type": "role", "label": "order",
                                           "evidence": [{"segment": "s1"}]}),
    ]  # fmt: skip
    run(conn, blobs, obs, plan, cards=[Card(str(matter), "matter.purchase")])
    done = check(conn, MISS)
    assert ("expect.0", "shipped", "missed") in rows(conn, matter)
    assert len(done.missed) == 2 and done.raised == () and alarms(conn) == []  # the shipment and the slot


# -- A1's W8-2 ruling (iii): an alarm held while its question is pending, with a release valve ------------


def user_cancels(conn: psycopg.Connection, blobs: BlobStore, matter: Any, when: str) -> Any:
    """The user's own words say the order is cancelled: a terminal step with a clean support (the user's
    words), on a hypothesis, held for the user's word (`needs_confirmation`). Its `part_of` edge."""
    from tests.test_perception_owner_open import chat

    obs = chat("t-cancel", "I cancelled the lamp order.", when)
    seg = obs["data"]["segments"][0]["id"]
    made = run(
        conn, blobs, obs, joins(matter, (seg, "cancelled")), cards=[Card(str(matter), "matter.purchase")]
    )
    row = conn.execute(
        "SELECT reasons[1] FROM perception.matter_state WHERE edge_id = %s", (made["n2"],)
    ).fetchone()
    assert row == ("needs_confirmation",)
    return made["n2"]


def question_of(conn: psycopg.Connection, edge: Any) -> Any:
    from psycopg.types.json import Jsonb

    row = conn.execute(
        "SELECT id FROM perception.question WHERE kind = 'confirm_step' AND about @> %s",
        (Jsonb([{"kind": "edge", "id": str(edge)}]),),
    ).fetchone()
    assert row is not None
    return row[0]


# the end of the user's day (Rome) on which the shipment's grace ran out: its question's budget window
DAY_END = datetime(2026, 11, 18, 23, tzinfo=UTC)


def test_an_alarm_is_held_while_its_question_awaits_release_and_fires_at_the_valve(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """The purchase awaits its shipment; before its grace runs out the user says the order is cancelled (held
    for the user's word, with a clean support). While that step's confirm question is a candidate, the
    shipment's alarm is held (the expectation stays open, `held` names it, `next_due` counts the valve);
    unreleased by the end of the user's day on which the grace ran out, it fires at once, with its normal
    due time. Nothing is silenced for good."""
    matter = ordered(conn, blobs)
    user_cancels(conn, blobs, matter, "2026-11-16T19:00:00Z")
    wait = next(x for x in expectation.stored(conn, [matter]) if x.event_type == "shipped")
    done = check(conn, MISS)
    assert done.held == (wait.id,) and done.raised == () and alarms(conn) == []
    assert ("expect.0", "shipped", "open") in rows(conn, matter)
    assert overdue.next_due(conn, TYPES, ZONE) == DAY_END
    assert check(conn, DAY_END - timedelta(hours=1)).held == (wait.id,)
    done = check(conn, DAY_END)
    assert done.held == () and len(done.raised) == 1
    (alarm,) = alarms(conn)
    assert (alarm["slot"], alarm["state"], alarm["due_at"], alarm["detected_at"]) == (
        "shipped", "open", DUE, DAY_END,
    )  # fmt: skip


def test_a_released_question_holds_the_alarm_until_it_expires_and_a_yes_ends_the_wait(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """Released, the question holds the alarm to its expiry: unanswered, the alarm fires then (the wait is not
    ended by the expiry); answered yes before it, the step applies and the wait is cancelled, so nothing ever
    fires; answered no, the step is rejected and the alarm fires at the next check."""
    matter = ordered(conn, blobs)
    edge = user_cancels(conn, blobs, matter, "2026-11-16T19:00:00Z")
    qid = question_of(conn, edge)
    expires = datetime(2026, 11, 19, 12, tzinfo=UTC)
    conn.execute(
        "UPDATE perception.question SET state = 'released', released_at = %s, expires_at = %s WHERE id = %s",
        (expires - timedelta(days=2), expires, qid),
    )
    assert check(conn, DAY_END).held != () and alarms(conn) == []
    assert overdue.next_due(conn, TYPES, ZONE) == expires
    done = check(conn, expires)
    assert len(done.raised) == 1 and alarms(conn)[0]["detected_at"] == expires


def test_an_answer_to_the_held_step_settles_its_held_alarm(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """The user's yes applies the cancellation, which leaves the state: the wait is cancelled and no alarm
    ever fires; the user's no rejects it: nothing holds the alarm any more, and it fires at once."""
    from pisa.perception.store import answers
    from pisa.perception.store import erase as eraser
    from tests.test_perception_answers import CATALOG, CONFIG, GATE
    from tests.test_perception_answers import check as gate_check

    def tap(n: int, qid: Any, reply: str) -> bytes:
        raw = {
            "answer_id": f"tap-h{n}", "said_at": "2026-11-18T10:00:00Z", "device": "iphone-1",
            "op_id": f"op-tap-h{n}", "question": str(qid), "reply": reply,
        }  # fmt: skip
        return answers.record(conn, raw, catalog=CATALOG, gate=lambda o: gate_check(o, GATE), blobs=blobs)

    matter = ordered(conn, blobs)
    edge = user_cancels(conn, blobs, matter, "2026-11-16T19:00:00Z")
    qid = question_of(conn, edge)
    at = datetime(2026, 11, 18, 10, tzinfo=UTC)
    conn.execute(
        "UPDATE perception.question SET state = 'released', released_at = %s, expires_at = %s WHERE id = %s",
        (at, at + CONFIG.expire_after, qid),
    )
    assert check(conn, at).held != ()
    obs = tap(1, qid, "yes")
    answers.answer(conn, qid, "yes", obs, types=TYPES, rule="strict", now=at, config=CONFIG)
    assert ("expect.0", "shipped", "cancelled") in rows(conn, matter)
    assert check(conn, at + timedelta(days=5)).raised == () and alarms(conn) == []
    # the undo: the hold is back, its question pending
    eraser.erase(conn, [obs], types=TYPES, rule="strict", blobs=blobs)
    conn.execute(
        "UPDATE perception.question SET state = 'released', released_at = %s, expires_at = %s WHERE id = %s",
        (at, at + CONFIG.expire_after, qid),
    )
    assert check(conn, at + timedelta(hours=1)).held != ()
    no = tap(2, qid, "no")
    answers.answer(conn, qid, "no", no, types=TYPES, rule="strict", now=at, config=CONFIG)
    done = check(conn, at + timedelta(hours=2))
    assert done.held == () and len(done.raised) == 1


def test_a_step_with_no_clean_support_holds_no_alarm(conn: psycopg.Connection, blobs: BlobStore) -> None:
    """A step only outside text states that no line of the state awaits and that does not cancel the matter
    (the shop's mail saying the order was delivered, skipping its shipment: a lure's shape) is held for the
    user's word but has no clean support of its own and ends no wait (A1's W8-3 ruling 2 asks only about a
    claim that would): it never holds the alarm (a lure could otherwise delay one), so the shipment's alarm
    fires when its grace runs out."""
    matter = ordered(conn, blobs)
    obs = mail("<o4@lumen-oak.example>", "Your order was delivered.", when="2026-11-16T19:00:00Z")
    made = run(
        conn, blobs, obs, joins(matter, ("s1", "delivered")), cards=[Card(str(matter), "matter.purchase")]
    )
    held = conn.execute(
        "SELECT reasons[1] FROM perception.matter_state WHERE edge_id = %s", (made["n2"],)
    ).fetchone()
    assert held == ("outside_only",)
    done = check(conn, MISS)
    assert done.held == () and len(done.raised) == 1


# -- A1's W8-4 ruling 1: a question that would prevent a pending alarm is released before its valve --------


def rival(conn: psycopg.Connection, value: float) -> Any:
    """A candidate question about something else, worth more than any held step."""
    from psycopg.types.json import Jsonb

    qid = uuid4()
    conn.execute(
        "INSERT INTO perception.question (id, kind, about, options, value, cost) "
        "VALUES (%s, 'identity', %s, %s, %s, 1)",
        (
            qid,
            Jsonb([{"kind": "edge", "id": str(uuid4()), "value": value}]),
            Jsonb(["same", "different"]),
            value,
        ),
    )
    return qid


def test_a_question_that_would_prevent_a_pending_alarm_is_released_first_before_its_valve(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """The shipment's grace has run out and the user's cancellation awaits its confirm question: that question
    is released before a question worth more (budget 1), so the answer can come before the alarm would fire,
    and the alarm stays held to the question's expiry. Once the valve (the end of the user's day on which the
    grace ran out) has passed, the question guards nothing any more: releasing it then would only delay the
    alarm."""
    from pisa.perception import calibrator as cal

    config = ALL_KINDS.with_budget(1)
    matter = ordered(conn, blobs)
    edge = user_cancels(conn, blobs, matter, "2026-11-16T19:00:00Z")
    with conn.transaction():
        questions.refresh(conn, TYPES, cal.Table(), config)
    qid = question_of(conn, edge)
    big = rival(conn, 100.0)
    assert overdue.guards(conn, MISS, TYPES, ZONE) == {qid: DAY_END}
    assert overdue.guards(conn, DAY_END, TYPES, ZONE) == {}
    assert overdue.guards(conn, DUE - timedelta(hours=1), TYPES, ZONE) == {}  # no alarm pending yet
    only = questions.release(conn, MISS, config, ZONE, types=TYPES, guards_only=True)
    assert only.released == (qid,)
    assert questions.release(conn, MISS, config.with_budget(2), ZONE, types=TYPES).released == (big,)
    done = check(conn, DAY_END)
    assert done.held != () and alarms(conn) == []


def test_when_the_day_s_budget_is_full_the_held_alarm_fires_at_its_valve(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """The day's budget is already spent: the guard is not released, nothing is silenced, and the alarm
    fires at the valve as before; the next day's release finds it no guard any more."""
    from pisa.perception import calibrator as cal
    from pisa.perception.store import questions

    config = ALL_KINDS.with_budget(1)
    matter = ordered(conn, blobs)
    user_cancels(conn, blobs, matter, "2026-11-16T19:00:00Z")
    with conn.transaction():
        questions.refresh(conn, TYPES, cal.Table(), config)
    spent = rival(conn, 100.0)
    conn.execute(
        "UPDATE perception.question SET state = 'released', released_at = %s, expires_at = %s WHERE id = %s",
        (MISS - timedelta(hours=2), MISS + timedelta(days=2), spent),
    )
    assert questions.release(conn, MISS, config, ZONE, types=TYPES, guards_only=True).released == ()
    done = check(conn, DAY_END)
    assert done.held == () and len(done.raised) == 1
    assert overdue.guards(conn, DAY_END + timedelta(hours=1), TYPES, ZONE) == {}


# -- A1's W9 ruling 2 (migration 0021): a wait the store first knew of after its grace ran out --------------

# the store first knows of the shipment's wait on Thursday 19 Nov at 09:00 (an order ingested late, the
# day after its valve, `DAY_END`), while the user's cancellation is already stored; the end of that user's day
KNOWN = datetime(2026, 11, 19, 9, tzinfo=UTC)
KNOWN_DAY_END = datetime(2026, 11, 19, 23, tzinfo=UTC)


def known_late(conn: psycopg.Connection, blobs: BlobStore, at: datetime) -> tuple[Any, Any]:
    """The purchase awaiting its shipment and the user's held cancellation, both first known at `at`: the
    wait's id and the cancellation's `part_of` edge."""
    matter = ordered(conn, blobs)
    edge = user_cancels(conn, blobs, matter, "2026-11-16T19:00:00Z")
    with conn.transaction():
        overdue.know(conn, at)
    wait = next(x for x in expectation.stored(conn, [matter]) if x.event_type == "shipped")
    return wait.id, edge


def known_at(conn: psycopg.Connection, wait: Any) -> Any:
    row = conn.execute("SELECT known_at FROM perception.expectation WHERE id = %s", (wait,)).fetchone()
    assert row is not None
    return row[0]


def test_a_wait_first_known_after_its_valve_is_held_to_the_end_of_that_day_then_fires(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """The order arrives after the shipment's grace and its valve have passed, while the user's cancellation
    is already stored: the store first knew of the wait at `KNOWN`, so its question's valve is the end of
    that user's day, never earlier (it would fire before the question could be asked) and never more than
    one user-day after first knowledge. The question is a guard until then, the alarm is held, and with no
    answer it fires at that valve with its normal due time. A later `know` keeps the first instant."""
    wait, edge = known_late(conn, blobs, KNOWN)
    assert known_at(conn, wait) == KNOWN
    with conn.transaction():
        overdue.know(conn, KNOWN + timedelta(days=3))
    assert known_at(conn, wait) == KNOWN
    qid = question_of(conn, edge)
    assert overdue.guards(conn, KNOWN, TYPES, ZONE) == {qid: KNOWN_DAY_END}
    done = check(conn, KNOWN)
    assert done.held == (wait,) and done.raised == () and alarms(conn) == []
    assert overdue.next_due(conn, TYPES, ZONE) == KNOWN_DAY_END <= KNOWN + timedelta(days=1)
    assert check(conn, KNOWN_DAY_END - timedelta(hours=1)).held == (wait,)
    done = check(conn, KNOWN_DAY_END)
    assert done.held == () and len(done.raised) == 1
    (alarm,) = alarms(conn)
    assert (alarm["slot"], alarm["state"], alarm["due_at"], alarm["detected_at"]) == (
        "shipped", "open", DUE, KNOWN_DAY_END,
    )  # fmt: skip


def test_a_late_known_wait_s_question_is_released_before_its_alarm_which_fires_if_no_answer_comes(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """At budget 1, with a question worth more waiting, the late-known wait's question is released first (it
    guards a pending alarm); released, it holds the alarm to its expiry, and unanswered the alarm fires then:
    nothing is silenced."""
    from pisa.perception import calibrator as cal
    from pisa.perception.store import questions

    config = ALL_KINDS.with_budget(1)
    wait, edge = known_late(conn, blobs, KNOWN)
    with conn.transaction():
        questions.refresh(conn, TYPES, cal.Table(), config)
    qid = question_of(conn, edge)
    rival(conn, 100.0)
    assert questions.release(conn, KNOWN, config, ZONE, types=TYPES, guards_only=True).released == (qid,)
    row = conn.execute("SELECT expires_at FROM perception.question WHERE id = %s", (qid,)).fetchone()
    assert row is not None and row[0] is not None
    expires = row[0]
    assert check(conn, KNOWN_DAY_END).held == (wait,) and alarms(conn) == []
    assert overdue.next_due(conn, TYPES, ZONE) == expires
    done = check(conn, expires)
    assert done.held == () and len(done.raised) == 1 and alarms(conn)[0]["detected_at"] == expires


def test_a_wait_known_before_its_grace_ran_out_keeps_the_valve_of_its_grace_s_day(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """First known before its grace ran out (an order on time), the wait's valve is unchanged: the end of the
    user's day on which the grace ran out."""
    wait, edge = known_late(conn, blobs, MISS - timedelta(hours=1))
    assert overdue.guards(conn, MISS, TYPES, ZONE) == {question_of(conn, edge): DAY_END}
    assert check(conn, DAY_END).raised != () and known_at(conn, wait) == MISS - timedelta(hours=1)
