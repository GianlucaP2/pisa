"""Expectations (`pisa.perception.store.expectation`, T5.3): what each state a matter enters awaits, derived
from the replay's records (pure: windows, met, cancelled, the believed step, an expected check's senses,
determinism), written on every replay and kept `missed` until met; the priming set, recorded for a model's
plan only; and the expectation route of the field maps (`tools.fieldmap` `joins`, through
`store.candidates.Found.expected`): a courier record joins the one purchase awaiting its event, a calendar row
naming a purchase's item is that purchase's delivery slot, not an appointment."""

import random
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import UUID

import psycopg
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from psycopg import sql

from pisa.catalog.graph import NEW
from pisa.perception.store import candidates as candmod
from pisa.perception.store import expectation, replay
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.migrate import migrate
from pisa.perception.store.replay import EventIn
from pisa.perception.tools import fieldmap
from pisa.perception.tools.executor import execute_record
from pisa.perception.tools.prompt import Card
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET, RFC6901, envelope, frag, seg
from tests.test_perception_copass import CATALOG, MAPS, TYPES, courier, mail, passes, run, step, words_of
from tests.test_perception_replay import code_record, event, own_words, support

PURCHASE = TYPES.matters["purchase"]
APPOINTMENT = TYPES.matters["appointment"]
T0 = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)
M = UUID(int=77)


def hours(n: float) -> datetime:
    return T0 + timedelta(hours=n)


def derived(m: Any, events: list[EventIn], senses: dict[UUID, frozenset[str]] | None = None) -> list[Any]:
    done = replay.replay(m, events)
    kinds = {e.event_id: e.kind for e in events}
    sense_of = senses or {e.event_id: frozenset(s.sense for s in e.supports) for e in events}
    return list(expectation.derive(M, m, done.records, kinds, sense_of))


def by_line(xs: list[Any]) -> list[tuple[str, str, str]]:
    return [(x.rule_ref, x.event_type, x.state) for x in xs]


def calendar(obs: int) -> Any:
    """A field map's evidence on a row of the user's connected calendar."""
    return support(
        added_by="code", obs=obs, author="owner", origin="structured", trust="known", sense="calendar"
    )


# -- pure ----------------------------------------------------------------------------------------------------


def test_the_window_is_the_first_alternative_code_resolves() -> None:
    assert expectation.window("P1D/P5D", T0) == (T0 + timedelta(days=1), T0 + timedelta(days=5))
    assert expectation.window("stated|P2D/P4D", T0) == (T0 + timedelta(days=2), T0 + timedelta(days=4))
    assert expectation.window("P0D/PT3H", T0) == (T0, T0 + timedelta(hours=3))
    # a stated date or a facet's time is not resolved yet: awaited with no due time
    assert expectation.window("booking.when/PT3H", T0) == (T0, None)
    assert expectation.window("stated", T0) == (T0, None)


def test_each_entered_state_arms_its_lines_and_the_next_step_meets_them() -> None:
    order = event("order_placed", 0)
    xs = derived(PURCHASE, [order])
    assert by_line(xs) == [("expect.0", "shipped", "open"), ("expect.2", "delivery_slot_set", "open")]
    shipped = xs[0]
    assert (shipped.opened_by, shipped.entered) == (order.event_id, order.t_event)
    assert (shipped.start, shipped.end) == (hours(24), hours(120))
    assert (shipped.on_miss, shipped.from_role, shipped.moves_state) == ("ask", "seller", True)
    assert shipped.cues == ("order.order_number", "seller.name")
    xs = derived(PURCHASE, [order, event("shipped", 30)])
    assert by_line(xs) == [
        ("expect.0", "shipped", "met"),
        ("expect.2", "delivery_slot_set", "cancelled"),
        ("expect.1", "delivered|at_pickup_point", "open"),
        ("expect.2", "delivery_slot_set", "open"),  # not met while ordered: awaited again once shipped
        ("expect.3", "delivery_refused", "open"),  # W7-1: gold's other next step once shipped
    ]
    assert xs[0].met_by == UUID(int=31)
    assert (xs[2].start, xs[2].end) == (hours(30 + 48), hours(30 + 96))  # `stated` skipped: P2D/P4D


def test_a_check_met_in_the_state_it_came_from_is_not_awaited_again() -> None:
    slot = event("delivery_slot_set", 5, "corroborated", calendar(6))
    xs = derived(PURCHASE, [event("order_placed", 0), slot, event("shipped", 30)])
    assert ("expect.2", "delivery_slot_set", "met") in by_line(xs)
    assert [x.rule_ref for x in xs].count("expect.2") == 1


