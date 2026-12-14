"""0.1.19, D-188: perception on past mail, and the open list.

(a) a refund he asked for by mail, the seller asks for information, then approves: granted, waiting for the
money, and never a request he would owe himself; (b) parcels: shipped, at a pickup point, collected closes it,
one never collected past its deadline is a maybe-late line; (c) the one read of the past days: it states the
count and its own cap, stops at the cap and reports the count, never sends pisa's own sent mail or a
"never from this sender" mail to a model, runs oldest first, and a second one in the same opt-in is refused;
(d) the list tool returns only his matters, and none when perception is off. Synthetic mail only."""

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest

from pisa.brain.tool_catalog import LINE_MAX, line
from pisa.domain.errors import PisaError
from pisa.domain.tools import REGISTRY
from pisa.infra import ledger
from pisa.perception import calibrator, live
from pisa.perception.live import cards, extract, item, state
from pisa.perception.store import expectation, overdue, questions, replay
from pisa.perception.store.blobs import BlobStore
from pisa.perception.tools.prompt import Card
from pisa.services import perception_live
from tests.perception_examples import FAKE_ROOT_SECRET
from tests.test_perception_copass import TYPES, run, step, words_of
from tests.test_perception_expectations import fresh_store, ordered
from tests.test_perception_live import (  # noqa: F401  (the fixtures and helpers of the live loop's tests)
    ME,
    SHOP,
    T0,
    Model,
    both,
    close_loops,
    counts,
    facade,
    on,
    runs,
    synced,
    tick,
)
from tests.test_perception_live_cards import by_kind, release, say
from tests.test_perception_owner_open import chat
from tests.test_perception_replay import PURCHASE, REFUND, event, own_words, support

ZONE = "Europe/Rome"
LABELS = questions.load_labels()
CONFIG = questions.load_config()
TABLE = calibrator.Table()


@pytest.fixture
def lconn(test_database_url: str) -> Iterator[psycopg.Connection]:
    """The database of the live loop's tests: the core schema and the perception store."""
    with both(test_database_url, "_openlist_live") as c:
        yield c


@pytest.fixture(scope="module")
def ldeps(tmp_path_factory: pytest.TempPathFactory) -> live.Deps:
    root = tmp_path_factory.mktemp("openlist") / "blobs"
    return live.build(blob_root=root, secrets_key=FAKE_ROOT_SECRET, rule="strict", profile="full")


# -- (a) the refund --------------------------------------------------------------------------------


def test_a_refund_he_asked_by_mail_is_granted_and_waits_for_the_money() -> None:
    his_mail = support(author="owner", trust="owner_proven", outside=False, sense="mail", obs=1)
    asked = event("refund_requested", 0, "confirmed", his_mail)
    wants = event("request_to_owner", 1, "corroborated", support(obs=2), party=True)
    thread = support("structure", added_by="code", obs=3)
    approved = event(
        "refund_granted", 2, "confirmed", support(obs=3), thread, partners=(None, "owner_likely")
    )
    done = replay.replay(REFUND, [asked, wants, approved])
    assert [(r.reasons[0], r.to_state) for r in done.records] == [
        ("applied", "asked"),
        ("applied", "info_requested"),
        ("applied", "granted"),
    ]
    # granted is not the end: the money has not come, the seller owes it
    assert (done.state, done.status, done.who_owes) == ("granted", "open", "seller")
    paid = event("payment_booked", 3, "confirmed", support(obs=4), thread, partners=(None, "owner_likely"))
    assert (replay.replay(REFUND, [asked, wants, approved, paid]).state) == "paid"
    assert replay.replay(REFUND, [asked, wants, approved, paid]).status == "closed"


def test_the_shops_issued_refund_stays_granted_and_open_and_only_a_bank_notice_pays_it() -> None:
    """The seller's "we have issued your refund" leaves it granted and waiting on the seller; only the bank's
    "Incoming credit" closes it as paid. The reader's prompt says so in the two kinds' guidelines."""
    from pisa.catalog import load
    from pisa.perception.tools import prompt

    system = prompt.render(load().graph).system
    assert (
        "- refund_granted (accept, by the other side): The shop says the refund is approved, issued or sent. "
        "A refund it will examine later is `acknowledged`. The money reaching the account is a payment, not "
        "this kind.\n    es: Hemos aprobado el reembolso de 24 €.\n"
        "    fr: Le remboursement a été effectué sur votre carte.\n"
    ) in system
    assert (
        "- payment_booked (report_done, by anyone): Only a bank or card notice of the money coming in, or "
        "the user's own word that it came. The shop saying it issued or sent the money is `refund_granted`, "
        "not this kind.\n    en: Incoming credit: 24.00 EUR, refund from the shop.\n"
    ) in system
    his_mail = support(author="owner", trust="owner_proven", outside=False, sense="mail", obs=1)
    asked = event("refund_requested", 0, "confirmed", his_mail)
    thread = support("structure", added_by="code", obs=3)
    issued = event("refund_granted", 1, "confirmed", support(obs=3), thread, partners=(None, "owner_likely"))
    done = replay.replay(REFUND, [asked, issued])
    assert (done.state, done.status, done.who_owes) == ("granted", "open", "seller")
    notice = event("payment_booked", 2, "confirmed", support(obs=4), thread, partners=(None, "owner_likely"))
    paid = replay.replay(REFUND, [asked, issued, notice])
    assert (paid.state, paid.status) == ("paid", "closed")


