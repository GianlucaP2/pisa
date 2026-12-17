"""The erase against the live loop's ingest (E1's residual, ER-1's "same class"): a mail read into
perception while an erase of it runs never leaves a derived row once the erase is done. The erase takes
perception's rows (under the PERCEPTION lock) before the family's own rows; the ingest's one transaction
re-checks, under the same lock, that its mail is still there, still queued and not reached by a queued or
running erase. Deterministic: the ingest runs at a fixed point of the erase (a hook on its steps)."""

import asyncio
import threading
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import psycopg
import pytest

from pisa.infra import locks
from pisa.perception import live
from pisa.perception.live import item, queue
from pisa.perception.store import expire
from pisa.services import erase
from pisa.services.erase import Perception
from tests.perception_examples import FAKE_ROOT_SECRET
from tests.test_perception_copass import opens
from tests.test_perception_live import ME, ZONE, both, on, synced, url_of

ROME = ZoneInfo(ZONE)  # the erase's dates are the owner's days, never the machine's
NOW = datetime.now(UTC).replace(microsecond=0)
OLD = NOW - timedelta(days=20)  # before the erase's date
NEW = NOW - timedelta(hours=1)  # after it
BEFORE = (NOW - timedelta(days=10)).astimezone(ROME).date()
EVERYTHING = NOW.astimezone(ROME).date() + timedelta(days=1)
DERIVED = ("observation", "support", "node", "model_output", "intake")


@pytest.fixture(scope="module")
def deps(tmp_path_factory: pytest.TempPathFactory) -> live.Deps:
    root = tmp_path_factory.mktemp("race") / "blobs"
    return live.build(blob_root=root, secrets_key=FAKE_ROOT_SECRET, rule="strict", profile="full")


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    with both(test_database_url, "_race") as c:
        yield c


def kit(deps: live.Deps) -> Perception:
    return Perception(deps.types, deps.rule, deps.blobs)


def admit(conn: psycopg.Connection, now: datetime = NOW) -> int:
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (locks.PERCEPTION,))
        return queue.admit(conn, now)


def prepared(conn: psycopg.Connection, ref: str, deps: live.Deps) -> item.Prepared:
    mail = queue.mail_of(conn, ref)
    assert mail is not None
    ctx = {
        "account": ME, "owner_addresses": [ME], "folder": "inbox", "lang": "en", "channel": "google_api",
        "carrier_domains": [], "zone": ZONE, "source_ref": ref, "sent_at": mail.sent_at,
    }  # fmt: skip
    got = item.prepare(conn, item.mail_bytes(mail) or b"", ctx, deps)
    assert isinstance(got, item.Prepared)
    return got


def ingest(url: str, p: item.Prepared, deps: live.Deps) -> item.Stored:
    """The loop's P2 and P3 for one prepared item, on a connection of its own: the plan kept, then stored."""
    with psycopg.connect(url, autocommit=True) as mine:
        with mine.transaction():
            item.keep_plan(mine, p, opens("s2", "shipped"))
        return item.store(mine, p, opens("s2", "shipped"), NOW, ZONE, deps)


def job(conn: psycopg.Connection, family: str, before: date) -> Any:
    erase_id = uuid4()
    conn.execute(
        "INSERT INTO erase_jobs (id, family, before, tz, state, created_at) "
        "VALUES (%s, %s, %s, %s, 'queued', %s)",
        (erase_id, family, before, ZONE, NOW),
    )
    return erase_id


def n(conn: psycopg.Connection, table: str) -> int:
    row = conn.execute(f"SELECT count(*) FROM perception.{table}").fetchone()  # type: ignore[arg-type]
    return int(row[0]) if row else 0


def derived(conn: psycopg.Connection) -> dict[str, int]:
    return {t: n(conn, t) for t in DERIVED}


def between(monkeypatch: pytest.MonkeyPatch, work: Any) -> None:
    """`work()` runs once, after the erase's perception step and before the family's own rows."""
    real = erase._perception_delete

    async def hooked(*args: Any, **kwargs: Any) -> Any:
        out = await real(*args, **kwargs)
        await asyncio.to_thread(work)
        return out

    monkeypatch.setattr(erase, "_perception_delete", hooked)


def run_job(url: str, erase_id: Any, deps: live.Deps) -> None:
    asyncio.run(erase.run(url, erase_id, lambda: NOW, perception=kit(deps)))