def test_a_restatement_or_outside_text_alone_never_meets() -> None:
    order = event("order_placed", 0)
    again = event("shipped", 30, "corroborated", relation="restates")
    assert by_line(derived(PURCHASE, [order, again]))[0] == ("expect.0", "shipped", "open")
    lure = event("shipped", 31, "corroborated", support(obs=40))  # outside text, tainted below
    tainted = replace(lure, supports=(support(obs=40, origin="quoted"),))
    assert replay.replay(PURCHASE, [order, tainted]).records[1].reasons[0] == "outside_only"
    assert by_line(derived(PURCHASE, [order, tainted]))[0] == ("expect.0", "shipped", "open")


def test_a_step_held_for_its_grade_meets_and_arms_what_follows() -> None:
    """A shipment linked by association (a hypothesis) is held, never applied, yet it came: the delivery is
    awaited from it."""
    order = event("order_placed", 0)
    held = event("shipped", 30, "hypothesis", code_record(31))
    assert replay.replay(PURCHASE, [order, held]).records[1].reasons[0] == "hypothesis"
    xs = derived(PURCHASE, [order, held])
    assert ("expect.0", "shipped", "met") in by_line(xs)
    delivered = next(x for x in xs if x.event_type == "delivered|at_pickup_point")
    assert delivered.opened_by == held.event_id and delivered.state == "open"
    # a terminal step held for confirmation meets the delivery; W7-1: held, it keeps what the shipped state
    # awaits otherwise open until the user answers (the slot, the refusal); applied, nothing stays open
    done = derived(PURCHASE, [order, held, event("delivered", 80)])
    assert next(x for x in done if x.event_type == "delivered|at_pickup_point").state == "met"
    assert {x.event_type for x in done if x.state == "open"} == {"delivery_slot_set", "delivery_refused"}
    applied = derived(PURCHASE, [order, held, event("delivered", 80, "confirmed")])
    assert all(x.state != "open" for x in applied)


def test_another_step_in_between_does_not_stop_the_awaited_one() -> None:
    """A sale awaits its shipment once sold; the label comes first, then the shipment: the wait was met."""
    sale = TYPES.matters["sale"]
    xs = derived(sale, [event("order_placed", 0), event("label_created", 10), event("shipped", 40)])
    shipped = next(x for x in xs if x.event_type == "shipped")
    assert (shipped.state, shipped.met_by) == ("met", UUID(int=41))


def test_a_wait_armed_again_replaces_the_earlier_one() -> None:
    """W8-2: a shipment is reported twice, each report held for its grade (a mail, then the courier's record
    joined by association): the later report arms the delivery's wait again, and the wait the first armed is
    cancelled by it (`left_by`), never left open behind the new one (where it would raise a false alarm, as
    nothing in its scope could meet it). The delivery after both meets the later wait."""
    order = event("order_placed", 0, "confirmed")
    first = event("shipped", 30, "hypothesis", code_record(31))
    second = event("shipped", 40, "hypothesis", code_record(41))
    done = replay.replay(PURCHASE, [order, first, second])
    assert [(r.reasons[0], r.from_state, r.to_state) for r in done.records[1:]] == [
        ("hypothesis", "ordered", "shipped"),
        ("hypothesis", "ordered", "shipped"),
    ]
    xs = derived(PURCHASE, [order, first, second, event("delivered", 80)])
    delivered = [x for x in xs if x.event_type == "delivered|at_pickup_point"]
    assert [(x.opened_by, x.state, x.met_by, x.left_by) for x in delivered] == [
        (first.event_id, "cancelled", None, second.event_id),
        (second.event_id, "met", UUID(int=81), None),
    ]
    # with nothing after them, only the later wait is open
    xs = derived(PURCHASE, [order, first, second])
    assert [(x.opened_by, x.state) for x in xs if x.event_type == "delivered|at_pickup_point"] == [
        (first.event_id, "cancelled"),
        (second.event_id, "open"),
    ]
    # a later report resting on outside text from an author who is no anchored party (a lure restating the
    # shipment) never replaces the wait: the first goes on past it, and the delivery after both meets it
    done = replay.replay(PURCHASE, [order, first, second, event("delivered", 80)])
    kinds = {e.event_id: e.kind for e in (order, first, second)} | {UUID(int=81): "delivered"}
    lured = expectation.derive(
        M, PURCHASE, done.records, kinds, None, frozenset(), frozenset({second.event_id})
    )
    assert [
        (x.opened_by, x.state, x.met_by) for x in lured if x.event_type == "delivered|at_pickup_point"
    ] == [
        (first.event_id, "met", UUID(int=81)),
    ]


def test_an_entry_before_the_awaited_event_cancels_it() -> None:
    xs = derived(PURCHASE, [event("order_placed", 0), event("delivered", 30, "confirmed")])
    assert by_line(xs) == [
        ("expect.0", "shipped", "cancelled"),
        ("expect.2", "delivery_slot_set", "cancelled"),
    ]