def test_his_own_words_never_make_a_request_he_would_have_to_answer_himself() -> None:
    his_mail = support(author="owner", trust="owner_proven", outside=False, sense="mail", obs=1)
    asked = event("refund_requested", 0, "confirmed", his_mail)
    # his own sent mail read as a request to the owner: the rule is the other side's, so it moves nothing
    self_request = event("request_to_owner", 1, "confirmed", own_words(2))
    done = replay.replay(REFUND, [asked, self_request])
    assert [(r.reasons[0], r.to_state) for r in done.records] == [
        ("applied", "asked"),
        ("unexpected", "asked"),
    ]
    assert (done.state, done.who_owes) == ("asked", "seller")


# -- (b) the parcels -------------------------------------------------------------------------------


@pytest.fixture
def store(test_database_url: str) -> Iterator[psycopg.Connection]:
    with fresh_store(test_database_url, "_openlist") as c:
        yield c


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)


def head(lconn: psycopg.Connection, matter: UUID) -> tuple[str, str]:
    row = lconn.execute(
        "SELECT state, status FROM perception.matter_head WHERE matter_id = %s", (matter,)
    ).fetchone()
    assert row is not None
    return row[0], row[1]


def test_a_parcel_at_a_pickup_point_stays_open_until_it_is_collected() -> None:
    shipped = [event("order_placed", 0), event("shipped", 1)]
    waiting = replay.replay(PURCHASE, [*shipped, event("at_pickup_point", 2)])
    # delivered to a pickup point is not collected: still open, and it waits on the owner (no role owes it)
    assert (waiting.state, waiting.status, waiting.who_owes) == ("at_pickup_point", "open", None)
    collected = replay.replay(
        PURCHASE, [*shipped, event("at_pickup_point", 2), event("collected", 3, "confirmed")]
    )
    assert (collected.state, collected.status) == ("delivered", "closed")
    # the carrier's own `delivered` (it says so once collected) closes it too
    after = replay.replay(
        PURCHASE, [*shipped, event("at_pickup_point", 2), event("delivered", 3, "confirmed")]
    )
    assert (after.state, after.status) == ("delivered", "closed")
    # and "delivered" no longer reads a pickup point's notice: that is its own kind
    assert [r.to_state for r in replay.replay(PURCHASE, [event("at_pickup_point", 0)]).records] == [
        "at_pickup_point"
    ]


AT_THE_POINT = "The Arco lamp from Lumen Oak is waiting at the pickup point, order LO-48455."


def at_the_point(conn: psycopg.Connection, blobs: BlobStore) -> UUID:
    """A purchase he reports in his own words as waiting at a pickup point (14 Nov), the shop its seller."""
    obs = chat("t1", AT_THE_POINT, "2026-11-14T09:00:00Z")
    name = {**words_of(AT_THE_POINT, "s1", "Lumen Oak"), "slot": "name"}
    made = run(
        conn, blobs, obs,
        [
            step("n1", "graph.create_node", type="matter.purchase",
                 evidence=[{"segment": "s1", "slot": "kind"}]),
            step("n2", "graph.create_node", type="event.at_pickup_point", evidence=[{"segment": "s1"}],
                 attrs={"relation": "opens"}),
            step("n3", "graph.create_edge", **{"from": "$n2", "to": "$n1", "type": "part_of",
                                               "evidence": [{"segment": "s1"}]}),
            step("n4", "graph.create_node", type="org", evidence=[{"segment": "s1"}],
                 facets=[{"name": "name", "value": name}]),
            step("n5", "graph.create_edge", **{"from": "$n1", "to": "$n4", "type": "role", "label": "seller",
                                               "evidence": [{"segment": "s1"}]}),
        ],
    )  # fmt: skip
    return made["n1"]