def state(conn: psycopg.Connection, erase_id: Any) -> str:
    row = conn.execute("SELECT state FROM erase_jobs WHERE id = %s", (erase_id,)).fetchone()
    assert row is not None
    return str(row[0])


# -- the reproduction ----------------------------------------------------------------------------------------


def test_a_mail_synced_between_the_erase_s_perception_step_and_its_mail_rows_leaves_nothing(
    conn: psycopg.Connection, deps: live.Deps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The race: a mail batch arrives after the perception step and is read before the mail rows go."""
    on(conn, NOW - timedelta(days=60))
    url = url_of(conn)
    erase_id = job(conn, "mail", BEFORE)
    stored: list[item.Stored] = []

    def batch_arrives() -> None:
        synced(conn, "late-old", sent=OLD, fetched=NOW)
        synced(conn, "late-new", sent=NEW, fetched=NOW)
        admit(conn)
        refs = [r[0] for r in conn.execute("SELECT source_ref FROM perception.intake ORDER BY 1").fetchall()]
        for ref in refs:
            stored.append(ingest(url, prepared(conn, ref, deps), deps))

    between(monkeypatch, batch_arrives)
    run_job(url, erase_id, deps)
    assert state(conn, erase_id) == "done"
    left = [r[0] for r in conn.execute("SELECT id FROM email_messages ORDER BY 1").fetchall()]
    assert left == ["late-new"]
    # the erased mail left nothing derived; the newer one was read as always
    assert conn.execute("SELECT source_ref FROM perception.intake").fetchall() == [("late-new",)]
    assert n(conn, "observation") == 1 and n(conn, "model_output") == 0
    assert [s.status for s in stored] == ["inserted"]


def test_a_mail_read_before_the_erase_and_stored_after_its_perception_step_leaves_nothing(
    conn: psycopg.Connection, deps: live.Deps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 ran before the erase, P3 (the store) lands between its perception step and the mail rows."""
    on(conn, NOW - timedelta(days=60))
    synced(conn, "g-old", sent=OLD, fetched=NOW - timedelta(minutes=5))
    admit(conn)
    early = prepared(conn, "g-old", deps)
    url = url_of(conn)
    erase_id = job(conn, "mail", BEFORE)
    stored: list[item.Stored] = []
    between(monkeypatch, lambda: stored.append(ingest(url, early, deps)))
    run_job(url, erase_id, deps)
    assert state(conn, erase_id) == "done"
    assert stored[0].observation_id is None
    assert derived(conn) == dict.fromkeys(DERIVED, 0)
    assert conn.execute("SELECT count(*) FROM email_messages").fetchone() == (0,)


def test_a_store_while_the_erase_is_queued_does_not_read_the_mail_it_takes(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    """A signed erase waiting its turn (or a kit) already holds its mail back from a read: queued, the
    store skips it (`erasing`) and keeps no plan; the erase then clears the queue row with the mail."""
    on(conn, NOW - timedelta(days=60))
    synced(conn, "g-old", sent=OLD, fetched=NOW - timedelta(minutes=5))
    synced(conn, "g-new", sent=NEW, fetched=NOW - timedelta(minutes=4))
    admit(conn)
    old, new = prepared(conn, "g-old", deps), prepared(conn, "g-new", deps)
    erase_id = job(conn, "mail", BEFORE)
    url = url_of(conn)
    assert ingest(url, old, deps).observation_id is None
    assert ingest(url, new, deps).observation_id is not None
    assert conn.execute("SELECT source_ref, state, code FROM perception.intake ORDER BY 1").fetchall() == [
        ("g-new", "done", None),
        ("g-old", "skipped", "erasing"),
    ]
    assert n(conn, "model_output") == 0
    run_job(url, erase_id, deps)
    assert conn.execute("SELECT source_ref FROM perception.intake").fetchall() == [("g-new",)]
    assert n(conn, "observation") == 1


def test_a_store_after_the_erase_is_done_finds_its_mail_gone(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    on(conn, NOW - timedelta(days=60))
    synced(conn, "g-old", sent=OLD, fetched=NOW - timedelta(minutes=5))
    admit(conn)
    early = prepared(conn, "g-old", deps)
    url = url_of(conn)
    erase_id = job(conn, "mail", BEFORE)
    run_job(url, erase_id, deps)
    assert state(conn, erase_id) == "done"
    assert ingest(url, early, deps).observation_id is None
    assert derived(conn) == dict.fromkeys(DERIVED, 0)


def test_a_store_after_a_perception_erase_by_age_finds_its_queue_row_gone(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    """The family `perception` keeps the mail; its erase took the item's queue row: the item is not read."""
    on(conn, NOW - timedelta(days=60))
    synced(conn, "g-old", sent=OLD, fetched=NOW - timedelta(minutes=5))
    admit(conn)
    early = prepared(conn, "g-old", deps)
    url = url_of(conn)
    erase_id = job(conn, "perception", BEFORE)
    run_job(url, erase_id, deps)
    assert ingest(url, early, deps).observation_id is None
    assert derived(conn) == dict.fromkeys(DERIVED, 0)
    assert conn.execute("SELECT count(*) FROM email_messages").fetchone() == (1,)


def test_erasing_everything_with_an_ingest_inside_it_leaves_nothing(
    conn: psycopg.Connection, deps: live.Deps, monkeypatch: pytest.MonkeyPatch
) -> None:
    on(conn, NOW - timedelta(days=60))
    synced(conn, "g1", sent=OLD, fetched=NOW - timedelta(minutes=6))
    synced(conn, "g2", sent=NEW, fetched=NOW - timedelta(minutes=5))
    admit(conn)
    first, second = prepared(conn, "g1", deps), prepared(conn, "g2", deps)
    url = url_of(conn)
    assert ingest(url, first, deps).observation_id is not None
    erase_id = job(conn, "perception", EVERYTHING)
    between(monkeypatch, lambda: ingest(url, second, deps))
    run_job(url, erase_id, deps)
    assert state(conn, erase_id) == "done"
    assert derived(conn) == dict.fromkeys(DERIVED, 0)
    assert n(conn, "live") == 0  # reading is off


def test_an_ingest_with_no_erase_is_unchanged(conn: psycopg.Connection, deps: live.Deps) -> None:
    on(conn, NOW - timedelta(days=60))
    synced(conn, "g-old", sent=OLD, fetched=NOW - timedelta(minutes=5))
    admit(conn)
    done = ingest(url_of(conn), prepared(conn, "g-old", deps), deps)
    assert done.observation_id is not None and done.status == "inserted"
    assert conn.execute("SELECT state FROM perception.intake").fetchall() == [("done",)]
    assert n(conn, "model_output") == 0


# -- no deadlock ---------------------------------------------------------------------------------------------


def test_erase_ingest_and_expiry_together_finish(conn: psycopg.Connection, deps: live.Deps) -> None:
    """An erase job, the loop's stores and the retention's expiry, all at once: every one ends (no lock
    cycle: the erase holds `pisa:erase` then PERCEPTION, the others PERCEPTION alone)."""
    on(conn, NOW - timedelta(days=60))
    for i in range(6):
        synced(conn, f"g{i}", sent=OLD + timedelta(minutes=i), fetched=NOW - timedelta(minutes=10 - i))
    admit(conn)
    items = [prepared(conn, f"g{i}", deps) for i in range(6)]
    url = url_of(conn)
    erase_id = job(conn, "mail", BEFORE)
    errors: list[BaseException] = []
    start = threading.Barrier(3)

    def guarded(work: Any) -> Any:
        def body() -> None:
            try:
                start.wait(10)
                work()
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        return body

    def stores() -> None:
        for p in items:
            ingest(url, p, deps)

    def expiry() -> None:
        with psycopg.connect(url, autocommit=True) as c:
            for _ in range(3):
                c.execute("SELECT pg_advisory_lock(%s)", (locks.PERCEPTION,))
                try:
                    expire.run(
                        c, NOW, profile=deps.profile, retention=deps.catalog.retention, types=deps.types,
                        rule=deps.rule, blobs=deps.blobs, disconnected=frozenset(),
                    )  # fmt: skip
                finally:
                    c.execute("SELECT pg_advisory_unlock(%s)", (locks.PERCEPTION,))

    threads = [
        threading.Thread(target=guarded(w)) for w in (lambda: run_job(url, erase_id, deps), stores, expiry)
    ]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert not any(t.is_alive() for t in threads), "a deadlock: a thread did not finish"
    assert not errors, errors
    assert state(conn, erase_id) == "done"
    assert derived(conn) == dict.fromkeys(DERIVED, 0)