def test_an_expected_check_is_met_only_through_its_senses_the_entering_event_included() -> None:
    """The calendar row of an appointment: a booking read from the calendar is its own row; one read from a
    mail awaits it, and a calendar row later meets it."""
    booked_in_calendar = event("appointment", 0, "corroborated", calendar(2))
    row = by_line(derived(APPOINTMENT, [booked_in_calendar]))
    assert ("expect.0", "calendar_row|appointment", "met") in row
    booked_by_mail = event("appointment", 0, "corroborated", support(obs=3))
    assert ("expect.0", "calendar_row|appointment", "open") in by_line(derived(APPOINTMENT, [booked_by_mail]))
    later_row = event("appointment", 1, "corroborated", calendar(2))
    xs = derived(APPOINTMENT, [booked_by_mail, later_row])
    check = next(x for x in xs if x.rule_ref == "expect.0")
    assert (check.state, check.met_by) == ("met", later_row.event_id)
    # W7-1: `attended` is awaited one to fourteen days after the booking (gold's window), and the booking's
    # own calendar row (the same step again) is no move: the awaited reschedule is still open
    attended = next(x for x in xs if x.rule_ref == "expect.1")
    assert (attended.start, attended.end, attended.state) == (hours(24), hours(14 * 24), "open")
    moved = next(x for x in xs if x.rule_ref == "expect.2")
    assert (moved.event_type, moved.state, moved.met_by) == ("appointment", "open", None)
    # in a rescheduled state the visit is awaited with no due time (counted from the booking's time)
    rescheduled = next(x for x in APPOINTMENT.expect if x.in_ == "rescheduled")
    assert expectation.window(rescheduled.window, T0) == (T0, None)


def test_ids_are_fixed_by_the_matter_line_and_entering_event() -> None:
    order = event("order_placed", 0)
    xs = derived(PURCHASE, [order, event("delivery_slot_set", 3)])
    assert xs[0].id == expectation.expectation_id(M, "expect.0", order.event_id)
    assert [x.id for x in derived(PURCHASE, [order])] == [x.id for x in xs]


@settings(max_examples=60, deadline=None)
@given(st.randoms(use_true_random=False))
def test_shuffled_inputs_give_the_same_expectations(rnd: random.Random) -> None:
    kinds = ["order_placed", "shipped", "delivered", "cancelled", "delivery_slot_set", "inquiry_sent"]
    events = [
        event(
            rnd.choice(kinds),
            i * 7,
            rnd.choice(["hypothesis", "corroborated", "confirmed"]),
            relation=rnd.choice(["advances", "restates", None]),
        )
        for i in range(rnd.randint(0, 9))
    ]
    want = derived(PURCHASE, events)
    shuffled = events[:]
    rnd.shuffle(shuffled)
    assert derived(PURCHASE, shuffled) == want


def test_an_owner_report_that_opens_awaits_nothing() -> None:
    """The user's own report of an order opens the matter and moves nothing: no state is entered."""
    assert replay.replay(PURCHASE, [event("order_placed", 0, "corroborated", own_words(1))]).state == NEW
    assert derived(PURCHASE, [event("order_placed", 0, "corroborated", own_words(1))]) == []


# -- the store -----------------------------------------------------------------------------------------------

ORDER = "Your order LO-48213 is confirmed: Arco desk lamp, brass."
ORDERED_AT = "2026-11-12T08:00:00Z"


@contextmanager
def fresh_store(test_database_url: str, suffix: str) -> Iterator[psycopg.Connection]:
    """A database of its own, migrated, dropped after the test."""
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + suffix
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = urlunparse(parsed._replace(path=f"/{name}"))
    migrate(url)
    with psycopg.connect(url, autocommit=True) as c:
        yield c
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    with fresh_store(test_database_url, "_expect") as c:
        yield c


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)


def order_mail(subject: str = "<o1@lumen-oak.example>", when: str = ORDERED_AT) -> dict[str, Any]:
    return mail(subject, ORDER, when=when)


def order_plan(obs: dict[str, Any]) -> list[dict[str, Any]]:
    """The shop's order opens a purchase, with its item (a named product) bound by a role."""
    name = {**words_of(ORDER, "s1", "Arco desk lamp, brass"), "slot": "name"}
    return [
        step("n1", "graph.create_node", type="matter.purchase", evidence=[{"segment": "s1", "slot": "kind"}]),
        step(
            "n2", "graph.create_node", type="event.order_placed", evidence=[{"segment": "s1"}],
            attrs={"relation": "opens"},
        ),
        step("n3", "graph.create_edge", **{"from": "$n2", "to": "$n1", "type": "part_of",
                                           "evidence": [{"segment": "s1"}]}),
        step("n4", "graph.create_node", type="product", evidence=[{"segment": "s1"}],
             facets=[{"name": "name", "value": name}]),
        step("n5", "graph.create_edge", **{"from": "$n1", "to": "$n4", "type": "role", "label": "item",
                                           "evidence": [{"segment": "s1"}]}),
    ]  # fmt: skip