def test_a_parcel_never_collected_past_its_deadline_is_a_maybe_late_line(
    store: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = at_the_point(store, blobs)
    assert head(store, matter) == ("at_pickup_point", "open")
    waits = [x for x in expectation.stored(store, [matter]) if x.event_type == "collected|delivered"]
    assert [(x.state, x.on_miss, x.from_role) for x in waits] == [("open", "ask", "owner")]
    assert waits[0].end == datetime(2026, 11, 21, 9, tzinfo=UTC)  # entered 14 Nov 09:00, a week later
    now = datetime(2026, 11, 25, 12, tzinfo=UTC)
    with store.transaction():
        raised = overdue.check(store, now, TYPES, ZONE).raised
    assert len(raised) == 1
    late = cards.maybe_late(store, now, "en", labels=LABELS, types=TYPES, zone=ZONE)["items"]
    assert [(x["event"], x["matter"]["kind"]) for x in late] == [("collected", "purchase")]


# -- (c) the past days -----------------------------------------------------------------------------


def old(lconn: psycopg.Connection) -> None:
    """The store holds mail from before the opt-in: two shops' mail, his own sent mail, pisa's own sent mail,
    a sender he said never, and one mail older than the window."""
    synced(lconn, "b1", sent=T0 - timedelta(days=5), fetched=T0 - timedelta(days=5))
    synced(
        lconn, "b2", sender=ME, labels=("SENT",), subject="Refund?", body="I want a refund for order 12345.",
        sent=T0 - timedelta(days=4), fetched=T0 - timedelta(days=4),
    )  # fmt: skip
    synced(
        lconn, "b3", sender=ME, labels=("SENT",), body="Sent by pisa for him.",
        sent=T0 - timedelta(days=3, hours=6),
        fetched=T0 - timedelta(days=3),
    )  # fmt: skip
    lconn.execute("INSERT INTO pisa_sent_mail (gmail_message_id, sent_at) VALUES ('b3', %s)", (T0,))
    synced(lconn, "b4", sender="never@lumen-oak.example", sent=T0 - timedelta(days=2), fetched=T0)
    lconn.execute(
        "INSERT INTO profile_claims (id, kind, statement, subject_key, provenance, state, hard, created_at, "
        "updated_at) VALUES (gen_random_uuid(), 'source', 'x', 'email_sender:never@lumen-oak.example', "
        "'said', 'active', true, now(), now())"
    )
    synced(lconn, "b5", sent=T0 - timedelta(days=1), fetched=T0 - timedelta(days=1))
    synced(lconn, "b6", sent=T0 - timedelta(days=8), fetched=T0 - timedelta(days=8))
    synced(lconn, "b7", sent=T0 - timedelta(days=3), fetched=T0 - timedelta(days=3))


class AtTheCap(Model):
    """A reader that goes over the past-days read's cap on its third call, as the ledger refuses it."""

    def __init__(self, after: int) -> None:
        super().__init__()
        self.after = after
        self.refs: list[str] = []
        self.flags: list[bool] = []

    async def __call__(self, prepared: item.Prepared) -> Any:
        self.refs.append(prepared.source_ref)
        self.flags.append(prepared.backfill)
        if len(self.refs) > self.after:
            raise item.Paused("budget_exceeded")
        return await super().__call__(prepared)


@runs
async def test_backfill_states_its_count_and_cap_stops_at_the_cap_and_skips_pisa_and_never_senders(
    lconn: psycopg.Connection, ldeps: live.Deps
) -> None:
    on(lconn, T0)
    old(lconn)
    model, clock = AtTheCap(after=2), [T0 + timedelta(minutes=1)]
    loop = facade(lconn, ldeps, model, clock)
    stated = await loop.backfill_preview(7)
    assert stated == {"days": 7, "mails": 4, "cap_eur": "0.04"}  # b1, b2 (his own), b5, b7: not b3, b4, b6
    assert counts(lconn, "SELECT count(*) FROM perception.intake") == [(0,)]  # the preview wrote nothing
    done = await loop.backfill(7)
    assert (done["mails"], done["read"], done["stopped"]) == (4, 2, "cap")
    assert model.refs == ["b1", "b2", "b7"]  # oldest first; his own sent mail is read; the third hit the cap
    assert set(model.flags) == {True}
    assert counts(lconn, "SELECT source_ref, state, code FROM perception.intake ORDER BY sent_at") == [
        ("b1", "done", None),
        ("b2", "done", None),
        ("b3", "skipped", "own_mail"),
        ("b7", "skipped", "backfill_cap"),
        ("b4", "skipped", "never_sender"),
        ("b5", "skipped", "backfill_cap"),
    ]
    shown = await loop.state()
    assert shown.backfill is not None and shown.paused_code is None  # only that read stopped
    assert (shown.backfill.days, shown.backfill.mails, shown.backfill.read, shown.backfill.stopped) == (
        7, 4, 2, "cap",
    )  # fmt: skip
    assert shown.backfill.cap_eur == Decimal("0.04")
    # new mail is read as before: the cap was the read's own
    synced(lconn, "n1", sent=T0 + timedelta(minutes=5), fetched=T0 + timedelta(minutes=5))
    clock[0] = T0 + timedelta(minutes=10)
    model.after = 99
    assert (await loop.tick())["stored"] == 1


@runs
async def test_a_second_past_days_read_in_the_same_opt_in_is_refused_and_a_new_opt_in_may_ask_again(
    lconn: psycopg.Connection, ldeps: live.Deps
) -> None:
    on(lconn, T0)
    old(lconn)
    model, clock = Model(), [T0 + timedelta(minutes=1)]
    loop = facade(lconn, ldeps, model, clock)
    done = await loop.backfill(7)
    assert (done["mails"], done["read"], done["stopped"]) == (4, 4, None) and model.calls == 4
    for again in (loop.backfill(7), loop.backfill_preview(7), loop.backfill(3)):
        with pytest.raises(PisaError) as refused:
            await again
        assert refused.value.code == "validation_failed"
    assert model.calls == 4
    with pytest.raises(PisaError):
        await loop.backfill(0)
    with pytest.raises(PisaError):
        await loop.backfill(31)
    await loop.turn_off()
    with lconn.transaction():
        state.set_on(lconn, T0 + timedelta(hours=1))  # a new opt-in
    clock[0] = T0 + timedelta(hours=1, minutes=1)
    assert (await loop.backfill_preview(7))["days"] == 7


def fetching(lconn: psycopg.Connection, clock: list[datetime], asked: list[int]) -> Any:
    """The sync's window fetch, synthetic: two mails older than the store holds (10 and 12 days), stored as
    the real one stores them (context, skipped by the other intake, fetched now)."""

    async def fetch(days: int) -> int:
        asked.append(days)
        for ref, age in (("f1", 12), ("f2", 10)):
            synced(
                lconn, ref, subject="Order 777 shipped", body="Fetched order 777 text.",
                sent=T0 - timedelta(days=age), fetched=clock[0], status="skipped",
            )  # fmt: skip
        return 2

    return fetch


def progress(lconn: psycopg.Connection) -> tuple[str, int, int | None] | None:
    shown = state.read_state(lconn).backfill
    return None if shown is None else (shown.state, shown.read, shown.total)


@runs
async def test_turning_on_with_the_days_records_the_yes_and_the_worker_fetches_and_reads(
    lconn: psycopg.Connection, ldeps: live.Deps
) -> None:
    """The signed read's step (`start_backfill`, `POST /v1/perception/backfill`) returns at once: no Gmail
    fetch, no read. The worker's tick then fetches
    what the store lacks and reads it, and the progress goes running -> done."""
    old(lconn)
    model, clock, asked = Model(), [T0], []
    seen: list[Any] = []
    model.watch = lambda: seen.append(progress(lconn))
    loop = facade(lconn, ldeps, model, clock)
    loop._fetch = fetching(lconn, clock, asked)  # pyright: ignore[reportPrivateUsage]
    await loop.turn_on()
    shown = await loop.start_backfill(14)
    assert (
        asked == [] and model.calls == 0 and counts(lconn, "SELECT count(*) FROM perception.intake") == [(0,)]
    )
    assert shown.backfill is not None
    assert (shown.backfill.state, shown.backfill.read, shown.backfill.total) == ("running", 0, None)
    clock[0] = T0 + timedelta(minutes=2)
    await loop.tick()
    assert asked == [14] and model.calls == 7  # b1, b2, b5, b6, b7 and the two fetched
    assert {p[0] for p in seen if p} == {"running"} and seen[0] == ("running", 0, 7)
    assert progress(lconn) == ("done", 7, 7)
    with pytest.raises(PisaError):  # the yes was recorded: a second one in this opt-in is refused
        await loop.backfill(14)
    with pytest.raises(PisaError):
        await facade(lconn, ldeps, model, clock).start_backfill(99)


@runs
async def test_a_cap_stop_shows_stopped_at_cap_with_less_read_than_the_total(
    lconn: psycopg.Connection, ldeps: live.Deps
) -> None:
    old(lconn)
    model, clock, asked = AtTheCap(after=2), [T0], []
    loop = facade(lconn, ldeps, model, clock)
    loop._fetch = fetching(lconn, clock, asked)  # pyright: ignore[reportPrivateUsage]
    await loop.turn_on()
    await loop.start_backfill(14)
    clock[0] = T0 + timedelta(minutes=2)
    await loop.tick()
    assert progress(lconn) == ("stopped_at_cap", 2, 7)


# -- fetched mail does not outlive the store's rule (GDPR Art. 5(1)(c), (e)) -------------------------


def stored(lconn: psycopg.Connection) -> set[str]:
    return {r[0] for r in lconn.execute("SELECT id FROM email_messages")}


@runs
async def test_after_a_fourteen_day_read_no_fetched_mail_older_than_seven_days_remains(
    lconn: psycopg.Connection, ldeps: live.Deps
) -> None:
    old(lconn)
    model, clock, asked = Model(), [T0], []
    loop = facade(lconn, ldeps, model, clock)
    loop._fetch = fetching(lconn, clock, asked)  # pyright: ignore[reportPrivateUsage]
    await loop.turn_on()
    await loop.start_backfill(14)
    clock[0] = T0 + timedelta(minutes=2)
    await loop.tick()
    assert {"f1", "f2"} & stored(lconn) == set()  # purged right after their items were read
    assert {"b1", "b2", "b5", "b7"} <= stored(lconn)  # the store's own mail is the normal rule's
    assert counts(lconn, "SELECT count(*) FROM perception.node WHERE type LIKE 'matter.%'")[0][0] >= 1
    assert counts(lconn, "SELECT count(*) FROM perception.observation") == [(7,)]  # what it produced stays
    assert counts(
        lconn, "SELECT source_ref, state FROM perception.intake WHERE source_ref LIKE 'f%' ORDER BY 1"
    ) == [
        ("f1", "done"),
        ("f2", "done"),
    ]


@runs
async def test_a_fetched_mail_that_was_not_read_because_of_the_cap_is_purged_too(
    lconn: psycopg.Connection, ldeps: live.Deps
) -> None:
    old(lconn)
    model, clock, asked = AtTheCap(after=1), [T0], []
    loop = facade(lconn, ldeps, model, clock)
    loop._fetch = fetching(lconn, clock, asked)  # pyright: ignore[reportPrivateUsage]
    await loop.turn_on()
    await loop.start_backfill(14)
    clock[0] = T0 + timedelta(minutes=2)
    await loop.tick()
    assert model.refs[:2] == ["f1", "f2"] and progress(lconn) == ("stopped_at_cap", 1, 7)
    assert {"f1", "f2"} & stored(lconn) == set()  # f1 read, f2 never read: both gone
    assert counts(lconn, "SELECT code FROM perception.intake WHERE source_ref = 'f2'") == [("backfill_cap",)]


@runs
async def test_the_nightly_retention_purges_fetched_mail_a_crash_left_behind(
    lconn: psycopg.Connection, ldeps: live.Deps
) -> None:
    old(lconn)
    model, clock, asked = Model(), [T0], []
    loop = facade(lconn, ldeps, model, clock)
    loop._fetch = fetching(lconn, clock, asked)  # pyright: ignore[reportPrivateUsage]
    await loop.turn_on()
    await loop.start_backfill(14)
    clock[0] = T0 + timedelta(minutes=2)
    await loop.tick()
    await asyncio.to_thread(  # a fetch that outlived its read: stored again, never purged
        synced, lconn, "f3", sent=T0 - timedelta(days=11), fetched=clock[0], status="skipped"
    )
    lconn.execute(
        "INSERT INTO perception.intake (sense, source_ref, sent_at, enqueued_at, state, code, done_at, "
        "backfill) "
        "VALUES ('mail', 'f3', %s, %s, 'skipped', 'backfill_cap', %s, true)",
        (T0 - timedelta(days=11), T0, T0),
    )
    await loop.retention()
    assert "f3" not in stored(lconn)


@runs
async def test_turning_reading_off_mid_read_shows_stopped(
    lconn: psycopg.Connection, ldeps: live.Deps
) -> None:
    old(lconn)
    model, clock, asked = Model(), [T0], []
    loop = facade(lconn, ldeps, model, clock)
    loop._fetch = fetching(lconn, clock, asked)  # pyright: ignore[reportPrivateUsage]
    await loop.turn_on()
    await loop.start_backfill(14)
    clock[0] = T0 + timedelta(minutes=2)

    def off_after_two() -> None:
        if model.calls == 2:
            with lconn.transaction():
                state.set_off(lconn, clock[0])

    model.watch = off_after_two
    await loop.tick()
    shown = progress(lconn)
    assert shown is not None and shown[0] == "stopped" and 0 < shown[1] < 7 and shown[2] == 7


@runs
async def test_the_read_is_refused_while_reading_is_off(lconn: psycopg.Connection, ldeps: live.Deps) -> None:
    old(lconn)
    loop = facade(lconn, ldeps, Model(), [T0])
    with pytest.raises(PisaError) as refused:
        await loop.start_backfill(7)
    assert refused.value.code == "not_found" and progress(lconn) is None


@runs
async def test_stopping_only_the_read_keeps_reading_on_reads_no_further_item_and_purges_the_unread(
    lconn: psycopg.Connection, ldeps: live.Deps
) -> None:
    """`POST /v1/perception/backfill/stop`'s step: the read stops (`stopped`, read < total), reading stays on,
    no item is read after it, the fetched mail it will never read is purged; a second stop is harmless."""
    old(lconn)
    model, clock, asked = Model(), [T0], []
    loop = facade(lconn, ldeps, model, clock)
    loop._fetch = fetching(lconn, clock, asked)  # pyright: ignore[reportPrivateUsage]
    assert (await loop.stop_backfill()).backfill is None  # no read: the state, no error
    await loop.turn_on()
    await loop.start_backfill(14)
    clock[0] = T0 + timedelta(minutes=2)
    calls_at_stop: list[int] = []

    def stop_during_the_second() -> None:  # f1 read; the stop comes while f2's call is awaited
        if model.calls == 2 and not calls_at_stop:
            calls_at_stop.append(model.calls)
            loop._stop_read()  # pyright: ignore[reportPrivateUsage]

    model.watch = stop_during_the_second
    await loop.tick()
    assert model.calls == 2  # no item after the stop
    assert progress(lconn) == ("stopped", 1, 7)
    shown = await loop.state()
    assert shown.enabled is True and shown.backfill is not None and shown.backfill.state == "stopped"
    assert {"f1", "f2"} & stored(lconn) == set()  # f2, fetched and never read, purged
    assert counts(lconn, "SELECT code FROM perception.intake WHERE source_ref = 'f2'") == [
        ("backfill_stopped",)
    ]
    again = await loop.stop_backfill()
    assert again.backfill is not None and (again.backfill.state, again.backfill.read) == ("stopped", 1)
    synced(lconn, "n1", sent=T0 + timedelta(minutes=5), fetched=T0 + timedelta(minutes=5))
    clock[0] = T0 + timedelta(minutes=10)
    assert (await loop.tick())["stored"] == 1  # new mail is read as before


@runs
async def test_a_stop_before_the_worker_counted_starts_no_read(
    lconn: psycopg.Connection, ldeps: live.Deps
) -> None:
    old(lconn)
    model, clock, asked = Model(), [T0], []
    loop = facade(lconn, ldeps, model, clock)
    loop._fetch = fetching(lconn, clock, asked)  # pyright: ignore[reportPrivateUsage]
    await loop.turn_on()
    await loop.start_backfill(14)
    await loop.stop_backfill()
    clock[0] = T0 + timedelta(minutes=2)
    await loop.tick()
    assert asked == [] and model.calls == 0 and progress(lconn) == ("stopped", 0, None)


@runs
async def test_turning_reading_off_before_the_worker_counted_shows_stopped(
    lconn: psycopg.Connection, ldeps: live.Deps
) -> None:
    old(lconn)
    loop = facade(lconn, ldeps, Model(), [T0])
    await loop.turn_on()
    await loop.start_backfill(14)
    await loop.turn_off()
    assert progress(lconn) == ("stopped", 0, None)


@runs
async def test_three_failed_fetches_show_failed_with_a_code_and_no_fourth_try_and_off_on_asks_anew(
    lconn: psycopg.Connection, ldeps: live.Deps
) -> None:
    old(lconn)
    model, clock = Model(), [T0]
    loop = facade(lconn, ldeps, model, clock)
    tries: list[int] = []

    async def broken(days: int) -> int:
        tries.append(days)
        raise RuntimeError("synthetic outage")

    loop._fetch = broken  # pyright: ignore[reportPrivateUsage]
    await loop.turn_on()
    await loop.start_backfill(14)
    for n in range(1, 6):
        clock[0] = T0 + timedelta(minutes=2 * n)
        await loop.tick()
    assert len(tries) == 3  # no fourth attempt
    assert progress(lconn) == ("failed", 0, None)
    assert counts(lconn, "SELECT backfill_stopped FROM perception.live") == [("fetch_failed",)]
    await loop.turn_off()
    clock[0] = T0 + timedelta(hours=1)
    asked: list[int] = []
    loop._fetch = fetching(lconn, clock, asked)  # pyright: ignore[reportPrivateUsage]
    await loop.turn_on()  # a new opt-in: a new read
    await loop.start_backfill(14)
    clock[0] = T0 + timedelta(hours=1, minutes=2)
    await loop.tick()
    assert asked == [14] and progress(lconn) is not None


# -- the preview, for the app (contract 2.12) --------------------------------------------------------


@runs
async def test_the_preview_counts_a_synthetic_store_while_off_and_holds_no_mail_text_in_its_logs(
    lconn: psycopg.Connection, ldeps: live.Deps
) -> None:
    from structlog.testing import capture_logs

    old(lconn)  # perception was never turned on
    model, clock = Model(), [T0 + timedelta(minutes=1)]
    loop = facade(lconn, ldeps, model, clock)
    with capture_logs() as logged:
        stated = await loop.backfill_preview(7)
    assert stated == {"days": 7, "mails": 4, "cap_eur": "0.04"} and model.calls == 0
    assert counts(lconn, "SELECT count(*) FROM perception.intake") == [(0,)]  # read-only
    said = repr(logged).lower()
    assert not any(w in said for w in ("refund", "order 12345", "lumen", "shop@", "me@example"))
    for days in (0, 31):
        with pytest.raises(PisaError) as refused:
            await loop.backfill_preview(days)
        assert refused.value.code == "validation_failed"


@runs
async def test_a_preview_past_the_store_reads_no_mail_before_the_yes_and_counts_from_the_list(
    lconn: psycopg.Connection, ldeps: live.Deps
) -> None:
    """GDPR Art. 5(1)(c), 7: the days beyond the store are counted from the provider's list of ids; no
    message is fetched, nothing is stored and no model is called before the user says yes."""
    old(lconn)
    model, clock, asked, listed = Model(), [T0 + timedelta(minutes=1)], [], []
    loop = facade(lconn, ldeps, model, clock)
    loop._fetch = fetching(lconn, clock, asked)  # pyright: ignore[reportPrivateUsage]

    async def list_ids(days: int) -> list[str]:
        listed.append(days)
        return ["x1", "x2", "x3"]  # the ids the provider lists past the store that pisa lacks

    loop._list_ids = list_ids  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]
    before = stored(lconn)
    stated = await loop.backfill_preview(14)
    assert asked == [] and listed == [14]  # no content fetch
    assert stored(lconn) == before and model.calls == 0  # no row written
    assert counts(lconn, "SELECT count(*) FROM perception.intake") == [(0,)]
    assert stated == {"days": 14, "mails": 5 + 3, "cap_eur": "0.08"}  # the store's 5 and the list's 3
    asked.clear()
    listed.clear()
    await loop.backfill_preview(7)
    assert asked == [] and listed == []  # the store holds 7 days: no list either


