"""F4 live (0.1.16 R3): an item the model could not read after the loop's three tries is stored as an
observation with an empty plan and the `perception.unread` mark (the sim marks it the same way), so the
replay holds a later opening step of its thread. Same retention and erase as every observation of its mail.
Synthetic mail (example.* hosts); the model is a fake."""

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from pisa.perception import live
from pisa.perception.live import PlanInvalid, item, queue
from pisa.perception.store import expire
from tests.perception_examples import FAKE_ROOT_SECRET
from tests.test_perception_copass import opens
from tests.test_perception_erase_race import (
    BEFORE,
    NOW,
    OLD,
    ZONE,
    admit,
    job,
    n,
    prepared,
    run_job,
)  # fmt: skip
from tests.test_perception_live import (
    Model,
    both,
    counts,
    facade,
    on,
    runs,
    synced,
    tick,
    url_of,
)  # fmt: skip

T0 = datetime(2026, 11, 12, 8, tzinfo=UTC)
SUBJECT = "Your order 12345"


@pytest.fixture(scope="module")
def deps(tmp_path_factory: pytest.TempPathFactory) -> live.Deps:
    root = tmp_path_factory.mktemp("unread") / "blobs"
    return live.build(blob_root=root, secrets_key=FAKE_ROOT_SECRET, rule="strict", profile="full")


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    with both(test_database_url, "_unread") as c:
        yield c


class Unreadable(Model):
    """Always unreadable: every try raises `PlanInvalid`, as the reader does after its own retry."""

    async def __call__(self, prepared: item.Prepared) -> Any:
        self.calls += 1
        raise PlanInvalid


class Mixed(Model):
    """The mail with the source ref `bad` is unreadable, any other gets the plan."""

    def __init__(self, bad: str, plan: Any = None) -> None:
        super().__init__(plan)
        self.bad = bad

    async def __call__(self, prepared: item.Prepared) -> Any:
        if prepared.source_ref == self.bad:
            self.calls += 1
            raise PlanInvalid
        return await super().__call__(prepared)


async def fail_thrice(conn: psycopg.Connection, deps: live.Deps, model: Any, start: datetime) -> Any:
    clock = [start]
    loop = facade(conn, deps, model, clock)
    for k in range(4):
        await tick(loop, clock, start + timedelta(hours=2 * (k + 1)))
    return loop


def unread_count(conn: psycopg.Connection) -> int:
    return n(conn, "unread")