def ordered(conn: psycopg.Connection, blobs: BlobStore, subject: str = "<o1@lumen-oak.example>") -> UUID:
    obs = order_mail(subject)
    made = run(conn, blobs, obs, order_plan(obs))
    return made["n1"]


def calendar_row(
    title: str, captured: str, start: str, *, uid: str = "slot-1@cal.example", supersedes: str | None = None
) -> dict[str, Any]:
    ref: dict[str, Any] = {"revision": "1" if supersedes else "0"}
    if supersedes:
        ref["supersedes"] = supersedes
    record = {
        "@type": "Event", "uid": uid, "sequence": int(ref["revision"]), "updated": captured, "title": title,
        "start": start, "timeZone": "Europe/Rome", "duration": "PT2H",
    }  # fmt: skip
    return envelope(
        "pisa:calendar/cal-acct-1",
        "pisa.obs.calendar.event",
        uid,
        captured,
        {
            "sense": "calendar", "channel": "google_api", "account_class": "personal", "ref": ref,
            "times": {"valid": {"start": captured}, "captured": captured, "clock": {"basis": "source_api"}},
            "actor": {"role": "owner", "ids": [{"scheme": "account", "value": "cal-acct-1"}]},
            "trust": {"proof": "source_auth"},
            "parts": [{"id": "p1", "role": "record", "fidelity": "source",
                       "media_type": "application/jscalendar+json", "json": record}],
            "segments": [seg(i, "p1", "field", frag(RFC6901, p), "owner", "structured", True)
                         for i, p in ((1, "/start"), (2, "/title"))],
            "privacy": {"people": "none_possible", "cloud": "codes_only"},
            "retention": {"class": "structured_matter"},
            "adapter": {"name": "calendar.jscalendar", "version": 1},
        },
    )  # fmt: skip


def record(conn: psycopg.Connection, blobs: BlobStore, obs: dict[str, Any]) -> fieldmap.FieldPlan:
    """A structured record through the product's path: the store's search, the field map, the executor."""
    fp, ex = execute_record(
        conn, obs, maps=MAPS, binder=None, types=TYPES, gate=passes, blobs=blobs, owner_zone="Europe/Rome",
        field_maps=MAPS,
    )  # fmt: skip
    assert ex.ingest.status in ("inserted", "revised"), ex.ingest
    assert not ex.refusals, ex.refusals
    return fp


def rows(conn: psycopg.Connection, matter: UUID) -> list[tuple[str, str, str]]:
    return [(x.rule_ref, x.event_type, x.state) for x in expectation.stored(conn, [matter])]


def events_of(conn: psycopg.Connection, matter: UUID) -> list[str]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT n.type FROM perception.edge e JOIN perception.node n ON n.id = e.from_id "
            "WHERE e.to_id = %s AND e.type = 'part_of' AND upper_inf(e.sys) ORDER BY lower(n.valid), n.type",
            (matter,),
        ).fetchall()
    ]