def test_the_window_is_read_from_the_store_up_to_what_it_holds_and_fetched_past_it() -> None:
    from pisa.services import google_sync

    assert perception_live.STORE_DAYS == google_sync.FIRST_SYNC_DAYS
    asked: list[int] = []

    async def fetch(days: int) -> int:
        asked.append(days)
        return 0

    loop = perception_live.PerceptionLive(
        "postgresql://unused", owner=None, clock=lambda: T0, deps=lambda: None,  # type: ignore[arg-type]
        reader=Model(), fetch=fetch,
    )  # fmt: skip
    asyncio.run(loop._window_in_store(7))  # pyright: ignore[reportPrivateUsage]
    asyncio.run(loop._window_in_store(14))  # pyright: ignore[reportPrivateUsage]
    assert asked == [14]


def test_the_past_days_calls_are_booked_on_their_own_job_and_leave_the_day_s_cap_alone() -> None:
    assert extract.JOB_BACKFILL == "perception_backfill"
    caps = {c.name: c for c in ledger.BUDGETS["perception"].caps}
    assert caps["perception"].outside_jobs == (extract.JOB_BACKFILL,)
    assert caps["perception owner day"].outside_jobs == ()  # the user's own caps count it


class Thread(Model):
    """A fake reader that follows one refund through three mails: his request opens the matter, the seller's
    next two mails join it (the cards of the item show it)."""

    def __init__(self, events: dict[str, str]) -> None:
        super().__init__()
        self.events = events

    async def __call__(self, prepared: item.Prepared) -> Any:
        self.calls += 1
        kind = self.events[prepared.source_ref]
        seg = {"segment": "s2"}
        if prepared.cards:
            matter = prepared.cards[0].node
            return [
                step("n1", "graph.create_node", type=f"event.{kind}", evidence=[seg],
                     attrs={"relation": "advances"}),
                step("n2", "graph.create_edge", **{"from": "$n1", "to": matter, "type": "part_of",
                                                   "evidence": [seg]}),
            ]  # fmt: skip
        return [
            step("n1", "graph.create_node", type="matter.refund", evidence=[{**seg, "slot": "kind"}]),
            step("n2", "graph.create_node", type=f"event.{kind}", evidence=[seg],
                 attrs={"relation": "opens"}),
            step("n3", "graph.create_edge", **{"from": "$n2", "to": "$n1", "type": "part_of",
                                               "evidence": [seg]}),
        ]  # fmt: skip