@runs
async def test_an_item_that_fails_three_times_is_stored_unread_with_no_events(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    on(conn)
    synced(conn, "g1", fetched=T0)
    model = Unreadable()
    await fail_thrice(conn, deps, model, T0)
    assert model.calls == 3
    assert counts(
        conn, "SELECT state, code, attempts, observation_id IS NOT NULL FROM perception.intake"
    ) == [("failed", "plan_invalid", 3, True)]
    assert n(conn, "observation") == 1 and unread_count(conn) == 1
    assert n(conn, "node") == 0 and n(conn, "edge") == 0 and n(conn, "matter_state") == 0
    assert n(conn, "model_output") == 0
    assert counts(
        conn, "SELECT count(*) FROM perception.unread u JOIN perception.intake i USING (observation_id)"
    ) == [(1,)]


def test_an_unread_item_expires_and_is_erased_like_any_observation_of_its_mail(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    on(conn, NOW - timedelta(days=60))
    synced(conn, "g-old", sent=OLD, fetched=NOW - timedelta(minutes=5))
    clock = [NOW]
    loop = facade(conn, deps, Unreadable(), clock)

    async def fail() -> None:
        for k in range(4):
            await tick(loop, clock, NOW + timedelta(hours=2 * (k + 1)))

    asyncio.run(fail())
    assert n(conn, "observation") == 1 and unread_count(conn) == 1
    # a normal item of the same shape, to compare the copy policy with
    synced(conn, "g-ok", sent=NOW - timedelta(hours=1), subject="Other", fetched=NOW, body="Other mail.")
    ok = facade(conn, deps, Model(), clock)
    asyncio.run(tick(ok, clock, NOW + timedelta(hours=9)))
    assert n(conn, "observation") == 2
    before = counts(
        conn, "SELECT count(*) FROM perception.part WHERE body IS NOT NULL OR blob_digest IS NOT NULL"
    )
    done = expire.run(
        conn, NOW + timedelta(days=40), profile=deps.profile, retention=deps.catalog.retention,
        types=deps.types, rule=deps.rule, blobs=deps.blobs, disconnected=frozenset(),
    )  # fmt: skip
    assert done is not None
    after = counts(
        conn, "SELECT count(*) FROM perception.part WHERE body IS NOT NULL OR blob_digest IS NOT NULL"
    )
    assert before != [(0,)] and after == [(0,)]  # the text copies expire, the unread item's with the other's
    # the mail's erase takes the observation, its mark and its queue row
    erase_id = job(conn, "mail", BEFORE)
    run_job(url_of(conn), erase_id, deps)
    assert counts(conn, "SELECT count(*) FROM email_messages WHERE id = 'g-old'") == [(0,)]
    assert counts(conn, "SELECT count(*) FROM perception.intake WHERE source_ref = 'g-old'") == [(0,)]
    assert unread_count(conn) == 0
    assert n(conn, "observation") == 1  # the newer mail keeps its own
    assert counts(conn, "SELECT count(*) FROM email_messages WHERE id = 'g-ok'") == [(1,)]


@runs
async def test_the_reminder_after_an_unreadable_first_mail_of_its_thread_is_held_as_a_proposal(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    on(conn)
    synced(conn, "m1", subject=SUBJECT, sent=T0, fetched=T0, body="Your order 12345 is placed.")
    conn.execute("UPDATE email_messages SET rfc_message_id = 'a1@lumen-oak.example' WHERE id = 'm1'")
    model = Mixed("m1", opens("s2", "order_placed"))
    clock = [T0]
    loop = facade(conn, deps, model, clock)
    for k in range(3):  # the first mail fails its three tries (backed off 2 minutes, then 10)
        await tick(loop, clock, T0 + timedelta(hours=2 * (k + 1)))
    later = T0 + timedelta(days=1)
    synced(conn, "m2", subject=SUBJECT, sent=later, fetched=later,
           body="A reminder: your order 12345 is waiting.")  # fmt: skip
    conn.execute(
        "UPDATE email_messages SET rfc_message_id = 'a2@lumen-oak.example', "
        "in_reply_to = 'a1@lumen-oak.example', "
        "\"references\" = ARRAY['a1@lumen-oak.example'] WHERE id = 'm2'"
    )
    await tick(loop, clock, later + timedelta(hours=1))
    assert unread_count(conn) == 1
    assert counts(conn, "SELECT source_ref, state FROM perception.intake ORDER BY 1") == [
        ("m1", "failed"),
        ("m2", "done"),
    ]
    held = counts(conn, "SELECT from_state, to_state, applied, reasons[1] FROM perception.matter_state")
    assert held == [("@new", "ordered", False, "proposal")]


@runs
async def test_without_an_unreadable_earlier_item_the_same_opening_step_applies(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    on(conn)
    synced(conn, "m1", subject=SUBJECT, sent=T0, fetched=T0, body="Your order 12345 is placed.")
    synced(conn, "m2", subject=SUBJECT, sent=T0 + timedelta(days=1), fetched=T0 + timedelta(days=1),
           body="A reminder: your order 12345 is waiting.")  # fmt: skip
    model = Model(opens("s2", "order_placed"))
    clock = [T0]
    loop = facade(conn, deps, model, clock)
    await tick(loop, clock, T0 + timedelta(days=1, hours=1))
    assert unread_count(conn) == 0 and n(conn, "observation") >= 1
    states = counts(conn, "SELECT applied, reasons[1] FROM perception.matter_state")
    assert states and all(applied for applied, _ in states)


def test_an_erase_in_flight_stores_nothing_of_an_unreadable_item(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    """R5's guard (`unqueued`, `gone`, `erasing`) holds for the failed item's store as for any."""
    on(conn, NOW - timedelta(days=60))
    synced(conn, "g-erasing", sent=OLD, fetched=NOW - timedelta(minutes=5))
    synced(conn, "g-gone", sent=OLD + timedelta(minutes=1), subject="Two", fetched=NOW - timedelta(minutes=4))
    synced(
        conn, "g-unq", sent=OLD + timedelta(minutes=2), subject="Three", fetched=NOW - timedelta(minutes=3)
    )
    admit(conn)
    erasing, gone, unqueued = (prepared(conn, r, deps) for r in ("g-erasing", "g-gone", "g-unq"))
    conn.execute("DELETE FROM email_messages WHERE id = 'g-gone'")
    conn.execute("DELETE FROM perception.intake WHERE source_ref = 'g-unq'")
    job(conn, "mail", BEFORE)  # queued: reaches the old mail still in the table
    out = [
        item.store(conn, p, None, NOW, ZONE, deps, unread=True, attempts=3) for p in (erasing, gone, unqueued)
    ]
    assert [s.status for s in out] == ["erasing", "gone", "unqueued"]
    assert all(s.observation_id is None for s in out)
    assert n(conn, "observation") == 0 and unread_count(conn) == 0


def test_the_unread_store_marks_the_queue_row_failed_with_its_attempts(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    on(conn, NOW - timedelta(days=60))
    synced(conn, "g1", sent=NOW - timedelta(days=1), fetched=NOW - timedelta(minutes=5))
    admit(conn)
    got = item.store(conn, prepared(conn, "g1", deps), None, NOW, ZONE, deps, unread=True, attempts=3)
    assert got.status == "inserted" and got.observation_id is not None and not got.created
    assert conn.execute("SELECT state, code, attempts, next_try FROM perception.intake").fetchall() == [
        ("failed", "plan_invalid", 3, None)
    ]
    assert unread_count(conn) == 1


# -- an item waits for an earlier item of its thread that is still in its tries ------------------------------


class Flaky(Model):
    """Mail `bad` fails its first `fails` calls (`PlanInvalid`), then reads; the others always read."""

    def __init__(self, bad: str, fails: int, plan: Any = None) -> None:
        super().__init__(plan)
        self.bad, self.fails, self.seen = bad, fails, 0

    async def __call__(self, prepared: item.Prepared) -> Any:
        if prepared.source_ref == self.bad:
            self.seen += 1
            if self.seen <= self.fails:
                raise PlanInvalid
        return await super().__call__(prepared)


def thread_pair(conn: psycopg.Connection) -> datetime:
    """Two mails of one thread (the second replies to the first), both synced and waiting."""
    on(conn)
    synced(conn, "m1", subject=SUBJECT, sent=T0, fetched=T0, body="Your order 12345 is placed.")
    later = T0 + timedelta(hours=1)
    synced(conn, "m2", subject=SUBJECT, sent=later, fetched=later, body="A reminder: your order 12345.")
    conn.execute("UPDATE email_messages SET rfc_message_id = 'a1@lumen-oak.example' WHERE id = 'm1'")
    conn.execute(
        "UPDATE email_messages SET rfc_message_id = 'a2@lumen-oak.example', "
        "in_reply_to = 'a1@lumen-oak.example', \"references\" = ARRAY['a1@lumen-oak.example'] "
        "WHERE id = 'm2'"
    )
    return later


def rows(conn: psycopg.Connection) -> list[Any]:
    return counts(conn, "SELECT source_ref, state, attempts FROM perception.intake ORDER BY 1")


@runs
async def test_a_later_item_waits_through_the_earlier_one_s_back_off_and_is_then_held(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    later = thread_pair(conn)
    model = Mixed("m1", opens("s2", "order_placed"))
    clock = [later]
    loop = facade(conn, deps, model, clock)
    first = await tick(loop, clock, later + timedelta(minutes=1))
    assert first.get("waiting") == 1 and first.get("pending") == 1  # m1 failed once, m2 not stored
    assert rows(conn) == [("m1", "pending", 1), ("m2", "pending", 0)]  # no attempt counted for m2
    assert n(conn, "observation") == 0 and model.calls == 1
    mid = await tick(loop, clock, later + timedelta(minutes=5))  # m1 in its back-off, not yet due again
    assert mid.get("waiting") == 1 and n(conn, "observation") == 0
    await tick(loop, clock, later + timedelta(hours=1))  # second try
    await tick(loop, clock, later + timedelta(hours=3))  # third try: unread, then m2 in the same tick
    assert rows(conn) == [("m1", "failed", 3), ("m2", "done", 0)]
    assert unread_count(conn) == 1
    held = counts(conn, "SELECT from_state, to_state, applied, reasons[1] FROM perception.matter_state")
    assert held == [("@new", "ordered", False, "proposal")]


@runs
async def test_a_later_item_is_not_starved_when_the_earlier_one_reads(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    later = thread_pair(conn)
    model = Flaky("m1", 1, opens("s2", "order_placed"))
    clock = [later]
    loop = facade(conn, deps, model, clock)
    await tick(loop, clock, later + timedelta(minutes=1))
    assert rows(conn) == [("m1", "pending", 1), ("m2", "pending", 0)]
    done = await tick(loop, clock, later + timedelta(minutes=30))  # m1 reads, m2 follows at once
    assert done.get("stored") == 2 and "waiting" not in done
    assert rows(conn) == [("m1", "done", 1), ("m2", "done", 0)] and unread_count(conn) == 0
    # no thread: nothing waits
    synced(
        conn, "o1", subject="Other", sent=later, fetched=later + timedelta(minutes=40), body="Other mail one."
    )
    synced(
        conn,
        "o2",
        subject="Other two",
        sent=later,
        fetched=later + timedelta(minutes=40),
        body="Other mail two.",
    )
    done = await tick(loop, clock, later + timedelta(hours=1))
    assert done.get("stored") == 2 and "waiting" not in done


def test_an_earlier_item_pending_for_longer_than_the_bound_holds_nothing_back(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    later = thread_pair(conn)
    with conn.transaction():
        queue.admit(conn, later)
    row = queue.Row("mail", "m2", later, 0)
    assert queue.earlier_waiting(conn, row, later)
    assert not queue.earlier_waiting(conn, row, later + queue.WAIT_MAX + timedelta(minutes=1))
    assert not queue.earlier_waiting(
        conn, queue.Row("mail", "m1", T0, 0), later
    )  # the earlier waits for none


@runs
async def test_an_item_the_provider_failed_three_times_is_stored_unread_too(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    class Down(Model):
        async def __call__(self, prepared: item.Prepared) -> Any:
            self.calls += 1
            raise RuntimeError("provider down")

    on(conn)
    synced(conn, "g1", fetched=T0)
    model = Down()
    await fail_thrice(conn, deps, model, T0)
    assert model.calls == 3
    assert counts(
        conn, "SELECT state, code, attempts, observation_id IS NOT NULL FROM perception.intake"
    ) == [("failed", "call_failed", 3, True)]
    assert n(conn, "observation") == 1 and unread_count(conn) == 1 and n(conn, "node") == 0


@runs
async def test_a_store_that_fails_keeps_the_old_fallback_failed_with_no_observation(
    conn: psycopg.Connection, deps: live.Deps, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("store down")

    monkeypatch.setattr(item, "store", broken)
    on(conn)
    synced(conn, "g1", fetched=T0)
    await fail_thrice(conn, deps, Model(), T0)
    assert counts(
        conn, "SELECT state, code, attempts, observation_id IS NOT NULL FROM perception.intake"
    ) == [("failed", "store_failed", 3, False)]
    assert n(conn, "observation") == 0


# -- the MCP transport: no RFC headers, the Gmail thread id is the thread -----------------------------------


def mcp_pair(conn: psycopg.Connection, second_thread: str = "t-1") -> datetime:
    """Two mails with NO threading headers (Gmail over MCP), in one Gmail thread or in two."""
    on(conn)
    synced(conn, "m1", subject=SUBJECT, sent=T0, fetched=T0, body="Your order 12345 is placed.")
    later = T0 + timedelta(hours=1)
    synced(conn, "m2", subject=SUBJECT, sent=later, fetched=later, body="A reminder: your order 12345.")
    conn.execute("UPDATE email_messages SET thread_id = 't-1' WHERE id = 'm1'")
    conn.execute("UPDATE email_messages SET thread_id = %s WHERE id = 'm2'", (second_thread,))
    return later


def test_the_wait_matches_by_the_gmail_thread_id_when_there_are_no_rfc_headers(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    later = mcp_pair(conn)
    with conn.transaction():
        queue.admit(conn, later)
    assert queue.earlier_waiting(conn, queue.Row("mail", "m2", later, 0), later)
    conn.execute("UPDATE email_messages SET thread_id = 't-2' WHERE id = 'm2'")
    assert not queue.earlier_waiting(conn, queue.Row("mail", "m2", later, 0), later)  # another thread


@runs
async def test_mcp_a_later_item_waits_and_is_then_held_in_the_same_gmail_thread(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    later = mcp_pair(conn)
    model = Mixed("m1", opens("s2", "order_placed"))
    clock = [later]
    loop = facade(conn, deps, model, clock)
    first = await tick(loop, clock, later + timedelta(minutes=1))
    assert first.get("waiting") == 1 and n(conn, "observation") == 0
    await tick(loop, clock, later + timedelta(hours=1))
    await tick(loop, clock, later + timedelta(hours=3))
    assert rows(conn) == [("m1", "failed", 3), ("m2", "done", 0)] and unread_count(conn) == 1
    assert counts(conn, "SELECT thread_ref FROM perception.observation") == [("gmail-thread:t-1",)] * 2
    held = counts(conn, "SELECT from_state, to_state, applied, reasons[1] FROM perception.matter_state")
    assert held == [("@new", "ordered", False, "proposal")]


@runs
async def test_mcp_two_gmail_threads_neither_wait_nor_hold(conn: psycopg.Connection, deps: live.Deps) -> None:
    later = mcp_pair(conn, second_thread="t-2")
    model = Mixed("m1", opens("s2", "order_placed"))
    clock = [later]
    loop = facade(conn, deps, model, clock)
    done = await tick(loop, clock, later + timedelta(minutes=1))
    assert "waiting" not in done and n(conn, "observation") == 1  # m2 stored at once, m1 backed off
    await tick(loop, clock, later + timedelta(hours=1))
    await tick(loop, clock, later + timedelta(hours=3))
    assert rows(conn) == [("m1", "failed", 3), ("m2", "done", 0)] and unread_count(conn) == 1
    states = counts(conn, "SELECT applied FROM perception.matter_state")
    assert states and all(a for (a,) in states)  # another thread: the unread mail does not hold it