def matters(conn: psycopg.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT type FROM perception.node WHERE class = 'matter' ORDER BY 1")]


def test_the_replay_writes_the_expectations_and_a_rebuild_keeps_missed_until_met(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = ordered(conn, blobs)
    assert rows(conn, matter) == [("expect.2", "delivery_slot_set", "open"), ("expect.0", "shipped", "open")]
    shipped = next(x for x in expectation.stored(conn, [matter]) if x.event_type == "shipped")
    assert (shipped.start, shipped.end) == (
        datetime(2026, 11, 13, 8, tzinfo=UTC),
        datetime(2026, 11, 17, 8, tzinfo=UTC),
    )
    assert shipped.senses == ("mail", "api.courier") and shipped.moves_state
    # a rebuild of the same records writes nothing; a missed row stays missed while nothing meets it
    conn.execute(
        "UPDATE perception.expectation SET state = 'missed', missed_at = now() WHERE id = %s", (shipped.id,)
    )
    m = replay.matter_of(conn, TYPES, matter)
    assert m is not None
    with conn.transaction():
        events = replay.load(conn, matter)
        done = replay.replay(m, events)
        again = expectation.derive(matter, m, done.records, {e.event_id: e.kind for e in events})
        assert expectation.rebuild(conn, matter, again).written == ()
    assert ("expect.0", "shipped", "missed") in rows(conn, matter)
    # the courier's record joins the purchase that awaits it, and meets the missed expectation
    fp = record(conn, blobs, courier("1", "in_transit", "2026-11-14T10:00:00Z"))
    assert fp.joined == "purchase"
    got = rows(conn, matter)
    assert ("expect.0", "shipped", "met") in got and ("expect.1", "delivered|at_pickup_point", "open") in got


def test_the_priming_set_is_recorded_for_a_model_plan_only(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = ordered(conn, blobs)
    item = conn.execute(
        "SELECT f.id FROM perception.facet f JOIN perception.edge r ON r.to_id = f.node_id "
        "AND r.label = 'item' WHERE r.from_id = %s AND f.name = 'name'",
        (matter,),
    ).fetchone()
    assert item is not None
    # a mail of the shop's in the shipment's window: the call would be told to look for the shipment
    later = mail("<o2@lumen-oak.example>", "Your parcel is on its way.", when="2026-11-14T09:00:00Z")
    run(conn, blobs, later, [])
    primed = conn.execute(
        "SELECT matter_id, event_type, cues, facets FROM perception.priming ORDER BY event_type"
    ).fetchall()
    assert [(r[0], r[1], r[2]) for r in primed] == [
        (matter, "delivery_slot_set", ["item.name", "carrier.name"]),
        (matter, "shipped", ["order.order_number", "seller.name"]),
    ]
    assert primed[0][3] == [item[0]] and primed[1][3] == []  # no order or seller is bound yet
    # a field map's record is no extraction call: nothing is primed for it
    before = len(primed)
    record(conn, blobs, courier("1", "in_transit", "2026-11-14T10:00:00Z"))
    assert len(conn.execute("SELECT 1 FROM perception.priming").fetchall()) == before


def test_the_search_names_what_each_matter_awaits(conn: psycopg.Connection, blobs: BlobStore) -> None:
    matter = ordered(conn, blobs)
    query = candmod.Query(at=datetime(2026, 11, 14, 10, tzinfo=UTC), sense="api.courier",
                          windows=candmod.windows(TYPES, "api.courier"))  # fmt: skip
    found = {f.node: f for f in candmod.find(conn, query)}
    assert found[matter].expected == ("shipped",) and "expectation" in found[matter].routes
    early = candmod.Query(at=datetime(2026, 11, 12, 9, tzinfo=UTC), sense="api.courier")
    assert all(f.expected == () == f.late for f in candmod.find(conn, early))  # before the window opens
    assert found[matter].late == ()
    # at the window's end (17 Nov, 08:00) the wait is late, not current: the binder's tie, never a join
    after = replace(query, at=datetime(2026, 11, 17, 8, tzinfo=UTC))
    late = {f.node: f for f in candmod.find(conn, after)}[matter]
    assert (late.expected, late.late) == ((), ("shipped",))


def test_two_purchases_awaiting_the_same_shipment_join_neither(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    first = ordered(conn, blobs, "<o1@lumen-oak.example>")
    second = ordered(conn, blobs, "<o9@lumen-oak.example>")
    fp = record(conn, blobs, courier("1", "in_transit", "2026-11-14T10:00:00Z"))
    assert fp.joined is None
    assert events_of(conn, first) == events_of(conn, second) == ["event.order_placed"]
    assert matters(conn).count("matter.purchase") == 3  # the record opened its own, as before


def test_a_calendar_row_naming_the_item_is_the_purchase_s_delivery_slot(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = ordered(conn, blobs)
    first = calendar_row("Delivery: Arco desk lamp, brass", "2026-11-13T09:00:00Z", "2026-11-16T09:00:00")
    assert record(conn, blobs, first).joined == "purchase"
    moved = calendar_row(
        "Delivery: Arco desk lamp, brass",
        "2026-11-14T16:20:00Z",
        "2026-11-17T14:00:00",
        supersedes=first["id"],
    )
    assert record(conn, blobs, moved).joined == "purchase"
    assert matters(conn) == ["matter.purchase"]
    assert events_of(conn, matter) == [
        "event.order_placed",
        "event.delivery_slot_set",
        "event.delivery_slot_moved",
    ]
    assert ("expect.2", "delivery_slot_set", "met") in rows(conn, matter)
    # the slot is evidence of the purchase, never a step: the state stays
    head = conn.execute("SELECT state FROM perception.matter_head WHERE matter_id = %s", (matter,)).fetchone()
    assert head is not None and head[0] == "ordered"
    # the slot joined by association: no role edge from the record
    roles = conn.execute(
        "SELECT label FROM perception.edge WHERE from_id = %s AND type = 'role' AND upper_inf(sys)", (matter,)
    ).fetchall()
    assert roles == [("item",)]


def unnamed_order(conn: psycopg.Connection, blobs: BlobStore, *, anchored: bool) -> UUID:
    """The shop's order mail opens a purchase and names its item in its words only (no product, no name
    facet); with `anchored`, the user's own mail to the shop then joins it: the shop is its anchored party."""
    from tests.test_perception_party_address import anchors_the_shop

    obs = mail("<o1@lumen-oak.example>", ORDER, when=ORDERED_AT, sender="orders@lumen-oak.example")
    matter = run(conn, blobs, obs, order_plan(obs)[:3])["n1"]
    if anchored:
        anchors_the_shop(conn, blobs, matter)
    return matter


def test_a_calendar_row_whose_title_the_anchored_shop_s_mail_states_is_the_delivery_slot(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """Class A (QUALITY-AUDIT 63): the row names the item, which no role entity holds as a name; the
    purchase's own mail, from its anchored seller, states most of the title as one run. The row is that
    purchase's delivery slot, not an appointment that would await a visit."""
    matter = unnamed_order(conn, blobs, anchored=True)
    row = calendar_row("Delivery: Arco desk lamp, brass", "2026-11-13T09:00:00Z", "2026-11-16T09:00:00")
    assert record(conn, blobs, row).joined == "purchase"
    assert matters(conn) == ["matter.purchase"]
    assert events_of(conn, matter)[-1] == "event.delivery_slot_set"


def test_a_title_only_an_unanchored_sender_s_mail_states_opens_an_appointment_as_before(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    unnamed_order(conn, blobs, anchored=False)
    row = calendar_row("Delivery: Arco desk lamp, brass", "2026-11-13T09:00:00Z", "2026-11-16T09:00:00")
    assert record(conn, blobs, row).joined is None
    assert matters(conn) == ["matter.appointment", "matter.purchase"]


def test_a_title_that_shares_one_word_with_the_shop_s_mail_opens_an_appointment(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    unnamed_order(conn, blobs, anchored=True)
    row = calendar_row("Dinner with Anna, brass band after", "2026-11-13T09:00:00Z", "2026-11-16T19:00:00")
    assert record(conn, blobs, row).joined is None
    assert matters(conn) == ["matter.appointment", "matter.purchase"]


SALE_TRACKING = "ZX-7731-204"  # the courier helper's tracking number


def sale_with_label(
    conn: psycopg.Connection, blobs: BlobStore, label_text: str, *, own: bool = False
) -> UUID:
    """A marketplace sale opened by its order mail, then the marketplace's label mail (a held label step);
    with `own`, the label step is the user's own sent mail to the buyer instead (`owner_proven`)."""
    from tests.test_perception_party_address import mail as party_mail
    from tests.test_perception_party_address import the_user

    sold = mail("<s1@swapshelf.example>", "Your item sold: order SW-30417.", when="2026-11-12T08:00:00Z")
    made = run(conn, blobs, sold, [
        step("n1", "graph.create_node", type="matter.sale", evidence=[{"segment": "s1", "slot": "kind"}]),
        step("n2", "graph.create_node", type="event.order_placed", evidence=[{"segment": "s1"}],
             attrs={"relation": "opens"}),
        step("n3", "graph.create_edge", **{"from": "$n2", "to": "$n1", "type": "part_of",
                                           "evidence": [{"segment": "s1"}]}),
    ])  # fmt: skip
    sale = made["n1"]
    if own:
        the_user(conn, blobs)
        label = party_mail(
            "<s2@mail.example>", "luca@mail.example", [label_text], "2026-11-12T15:30:00Z",
            sent_to=["daniel.ward@buyer.example"],
        )  # fmt: skip
    else:
        label = mail("<s2@swapshelf.example>", label_text, when="2026-11-12T15:30:00Z")
    run(conn, blobs, label, [
        step("n1", "graph.create_node", type="event.label_created", evidence=[{"segment": "s1"}],
             attrs={"relation": "advances"}),
        step("n2", "graph.create_edge", **{"from": "$n1", "to": str(sale), "type": "part_of",
                                           "evidence": [{"segment": "s1"}]}),
    ], cards=[Card(str(sale), "matter.sale")])  # fmt: skip
    return sale


def test_a_courier_record_joins_the_sale_whose_own_mail_states_its_tracking_number(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """W8-2 (cause a), as A1's W8-3 ruling 1 narrows it: the user's own mail of a sale states the parcel's
    tracking number; the courier's record of that parcel joins the sale that awaits its shipment
    (`party = "key"`), by association (no role edge), instead of opening a purchase of its own."""
    sale = sale_with_label(
        conn, blobs, f"I have shipped order SW-30417 with tracking number {SALE_TRACKING}.", own=True
    )
    shipped = courier("1", "in_transit", "2026-11-13T10:00:00Z")
    fp = record(conn, blobs, shipped)
    assert fp.joined == "sale" and fp.joined_any is not None and fp.joined_any[0] == str(sale)
    assert matters(conn) == ["matter.sale"]
    assert events_of(conn, sale)[-1] == "event.shipped"
    assert ("expect.4", "shipped", "met") in rows(conn, sale)
    roles = conn.execute(
        "SELECT count(*) FROM perception.edge WHERE from_id = %s AND type = 'role' AND upper_inf(sys)",
        (sale,),
    ).fetchone()
    assert roles == (0,)
    # its later status follows it there (the record's chain); the association is recorded, so the two
    # revisions prove they belong to each other, never that they belong to the sale (ruling 2): hypotheses
    later = courier("2", "delivered", "2026-11-15T10:00:00Z", supersedes=shipped["id"])
    assert record(conn, blobs, later).joined is None
    assert events_of(conn, sale)[-1] == "event.delivered" and matters(conn) == ["matter.sale"]
    joined = conn.execute(
        "SELECT count(*) FROM perception.binding WHERE matter_id = %s AND outcome = 'joined'", (sale,)
    ).fetchone()
    assert joined == (1,)
    grades = conn.execute(
        "SELECT DISTINCT e.grade FROM perception.edge e JOIN perception.node n ON n.id = e.from_id "
        "WHERE e.to_id = %s AND e.type = 'part_of' AND upper_inf(e.sys) AND n.type IN "
        "('event.shipped', 'event.delivered')",
        (sale,),
    ).fetchall()
    assert grades == [("hypothesis",)]


def test_a_tracking_number_only_an_unanchored_sender_states_joins_nothing(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """A1's W8-3 ruling 1: a `party = "key"` join needs a stating mail from an anchored author of the matter
    or the user's own. A marketplace the user never wrote to (no anchor, no mail of the user's) states the
    real tracking number: anyone can write it into a mail (a forged sale stealing a real parcel's records),
    so the record stays out of the sale and fails closed, opening its own purchase as before."""
    sale = sale_with_label(
        conn, blobs, f"The prepaid label for order SW-30417 is ready. Tracking number: {SALE_TRACKING}."
    )
    fp = record(conn, blobs, courier("1", "in_transit", "2026-11-13T10:00:00Z"))
    assert fp.joined is None and fp.joined_any is None
    assert events_of(conn, sale) == ["event.order_placed", "event.label_created"]
    assert matters(conn) == ["matter.purchase", "matter.sale"]
    assert not conn.execute("SELECT 1 FROM perception.binding WHERE outcome = 'joined'").fetchone()


def test_a_sale_whose_mail_names_no_tracking_number_is_never_joined(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """Never by words or by waiting alone: a sale that awaits a shipment but whose own mail states another
    parcel's number (or none) is not the record's; the record opens its purchase, as before."""
    sale = sale_with_label(
        conn, blobs, "The prepaid label for order SW-30417 is ready. Tracking: ZX-0000-001."
    )
    fp = record(conn, blobs, courier("1", "in_transit", "2026-11-13T10:00:00Z"))
    assert fp.joined is None
    assert matters(conn) == ["matter.purchase", "matter.sale"]
    assert events_of(conn, sale) == ["event.order_placed", "event.label_created"]


BOOKING = "Your physio session with Harbour Physio is booked for Thu 12 Nov, 10:30."


def booked(conn: psycopg.Connection, blobs: BlobStore, subject: str) -> UUID:
    """A booking mail opens an appointment whose venue (an organization with a name) is bound by a role."""
    obs = mail(subject, BOOKING, when="2026-11-06T10:00:00Z")
    name = {**words_of(BOOKING, "s1", "Harbour Physio"), "slot": "name"}
    made = run(conn, blobs, obs, [
        step("n1", "graph.create_node", type="matter.appointment",
             evidence=[{"segment": "s1", "slot": "kind"}]),
        step("n2", "graph.create_node", type="event.appointment", evidence=[{"segment": "s1"}],
             attrs={"relation": "opens"}),
        step("n3", "graph.create_edge", **{"from": "$n2", "to": "$n1", "type": "part_of",
                                           "evidence": [{"segment": "s1"}]}),
        step("n4", "graph.create_node", type="org", evidence=[{"segment": "s1"}],
             facets=[{"name": "name", "value": name}]),
        step("n5", "graph.create_edge", **{"from": "$n1", "to": "$n4", "type": "role", "label": "venue",
                                           "evidence": [{"segment": "s1"}]}),
    ])  # fmt: skip
    return made["n1"]


def test_identical_bookings_take_one_calendar_row_each(conn: psycopg.Connection, blobs: BlobStore) -> None:
    """W8-2 (cause b): two bookings structure cannot tell apart (the same venue, the same time: one booking
    seen twice), and two calendar rows naming the venue. Each row joins one of them (the first in the search's
    order that holds no row of the calendar yet) instead of opening an appointment of its own that would await
    a visit nobody reports there."""
    first = booked(conn, blobs, "<b1@harbour-physio.example>")
    second = booked(conn, blobs, "<b2@harbour-physio.example>")
    title = "physio session - Harbour Physio"
    a = record(conn, blobs, calendar_row(title, "2026-11-06T10:01:00Z", "2026-11-12T10:30:00", uid="r1@cal"))
    b = record(conn, blobs, calendar_row(title, "2026-11-06T10:01:00Z", "2026-11-12T10:30:00", uid="r2@cal"))
    assert (a.joined, b.joined) == ("appointment", "appointment")
    assert matters(conn) == ["matter.appointment", "matter.appointment"]
    assert sorted([events_of(conn, first), events_of(conn, second)]) == [
        ["event.appointment", "event.appointment"],
        ["event.appointment", "event.appointment"],
    ]


def test_a_calendar_row_naming_no_party_opens_an_appointment(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    ordered(conn, blobs)
    fp = record(
        conn, blobs, calendar_row("Dentist", "2026-11-13T09:00:00Z", "2026-11-20T10:30:00", uid="d@cal")
    )
    assert fp.joined is None
    assert matters(conn) == ["matter.appointment", "matter.purchase"]


def test_a_join_must_be_awaited_by_its_kind(tmp_path: Path) -> None:
    root = tmp_path / "fieldmaps"
    shutil.copytree(fieldmap.FIELDMAP_DIR, root)
    path = root / "calendar.toml"
    text = path.read_text(encoding="utf-8")
    at = text.index("joins = [")
    path.write_text(
        text[:at] + 'joins = [ { kind = "refund", party = "any" }, { kind = "nothing", party = "any" } ]\n',
        encoding="utf-8",
    )
    with pytest.raises(fieldmap.FieldMapError) as error:
        fieldmap.load(TYPES, CATALOG.senses, root)
    assert [(p.path, p.code) for p in error.value.problems] == [
        ("joins.0", "join_not_expected"),
        ("joins.1.kind", "unknown_matter"),
    ]


def test_a_held_step_ends_the_wait_only_once_answered() -> None:
    """W7-1 (A1): a sale is sold and awaits its label; the buyer's mail cancels it (outside text alone: held,
    the state stays). Held, the cancellation keeps the label awaited (its alarm may stand: a lure stating the
    real key never silences one); once the user answered it and its author is an anchored party
    (`replay.ended`), the label is no longer awaited, left by the cancellation."""
    sale = TYPES.matters["sale"]
    sold = event("order_placed", 0, "confirmed")
    cancel = event("cancelled", 5, "confirmed", support(obs=40))
    done = replay.replay(sale, [sold, cancel])
    assert done.records[1].reasons[0] == "outside_only" and done.state == "sold"
    kinds = {sold.event_id: "order_placed", cancel.event_id: "cancelled"}
    held = expectation.derive(M, sale, done.records, kinds)
    assert ("label_created", "open", None) in {(x.event_type, x.state, x.left_by) for x in held}
    over = expectation.derive(M, sale, done.records, kinds, None, frozenset({cancel.event_id}))
    assert ("label_created", "cancelled", cancel.event_id) in {
        (x.event_type, x.state, x.left_by) for x in over
    }
    # what ends a wait: an answered step, and for outside text an anchored author too (pure part)
    owner = support("owner", added_by="owner", trust="owner_proven", author="owner", outside=False)
    assert not replay.answered(cancel) and replay.answered(
        replace(cancel, supports=(*cancel.supports, owner))
    )


def test_outside_text_from_an_unanchored_author_meets_nothing() -> None:
    """W7-1 (A1): a mail stating the real key claims the shipment came; it rests on outside text alone and
    its author is no anchored party (`replay.waits`): the shipment is still awaited, so its alarm may stand.
    The same event from an anchored party meets it."""
    order = event("order_placed", 0, "confirmed")
    claim = event("shipped", 30, "corroborated", support(obs=40))
    done = replay.replay(PURCHASE, [order, claim])
    assert replay.outside_only(claim)
    kinds = {order.event_id: "order_placed", claim.event_id: "shipped"}
    silent = expectation.derive(
        M, PURCHASE, done.records, kinds, None, frozenset(), frozenset({claim.event_id})
    )
    assert ("expect.0", "shipped", "open") in by_line(list(silent))
    heard = expectation.derive(M, PURCHASE, done.records, kinds, None, frozenset(), frozenset())
    assert ("expect.0", "shipped", "met") in by_line(list(heard))