@runs
async def test_a_matter_the_read_both_opened_and_closed_is_never_asked_about(
    lconn: psycopg.Connection, ldeps: live.Deps
) -> None:
    on(lconn, T0)
    for n, (ref, sender) in enumerate((("b1", ME), ("b2", SHOP), ("b3", SHOP)), 1):
        synced(
            lconn, ref, sender=sender, labels=("SENT",) if sender == ME else ("INBOX",),
            sent=T0 - timedelta(days=4 - n), fetched=T0 - timedelta(days=4 - n),
        )  # fmt: skip
    model = Thread({"b1": "refund_requested", "b2": "request_to_owner", "b3": "refund_granted"})
    clock = [T0 + timedelta(minutes=1)]
    loop = facade(lconn, ldeps, model, clock)
    assert (await loop.backfill(7))["read"] == 3

    def asked() -> set[str]:
        with lconn.transaction():
            questions.refresh(lconn, TYPES, TABLE, CONFIG)
        return {
            str(a["id"])
            for (about,) in lconn.execute(
                "SELECT about FROM perception.question WHERE state IN ('candidate', 'released')"
            )
            for a in about
            if a["kind"] == "matter"
        }

    matters = {str(r[0]) for r in lconn.execute("SELECT id FROM perception.node WHERE class = 'matter'")}
    assert len(matters) == 1 and asked() == matters  # open, with steps held for his word: he is asked
    assert questions.settled_in_window(lconn) == set()
    lconn.execute("UPDATE perception.matter_head SET status = 'closed'")  # it is over
    assert questions.settled_in_window(lconn) == matters  # every mail it rests on is the read's own
    assert asked() == set()


