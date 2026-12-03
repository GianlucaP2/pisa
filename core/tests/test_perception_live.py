"""The live loop (design 1): one mail through the queue, the plan cache, the one transaction that stores it,
the passes' orders, the opt-in state, the restarts and the locks. Synthetic mail (example.* hosts); the model
is a fake that returns a plan and counts its calls."""

import asyncio
import functools
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from datetime import time as at_time
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import UUID

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb
from structlog.testing import capture_logs

from pisa.db.migrate import migrate as migrate_core
from pisa.infra import locks
from pisa.perception import live
from pisa.perception.live import item, passes, queue, state
from pisa.perception.store import questions as questionsmod
from pisa.perception.store.dump import dump
from pisa.perception.store.migrate import migrate
from pisa.services.perception_live import NotReady, PerceptionLive
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET
from tests.test_perception_copass import opens


def runs(test: Any) -> Any:
    """An async test, run to its end (the suite has no async plugin)."""

    @functools.wraps(test)
    def sync(*args: Any, **kwargs: Any) -> None:
        asyncio.run(test(*args, **kwargs))

    return sync


T0 = datetime(2026, 11, 12, 8, tzinfo=UTC)
ZONE = "Europe/Rome"
ME = "me@example.invalid"
SHOP = "shop@lumen-oak.example"


@pytest.fixture(scope="module")
def deps(tmp_path_factory: pytest.TempPathFactory) -> live.Deps:
    root = tmp_path_factory.mktemp("live") / "blobs"
    return live.build(blob_root=root, secrets_key=FAKE_ROOT_SECRET, rule="strict", profile="full")


@contextmanager
def both(test_database_url: str, suffix: str) -> Iterator[psycopg.Connection]:
    """A database of its own with the core schema and the perception store, dropped after the test."""
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + suffix
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = urlunparse(parsed._replace(path=f"/{name}"))
    migrate_core(url)
    migrate(url)
    with psycopg.connect(url, autocommit=True) as c:
        yield c
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    with both(test_database_url, "_live") as c:
        yield c


def url_of(conn: psycopg.Connection) -> str:
    return make_conninfo(conn.info.dsn, password=conn.info.password or None)


def synced(
    conn: psycopg.Connection,
    ref: str,
    *,
    sender: str = SHOP,
    body: str = "Your order 12345 has shipped.\nIt arrives in two days.",
    subject: str = "Your order has shipped",
    sent: datetime = T0,
    fetched: datetime | None = None,
    labels: tuple[str, ...] = ("INBOX",),
    status: str = "done",
) -> None:
    conn.execute(
        "INSERT INTO email_messages (id, thread_id, from_name, from_address, to_addresses, subject, sent_at, "
        "labels, snippet, body, fetched_at, intake_status) "
        "VALUES (%s, %s, 'Lumen Oak', %s, %s, %s, %s, %s, '', %s, %s, %s)",
        (ref, f"t-{ref}", sender, [ME], subject, sent, list(labels), body, fetched or sent, status),
    )


class Model:
    """A fake model: a plan per item, and a count of its calls."""

    def __init__(self, plan: Any = None) -> None:
        self.calls = 0
        self.plan = opens("s2", "shipped") if plan is None else plan
        self.during: list[Any] = []  # what `watch` saw while a call was awaited

    watch: Any = None

    async def __call__(self, prepared: item.Prepared) -> Any:
        self.calls += 1
        if self.watch is not None:
            self.during.append(self.watch())
        return self.plan


LOOPS: list[PerceptionLive] = []


@pytest.fixture(autouse=True)
def close_loops() -> Iterator[None]:
    yield
    for loop in LOOPS:
        asyncio.run(loop.close())
    LOOPS.clear()


def facade(
    conn: psycopg.Connection, deps: live.Deps, model: Any, clock: list[datetime], *, ready: Any = None
) -> PerceptionLive:
    owner = SimpleNamespace(tz=ZONE, language="en")
    loop = PerceptionLive(
        url_of(conn),
        owner=owner,  # type: ignore[arg-type]
        clock=lambda: clock[0],
        deps=lambda: deps,
        reader=model,
        ready=ready,
    )
    LOOPS.append(loop)
    return loop


SHAPED = (
    "observation", "part", "segment", "node", "edge", "support", "facet", "matter_state", "expectation",
    "change_log",
)  # fmt: skip