# -- (d) the open list -----------------------------------------------------------------------------


def test_the_list_holds_his_matters_with_their_party_state_wait_and_never_a_stranger_s(
    store: psycopg.Connection, blobs: BlobStore
) -> None:
    from pisa.perception.live import open_list

    mine = at_the_point(store, blobs)
    stranger = ordered(
        store, blobs, "<z9@elsewhere.example>"
    )  # a model's reading of an unknown sender's mail
    now = datetime(2026, 11, 15, 12, tzinfo=UTC)
    listed = open_list.read(store, now, "en", labels=LABELS, types=TYPES, zone=ZONE)
    assert [i["kind"] for i in listed["items"]] == ["purchase"] and len(listed["items"]) == 1
    (one,) = listed["items"]
    assert (one["party"], one["state"], one["open"], one["closed_on"]) == (
        "Lumen Oak",
        "at_pickup_point",
        True,
        None,
    )
    assert one["waits_for"] == {
        "event": "collected",
        "label": "Collected",
        "by": "you",
        "due_on": "2026-11-21",
    }
    assert one["sources"] == []  # said in chat: no mail to open
    assert mine != stranger and head(store, stranger) == ("ordered", "open")  # it exists, and is not listed
    said = open_list.lines(listed)
    assert "Lumen Oak" in said and "Collected" in said and "by 2026-11-21" in said


def test_a_closed_matter_stays_listed_for_seven_days_and_then_goes(
    store: psycopg.Connection, blobs: BlobStore
) -> None:
    from pisa.perception.live import open_list

    matter = at_the_point(store, blobs)
    said = "I collected the Arco lamp at the pickup point."
    collected = chat("t2", said, "2026-11-16T09:00:00Z")
    run(
        store, blobs, collected,
        [
            step("n1", "graph.create_node", type="event.collected", evidence=[{"segment": "s1"}],
                 attrs={"relation": "advances"}),
            step("n2", "graph.create_edge", **{"from": "$n1", "to": str(matter), "type": "part_of",
                                               "evidence": [{"segment": "s1"}]}),
        ],
        cards=[Card(str(matter), "matter.purchase", state="at_pickup_point")],
    )  # fmt: skip
    assert head(store, matter) == ("at_pickup_point", "open")  # a closing step waits for his yes
    qid = by_kind(store, release(store), "confirm_step")
    say(store, blobs, qid, "yes")
    assert head(store, matter) == ("delivered", "closed")
    kept = open_list.read(
        store, datetime(2026, 11, 23, tzinfo=UTC), "en", labels=LABELS, types=TYPES, zone=ZONE
    )
    assert [(i["state"], i["open"], i["closed_on"], i["waits_for"]) for i in kept["items"]] == [
        ("delivered", False, "2026-11-16", None)
    ]
    gone = open_list.read(
        store, datetime(2026, 11, 30, tzinfo=UTC), "en", labels=LABELS, types=TYPES, zone=ZONE
    )
    assert gone["items"] == []