def shape(conn: psycopg.Connection) -> dict[str, int]:
    out: dict[str, int] = {}
    for t in SHAPED:
        row = conn.execute(sql.SQL("SELECT count(*) FROM perception.{}").format(sql.Identifier(t))).fetchone()
        out[t] = int(row[0]) if row else -1
    return out


def counts(conn: psycopg.Connection, query: str) -> list[Any]:
    return conn.execute(query).fetchall()  # type: ignore[call-overload]


def on(conn: psycopg.Connection, at: datetime = T0 - timedelta(minutes=5)) -> None:
    with conn.transaction():
        state.set_on(conn, at)


async def tick(live_: PerceptionLive, clock: list[datetime], at: datetime) -> dict[str, int]:
    clock[0] = at
    return await live_.tick()


# -- one item ---------


@runs
async def test_live_item_one_mail_one_call_the_plans_rows_and_a_done_queue_row(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    on(conn)
    synced(conn, "g1", fetched=T0)
    model, clock = Model(), [T0]
    loop = facade(conn, deps, model, clock)
    done = await tick(loop, clock, T0 + timedelta(minutes=1))
    assert done["enqueued"] == 1 and done["stored"] == 1 and model.calls == 1
    assert counts(conn, "SELECT sense, source_ref, state, code FROM perception.intake") == [
        ("mail", "g1", "done", None)
    ]
    assert counts(conn, "SELECT count(*) FROM perception.observation") == [(1,)]
    assert counts(conn, "SELECT count(*) FROM perception.node WHERE type = 'matter.purchase'") == [(1,)]
    assert counts(conn, "SELECT count(*) FROM perception.model_output") == [(0,)]  # the plan is dropped
    obs = counts(conn, "SELECT observation_id IS NOT NULL FROM perception.intake")
    assert obs == [(True,)]
    again = await tick(loop, clock, T0 + timedelta(minutes=4))  # a second tick finds nothing to do
    assert again["enqueued"] == 0 and model.calls == 1


@runs
async def test_live_duplicate_the_same_message_under_two_gmail_ids_is_one_call(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    on(conn)
    synced(conn, "g1", fetched=T0)
    synced(conn, "g2", fetched=T0)
    model, clock = Model(), [T0]
    done = await tick(facade(conn, deps, model, clock), clock, T0 + timedelta(minutes=1))
    assert model.calls == 1 and done["stored"] == 1 and done["skipped"] == 1
    assert counts(conn, "SELECT source_ref, state, code FROM perception.intake ORDER BY source_ref") == [
        ("g1", "done", None),
        ("g2", "skipped", "duplicate"),
    ]


def test_the_mail_is_made_from_fields_only_with_a_message_id_of_its_content(deps: live.Deps) -> None:
    m = queue.Mail("a", T0, "Lumen Oak", SHOP, (ME,), "S", "Body text.", (), T0)
    same = queue.Mail("b", T0, "Lumen Oak", SHOP, (ME,), "S", "Body text.", (), T0)
    raw = item.mail_bytes(m)
    assert raw is not None and raw == item.mail_bytes(same)
    assert b"Message-ID: <" in raw and b"gmail.invalid>" in raw
    assert b"Authentication-Results" not in raw and b"Received" not in raw
    assert item.mail_bytes(queue.Mail("c", T0, None, SHOP, (ME,), "S", None, (), T0)) is None  # no body


# -- restarts ---------


@runs
async def test_live_restart_a_kept_plan_runs_without_a_second_call_and_equals_the_clean_run(
    conn: psycopg.Connection, deps: live.Deps, test_database_url: str
) -> None:
    on(conn)
    synced(conn, "g1", fetched=T0)
    model, clock = Model(), [T0]
    loop = facade(conn, deps, model, clock)

    def crash(*_: Any, **__: Any) -> Any:
        raise RuntimeError("killed")

    real = item.store
    item.store = crash  # type: ignore[assignment]  # the process dies after the plan was kept
    try:
        with capture_logs():
            first = await tick(loop, clock, T0 + timedelta(minutes=1))
    finally:
        item.store = real
    assert model.calls == 1 and first["pending"] == 1
    assert counts(conn, "SELECT count(*) FROM perception.model_output") == [(1,)]  # kept before executed
    assert counts(conn, "SELECT count(*) FROM perception.observation") == [(0,)]
    clock[0] = T0 + timedelta(minutes=20)  # past the first back-off (2 minutes)
    second = await loop.tick()
    assert second["stored"] == 1 and model.calls == 1  # the retry made no call
    with both(test_database_url, "_live_clean") as clean:
        on(clean)
        synced(clean, "g1", fetched=T0)
        other, clock2 = Model(), [T0]
        await tick(facade(clean, deps, other, clock2), clock2, T0 + timedelta(minutes=1))
        assert shape(conn) == shape(clean)  # the same rows (ids of new nodes are random)


def test_live_restart_a_kill_inside_the_store_leaves_no_row_of_the_item(
    conn: psycopg.Connection, deps: live.Deps, monkeypatch: pytest.MonkeyPatch
) -> None:
    on(conn)
    synced(conn, "g1")
    with conn.transaction():
        queue.admit(conn, T0)
    mail = queue.mail_of(conn, "g1")
    assert mail is not None
    ctx = {
        "account": ME, "owner_addresses": [ME], "folder": "inbox", "lang": "en", "channel": "google_api",
        "carrier_domains": [], "zone": ZONE, "source_ref": "g1", "sent_at": T0,
    }  # fmt: skip
    prepared = item.prepare(conn, item.mail_bytes(mail) or b"", ctx, deps)
    assert isinstance(prepared, item.Prepared)

    def killed(*_: Any, **__: Any) -> Any:
        raise RuntimeError("killed")

    monkeypatch.setattr(passes, "after_item", killed)  # the last thing the transaction does before it ends
    with pytest.raises(RuntimeError):
        item.store(conn, prepared, opens("s2", "shipped"), T0, ZONE, deps)
    assert counts(conn, "SELECT count(*) FROM perception.observation") == [(0,)]
    assert counts(conn, "SELECT count(*) FROM perception.node") == [(0,)]
    assert counts(conn, "SELECT state FROM perception.intake") == [("pending",)]


def test_a_json_null_plan_is_a_miss(conn: psycopg.Connection, deps: live.Deps) -> None:
    p = item.Prepared("mail", "g1", T0, {}, (), "", "ab" * 32)
    assert item.cached_plan(conn, p) is None
    item.keep_plan(conn, p, [{"ref": "n1"}])
    assert item.cached_plan(conn, p) == [{"ref": "n1"}]
    conn.execute("UPDATE perception.model_output SET output = 'null'::jsonb")  # what expiry writes
    assert item.cached_plan(conn, p) is None


# -- the passes' orders ---------


def test_live_order_each_pass_calls_the_store_in_the_orders_of_the_design(
    conn: psycopg.Connection, deps: live.Deps, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pisa.perception.store import contradiction, copass, overdue

    seen: list[str] = []

    def record(module: Any, name: str, result: Any) -> None:
        monkeypatch.setattr(
            module, name, lambda *a, **k: (seen.append(f"{module.__name__[-12:]}.{name}"), result)[1]
        )

    release = questionsmod.Released((), (), T0.date(), 0)
    monkeypatch.setattr(
        questionsmod,
        "release",
        lambda *a, **k: (seen.append("release:guards" if k.get("guards_only") else "release"), release)[1],
    )
    record(questionsmod, "refresh", [])
    record(overdue, "know", 0)
    record(overdue, "check", overdue.Checked())
    record(copass, "nightly", copass.Pass())
    record(contradiction, "nightly", contradiction.Detected())
    with conn.transaction():
        passes.after_item(conn, T0, ZONE, deps)
    assert [s.rpartition(".")[2] for s in seen] == ["refresh", "release", "know"]
    seen.clear()
    with conn.transaction():
        passes.hour(conn, T0, ZONE, deps)
    assert [s.rpartition(".")[2] for s in seen] == ["refresh", "release:guards", "know", "check"]
    seen.clear()
    with conn.transaction():
        passes.night(conn, T0, ZONE, deps)
    assert [s.rpartition(".")[2] for s in seen] == [
        "nightly", "nightly", "know", "refresh", "release", "know",
    ]  # fmt: skip
    seen.clear()
    with conn.transaction():
        passes.after_answer(conn, T0, ZONE, deps)
    assert [s.rpartition(".")[2] for s in seen] == ["refresh", "know"]  # never a release


def test_live_known_at_an_item_stored_after_its_waits_start_knows_them_at_now(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    on(conn, T0 - timedelta(days=30))
    synced(conn, "g1", sent=T0 - timedelta(days=9), fetched=T0)
    with conn.transaction():
        queue.admit(conn, T0)
    mail = queue.mail_of(conn, "g1")
    assert mail is not None
    ctx = {
        "account": ME, "owner_addresses": [ME], "folder": "inbox", "lang": "en", "channel": "google_api",
        "carrier_domains": [], "zone": ZONE, "source_ref": "g1", "sent_at": mail.sent_at,
    }  # fmt: skip
    prepared = item.prepare(conn, item.mail_bytes(mail) or b"", ctx, deps)
    assert isinstance(prepared, item.Prepared)
    item.store(conn, prepared, opens("s2", "order_placed"), T0, ZONE, deps)
    rows = counts(conn, "SELECT known_at FROM perception.expectation")
    assert rows and all(r[0] == T0 for r in rows)  # first known now, not nine days ago


def test_live_budget_race_two_stores_at_once_never_release_more_than_the_days_budget(
    conn: psycopg.Connection, deps: live.Deps, monkeypatch: pytest.MonkeyPatch
) -> None:
    on(conn, T0 - timedelta(days=1))
    for ref in ("g1", "g2"):
        synced(conn, ref, body=f"Your order {ref}0 has shipped.\nIt arrives soon.", subject=ref, fetched=T0)
    with conn.transaction():
        queue.admit(conn, T0)
    monkeypatch.setattr(questionsmod, "refresh", lambda *a, **k: [])  # the candidates are put by hand
    for n in range(8):
        doubt = {"kind": "edge", "id": str(UUID(int=500 + n)), "value": 1.0}
        conn.execute(
            "INSERT INTO perception.question (id, kind, about, options, value, cost) "
            "VALUES (%s, 'confirm_step', %s, '[]', 1, 1)",
            (UUID(int=1000 + n), Jsonb([doubt])),
        )
    monkeypatch.setattr(questionsmod, "content_keys", lambda c, rows: {r[0]: str(r[0]) for r in rows})
    real_release = questionsmod.release

    def slow_release(*args: Any, **kwargs: Any) -> Any:
        time.sleep(0.6)  # both stores are inside their transactions by now: only the lock keeps them apart
        return real_release(*args, **kwargs)

    monkeypatch.setattr(questionsmod, "release", slow_release)
    url, barrier, errors = url_of(conn), threading.Barrier(2), []

    def store_one(ref: str, minutes: int) -> None:
        try:
            with psycopg.connect(url, autocommit=True) as mine:
                m = queue.mail_of(mine, ref)
                assert m is not None
                ctx = {
                    "account": ME, "owner_addresses": [ME], "folder": "inbox", "lang": "en",
                    "channel": "google_api", "carrier_domains": [], "zone": ZONE, "source_ref": ref,
                    "sent_at": m.sent_at,
                }  # fmt: skip
                prepared = item.prepare(mine, item.mail_bytes(m) or b"", ctx, deps)
                assert isinstance(prepared, item.Prepared)
                barrier.wait()
                item.store(mine, prepared, [], T0 + timedelta(minutes=minutes), ZONE, deps)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=store_one, args=(r, i)) for i, r in enumerate(("g1", "g2"))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors, errors
    released = counts(conn, "SELECT count(*) FROM perception.question WHERE state = 'released'")
    assert released == [(deps.questions.budget,)]  # 3, not 6


def waits_for_the_lock(url: str, work: Any, hold: float = 1.0) -> float:
    """How long `work()` takes while another session holds PERCEPTION for `hold` seconds."""
    held, release = threading.Event(), threading.Event()

    def holder() -> None:
        with psycopg.connect(url, autocommit=True) as other, other.transaction():
            other.execute("SELECT pg_advisory_xact_lock(%s)", (locks.PERCEPTION,))
            held.set()
            release.wait(hold)

    thread = threading.Thread(target=holder)
    thread.start()
    held.wait(5)
    started = time.monotonic()
    timer = threading.Timer(hold, release.set)
    timer.start()
    work()
    elapsed = time.monotonic() - started
    thread.join()
    return elapsed


def test_live_locks_every_write_transaction_waits_for_the_perception_lock(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    on(conn, T0 - timedelta(days=1))
    synced(conn, "g1", fetched=T0)
    with conn.transaction():
        queue.admit(conn, T0)
    mail = queue.mail_of(conn, "g1")
    assert mail is not None
    ctx = {
        "account": ME, "owner_addresses": [ME], "folder": "inbox", "lang": "en", "channel": "google_api",
        "carrier_domains": [], "zone": ZONE, "source_ref": "g1", "sent_at": T0,
    }  # fmt: skip
    prepared = item.prepare(conn, item.mail_bytes(mail) or b"", ctx, deps)
    assert isinstance(prepared, item.Prepared)
    url = url_of(conn)

    def store_it() -> None:
        with psycopg.connect(url, autocommit=True) as mine:
            item.store(mine, prepared, [], T0, ZONE, deps)

    assert waits_for_the_lock(url, store_it) >= 0.9
    clock = [T0 + timedelta(hours=2)]
    loop = facade(conn, deps, Model(), clock)
    assert waits_for_the_lock(url, lambda: asyncio.run(loop.hour())) >= 0.9
    assert waits_for_the_lock(url, lambda: asyncio.run(loop.night())) >= 0.9
    assert waits_for_the_lock(url, lambda: asyncio.run(loop.turn_off())) >= 0.9
    assert waits_for_the_lock(url, lambda: asyncio.run(loop.retention())) >= 0.9


def test_a_display_name_or_recipient_with_a_line_break_still_renders(deps: live.Deps) -> None:
    m = queue.Mail("a", T0, "Shop, \r\nLtd\x00", SHOP, ("me\r\n@example.invalid", ME), "S", "Body.", (), T0)
    raw = item.mail_bytes(m)
    assert raw is not None
    head = raw.split(b"\n\n", 1)[0]
    assert b"Shop, Ltd" in head and b"\x00" not in raw
    assert b"\r\n@" not in head and b"me @example.invalid" in head


@runs
async def test_a_row_that_cannot_be_rendered_is_skipped_and_the_next_one_goes_in_the_same_tick(
    conn: psycopg.Connection, deps: live.Deps, monkeypatch: pytest.MonkeyPatch
) -> None:
    on(conn)
    synced(conn, "bad", sent=T0, fetched=T0)
    synced(conn, "good", sent=T0 + timedelta(minutes=1), fetched=T0)
    real = item.mail_bytes

    def boom(m: queue.Mail) -> bytes | None:
        if m.id == "bad":
            raise ValueError("cannot render")
        return real(m)

    monkeypatch.setattr(item, "mail_bytes", boom)
    model, clock = Model(), [T0]
    done = await tick(facade(conn, deps, model, clock), clock, T0 + timedelta(minutes=2))
    assert counts(conn, "SELECT source_ref, state, code FROM perception.intake ORDER BY source_ref") == [
        ("bad", "skipped", "raw_item_invalid"),
        ("good", "done", None),
    ]
    assert model.calls == 1 and done["stored"] == 1 and done["skipped"] == 1


# -- the opt-in state, the queue's rules ---------


@runs
async def test_started_at_excludes_a_mail_sent_before_the_opt_in(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    synced(conn, "old", sent=T0 - timedelta(minutes=1), fetched=T0 + timedelta(minutes=1))
    synced(conn, "new", sent=T0, fetched=T0 + timedelta(minutes=1))
    on(conn, T0)  # the opt-in instant
    model, clock = Model(), [T0]
    await tick(facade(conn, deps, model, clock), clock, T0 + timedelta(minutes=5))
    assert counts(conn, "SELECT source_ref FROM perception.intake") == [("new",)]  # no backfill (D6)


@runs
async def test_a_mail_that_must_never_reach_a_model_is_queued_skipped_with_its_code(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    on(conn)
    synced(conn, "spam", labels=("SPAM",), fetched=T0)
    synced(conn, "mine", fetched=T0)
    conn.execute("INSERT INTO pisa_sent_mail (gmail_message_id, sent_at) VALUES ('mine', now())")
    synced(conn, "firstread", fetched=T0, status="pending")  # the first read has not finished: not yet
    model, clock = Model(), [T0]
    await tick(facade(conn, deps, model, clock), clock, T0 + timedelta(minutes=1))
    assert counts(conn, "SELECT source_ref, state, code FROM perception.intake ORDER BY source_ref") == [
        ("mine", "skipped", "own_mail"),
        ("spam", "skipped", "label"),
    ]
    assert model.calls == 0


@runs
async def test_three_failed_tries_end_in_failed_with_a_code_and_no_more_calls(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    from pisa.perception.live import PlanInvalid

    class Bad(Model):
        async def __call__(self, prepared: item.Prepared) -> Any:
            self.calls += 1
            raise PlanInvalid

    on(conn)
    synced(conn, "g1", fetched=T0)
    model, clock = Bad(), [T0]
    loop = facade(conn, deps, model, clock)
    for n in range(4):
        await tick(loop, clock, T0 + timedelta(hours=2 * (n + 1)))
    assert counts(conn, "SELECT state, code, attempts FROM perception.intake") == [
        ("failed", "plan_invalid", 3)
    ]
    assert model.calls == 3  # one call per try, three tries: the read itself retries once, the loop does not


@runs
async def test_a_pause_stops_the_tick_touches_no_attempts_and_a_later_tick_goes_on(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    from pisa.perception.live import Paused

    class Broke(Model):
        async def __call__(self, prepared: item.Prepared) -> Any:
            if self.calls == 0:
                self.calls += 1
                raise Paused("budget_exceeded")
            return await super().__call__(prepared)

    on(conn)
    synced(conn, "g1", fetched=T0)
    model, clock = Broke(), [T0]
    loop = facade(conn, deps, model, clock)
    assert (await tick(loop, clock, T0 + timedelta(minutes=1)))["paused"] == 1
    s = await loop.state()
    assert (s.paused_code, s.pending, s.failed) == ("budget_exceeded", 1, 0)
    assert counts(conn, "SELECT attempts FROM perception.intake") == [(0,)]
    await tick(loop, clock, T0 + timedelta(minutes=3))
    assert (await loop.state()).paused_code is None and (await loop.state()).done == 1


@runs
async def test_a_loop_that_is_not_ready_pauses_with_the_code_and_makes_no_call(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    async def not_ready() -> str | None:
        return "ai_consent_required"

    model, clock = Model(), [T0]
    loop = facade(conn, deps, model, clock, ready=not_ready)
    with pytest.raises(NotReady) as refused:
        await loop.turn_on()
    assert refused.value.code == "ai_consent_required"
    assert not (await loop.state()).enabled  # nothing half on
    on(conn)
    synced(conn, "g1", fetched=T0)
    await tick(loop, clock, T0 + timedelta(minutes=1))
    assert model.calls == 0 and (await loop.state()).paused_code == "ai_consent_required"


@runs
async def test_turn_on_then_off_state_functions(conn: psycopg.Connection, deps: live.Deps) -> None:
    model, clock = Model(), [T0]
    loop = facade(conn, deps, model, clock)
    s = await loop.turn_on()
    assert s.enabled and s.started_at == T0
    synced(conn, "g1", fetched=T0 + timedelta(seconds=1))
    conn.execute(
        "INSERT INTO perception.question (id, kind, about, options, value, cost, state, released_at) "
        "VALUES (%s, 'confirm_step', '[]', '[]', 1, 1, 'released', %s)",
        (UUID(int=7), T0),
    )
    with conn.transaction():
        queue.admit(conn, T0 + timedelta(seconds=1))
    off = await loop.turn_off()
    assert not off.enabled and off.stopped_at == T0 and (off.pending, off.skipped) == (0, 1)
    assert counts(conn, "SELECT code FROM perception.intake") == [("off",)]
    assert counts(conn, "SELECT state FROM perception.question") == [("expired",)]


# -- the off switch, the hour, the night ---------


@runs
async def test_live_off_tick_hour_and_night_write_nothing_and_retention_still_expires(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    conn.execute(
        "INSERT INTO connector_accounts (connector, account, status) VALUES ('google', %s, 'connected')",
        (ME,),
    )
    on(conn, T0 - timedelta(days=40))
    synced(conn, "g1", sent=T0 - timedelta(days=35), fetched=T0 - timedelta(days=35))
    model, clock = Model(), [T0 - timedelta(days=35)]
    loop = facade(conn, deps, model, clock)
    await tick(loop, clock, T0 - timedelta(days=35) + timedelta(minutes=1))
    assert model.calls == 1
    await loop.turn_off()
    synced(conn, "g2", fetched=T0)
    clock[0] = T0
    before = dump(conn)
    assert await loop.tick() == {"off": 1} and await loop.hour() == {} and await loop.night() == {}
    assert dump(conn) == before and model.calls == 1
    done = await loop.retention()  # the mail is 35 days old: its text goes
    assert done["expired"] == 1
    assert counts(conn, "SELECT count(*) FROM perception.observation WHERE purged_at IS NOT NULL") == [(1,)]
    assert done["purged"] == 0  # expired, not erased: the row stays


@runs
async def test_the_hour_runs_once_a_full_hour_and_the_night_makes_no_call(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    model, clock = Model(), [T0]
    loop = facade(conn, deps, model, clock)
    await loop.turn_on()
    clock[0] = T0 + timedelta(minutes=3)
    assert await loop.hour() == {}  # the hour of the opt-in is not a full hour yet
    clock[0] = T0 + timedelta(hours=1, minutes=1)
    assert await loop.hour() == {"raised": 0, "held": 0}
    clock[0] = T0 + timedelta(hours=1, minutes=40)
    assert await loop.hour() == {}  # the same hour: nothing
    clock[0] = T0 + timedelta(hours=2, minutes=1)
    assert await loop.hour() == {"raised": 0, "held": 0}
    night = await loop.night()
    assert set(night) >= {"corroborated", "contradictions", "released"} and model.calls == 0


# -- no transaction over a call, no text in logs ---------


@runs
async def test_live_no_tx_over_call_no_pool_connection_is_in_a_transaction_while_the_model_is_awaited(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    on(conn)
    synced(conn, "g1", fetched=T0)
    model, clock = Model(), [T0]
    loop = facade(conn, deps, model, clock)
    dbname = urlparse(url_of(conn)).path.lstrip("/")

    def open_transactions() -> int:
        row = conn.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = %s AND state LIKE 'idle in transaction%%' "
            "AND pid <> pg_backend_pid()",
            (dbname,),
        ).fetchone()
        return int(row[0]) if row else -1

    model.watch = open_transactions
    await tick(loop, clock, T0 + timedelta(minutes=1))
    assert model.during == [0]


@runs
async def test_live_logs_a_mail_full_of_a_canary_leaves_no_log_record_holding_it(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    canary = "zebra-canary-9f3"
    on(conn)
    synced(conn, "g1", subject=f"{canary} subject", body=f"{canary} one.\n{canary} two.", fetched=T0)

    class Boom(Model):
        async def __call__(self, prepared: item.Prepared) -> Any:
            raise RuntimeError(canary)  # a failure whose message holds the text

    model, clock = Boom(), [T0]
    with capture_logs() as logs:
        loop = facade(conn, deps, model, clock)
        await tick(loop, clock, T0 + timedelta(minutes=1))
        await loop.hour()
        await loop.night()
    assert logs and canary not in repr(logs)


def test_the_database_url_of_the_test_is_a_real_database(conn: psycopg.Connection) -> None:
    assert urlunparse(urlparse(url_of(conn)))


# -- the steps ---------


def test_steps_table_the_four_steps_group_period_initiative_and_feature() -> None:
    from pisa.domain import experimental, schedule
    from pisa.services import worker_steps as steps
    from pisa.workers import main as worker

    by = steps.BY_NAME
    assert (by["perception"].group, by["perception"].initiative, by["perception"].feature) == (
        steps.SYNC, True, "perception",
    )  # fmt: skip
    assert by["perception"].timeout_s == 110.0 and by["perception"].period.every_minute
    assert (by["perception_hour"].group, by["perception_hour"].initiative) == (steps.INITIATIVE, True)
    assert by["perception_hour"].period.every_minute and by["perception_hour"].timeout_s == 50.0
    night = by["perception_night"]
    assert (night.group, night.initiative, night.feature, night.timeout_s) == (
        steps.INITIATIVE, True, "perception", 600.0,
    )  # fmt: skip
    assert night.period == schedule.daily(at_time(0, 10), open_for=timedelta(hours=8), retry=True)
    keep = by["perception_retention"]  # no feature, and not paused by the stop
    assert (keep.group, keep.initiative, keep.feature, keep.timeout_s) == (
        steps.INITIATIVE,
        False,
        None,
        600.0,
    )
    assert keep.period == schedule.daily(at_time(0, 40), open_for=timedelta(hours=12), retry=True)
    assert "perception_retention" in steps.due(steps.INITIATIVE, True, frozenset())  # even while stopped
    assert "perception_hour" not in steps.due(steps.INITIATIVE, False, frozenset())  # the feature is off
    assert "perception_hour" in steps.due(steps.INITIATIVE, False, frozenset({"perception"}))
    assert "perception_hour" not in steps.due(steps.INITIATIVE, True, frozenset({"perception"}))
    assert experimental.BY_ID["perception"].experimental
    schedule_ = {s.name: s for s in worker.SCHEDULES}["perception-items"]
    assert (schedule_.cron, schedule_.feature) == ("15 */2 * * * *", "perception")
    assert "perception-items" not in {s.name for s in worker.schedules(frozenset())}
    assert "perception-items" in {s.name for s in worker.schedules(frozenset({"perception"}))}


@runs
async def test_a_disconnected_google_is_purged_by_the_retention_through_the_eraser(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    on(conn)
    synced(conn, "g1", fetched=T0)
    model, clock = Model(), [T0]
    loop = facade(conn, deps, model, clock)
    await tick(loop, clock, T0 + timedelta(minutes=1))
    assert counts(conn, "SELECT count(*) FROM perception.observation") == [(1,)]
    done = await loop.retention()  # no Google account is connected: the channel's rows go
    assert done["purged"] == 1
    assert counts(conn, "SELECT count(*) FROM perception.observation") == [(0,)]
    assert counts(conn, "SELECT count(*) FROM perception.node") == [(0,)]  # no orphan
    assert counts(conn, "SELECT count(*) FROM perception.intake WHERE observation_id IS NOT NULL") == [(0,)]


def test_the_facade_imports_the_cards_and_the_replies_plainly() -> None:
    from pisa.perception.live import cards, reply
    from pisa.services import perception_live

    assert perception_live.cards is cards and perception_live.replies is reply
    assert not hasattr(perception_live, "importlib")


@runs
async def test_the_cards_surfaces_answer_empty_while_off_and_answer_and_undo_refuse(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    from pisa.domain.errors import PisaError

    model, clock = Model(), [T0]
    loop = facade(conn, deps, model, clock)
    assert (await loop.questions("en"))["questions"] == [] and await loop.maybe_late("en") == []
    for call in (
        lambda: loop.answer(str(UUID(int=1)), "yes", None, "a1", "dev", "op", "en"),
        lambda: loop.undo(str(UUID(int=1)), "dev", "op", "en"),
    ):
        with pytest.raises(PisaError) as refused:
            await call()
        assert refused.value.code == "perception_off"


@runs
async def test_the_full_erase_turns_reading_off_and_deletes_the_opt_in_row(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    """A1's ruling: `erase_all` (the family `perception`, up to now, and so "turn off and delete") leaves no
    opt-in row: the state reads off, the next per-item step reads nothing and calls no model, and turning on
    again starts afresh."""
    from pisa.perception.store import erase as eraser

    on(conn)
    synced(conn, "g1")
    model, clock = Model(), [T0]
    loop = facade(conn, deps, model, clock)
    await tick(loop, clock, T0 + timedelta(minutes=1))
    assert model.calls == 1 and (await loop.state()).enabled
    assert counts(conn, "SELECT count(*) FROM perception.live") == [(1,)]

    eraser.erase_all(conn, types=deps.types, rule=deps.rule, blobs=deps.blobs)

    assert counts(conn, "SELECT count(*) FROM perception.live") == [(0,)]  # the opt-in row is gone
    assert counts(conn, "SELECT count(*) FROM perception.intake") == [(0,)]
    after = await loop.state()
    assert not after.enabled and after.started_at is None  # what GET /v1/perception reads
    synced(conn, "g2", sent=T0 + timedelta(minutes=5))
    await tick(loop, clock, T0 + timedelta(minutes=10))
    assert model.calls == 1  # nothing read, no call
    assert counts(conn, "SELECT count(*) FROM perception.intake") == [(0,)]
    again = await loop.turn_on()  # and on again afterwards works
    assert again.enabled and again.started_at == T0 + timedelta(minutes=10)