@runs
async def test_the_list_is_empty_while_perception_is_off_and_holds_his_matters_once_it_is_on(
    lconn: psycopg.Connection, ldeps: live.Deps, tmp_path: Path
) -> None:
    at_the_point(lconn, BlobStore(tmp_path / "b", FAKE_ROOT_SECRET))
    model, clock = Model(), [datetime(2026, 11, 15, 12, tzinfo=UTC)]
    loop = facade(lconn, ldeps, model, clock)
    assert (await loop.open_matters("en"))["items"] == []  # never turned on
    on(lconn, T0)
    assert [i["party"] for i in (await loop.open_matters("en"))["items"]] == ["Lumen Oak"]
    await loop.turn_off()
    assert (await loop.open_matters("en"))["items"] == []
    assert model.calls == 0


def test_the_list_is_a_deferred_read_with_a_catalog_line_of_at_most_sixty_characters() -> None:
    tool = REGISTRY["open_matters"]
    assert (tool.effect, tool.tier, tool.when, tool.outside) == (
        "read",
        "deferred",
        "has_rows:perception_on",
        "email",
    )
    from pydantic_ai import Agent
    from pydantic_ai.models.test import TestModel

    from pisa.brain.perception_tools import add_perception_tools

    agent: Agent[None, str] = Agent(TestModel())
    add_perception_tools(agent, object(), lambda: "en")
    described = agent._function_toolset.tools["open_matters"].description  # pyright: ignore[reportPrivateUsage]
    said = line("open_matters", described or "")
    assert said.startswith("open_matters: What is still open") and len(said) <= LINE_MAX


# -- the host: `pisa perception backfill --days N` --------------------------------------------------------


class Host:
    """A loop that states what the read would do and says what it did."""

    def __init__(self, mails: int = 4) -> None:
        self.mails = mails
        self.read: list[int] = []

    async def backfill_preview(self, days: int) -> dict[str, Any]:
        return {"days": days, "mails": self.mails, "cap_eur": str(Decimal("0.01") * self.mails)}

    async def backfill(self, days: int) -> dict[str, Any]:
        self.read.append(days)
        return {"days": days, "mails": self.mails, "read": self.mails - 1, "stopped": "cap"}


def test_the_host_states_the_count_and_the_cap_then_asks_and_reads_only_on_a_yes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pisa import cli_perception

    asked: list[str] = []

    def answer(said: str) -> Any:
        def reply(prompt: str) -> str:
            asked.append(prompt)
            return said

        return reply

    host = Host()
    monkeypatch.setattr("builtins.input", answer("n"))
    no = asyncio.run(cli_perception._backfill(host, 14, False))  # pyright: ignore[reportPrivateUsage]
    assert no[:3] == ["days: 14", "mails: 4", "cap_eur: 0.04"] and no[-1] == "stopped: declined"
    assert host.read == [] and len(asked) == 1 and "4 mails" in asked[0] and "0.04" in asked[0]
    monkeypatch.setattr("builtins.input", answer("y"))
    yes = asyncio.run(cli_perception._backfill(host, 14, False))  # pyright: ignore[reportPrivateUsage]
    assert yes[-2:] == ["read: 3", "stopped: cap"] and host.read == [14]
    monkeypatch.setattr("builtins.input", answer("n"))
    sure = asyncio.run(cli_perception._backfill(host, 3, True))  # pyright: ignore[reportPrivateUsage]
    assert sure[-2:] == ["read: 3", "stopped: cap"] and host.read == [14, 3] and len(asked) == 2
    nothing = asyncio.run(cli_perception._backfill(Host(0), 7, False))  # pyright: ignore[reportPrivateUsage]
    assert nothing[-1] == "read: 0" and len(asked) == 2  # no mail: nothing to ask about


def test_backfill_is_an_egress_act_and_a_command_of_the_host() -> None:
    from pisa import cli_perception

    assert cli_perception.CLASS["backfill"] == "egress"
    parsed = __import__("argparse").ArgumentParser()
    cli_perception.add_perception_parser(parsed.add_subparsers(), lambda *_: 0)
    got = parsed.parse_args(["perception", "backfill", "--days", "14", "--yes"])
    assert (got.perception_command, got.days, got.yes) == ("backfill", 14, True)
    with pytest.raises(SystemExit):
        parsed.parse_args(["perception", "backfill", "--days", "31"])
