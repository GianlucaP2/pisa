"""The expiry job takes the PERCEPTION lock per batch, not for the whole run: between two batches another
session can take it (an ingest, an erase), and one batch is one transaction (all of it or none)."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest

from pisa.infra import locks
from pisa.perception.store import expire
from pisa.perception.store.blobs import BlobStore
from tests.conftest import dsn
from tests.perception_examples import FAKE_ROOT_SECRET
from tests.test_perception_expectations import fresh_store, ordered
from tests.test_perception_expire import CATALOG, FULL, NO_ONE, TYPES, n

LATER = datetime(2026, 11, 12, 8, tzinfo=UTC) + timedelta(days=31)


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    with fresh_store(test_database_url, "_expbatch") as c:
        yield c


class Spy(BlobStore):
    """`drain_pending` runs after each committed batch, outside a transaction: it asks whether a second
    session can take the lock at that moment."""

    other: psycopg.Connection
    free_between: list[bool]

    def drain_pending(self, conn: psycopg.Connection) -> int:
        row = self.other.execute("SELECT pg_try_advisory_lock(%s)", (locks.PERCEPTION,)).fetchone()
        got = bool(row and row[0])
        if got:
            self.other.execute("SELECT pg_advisory_unlock(%s)", (locks.PERCEPTION,))
        self.free_between.append(got)
        return super().drain_pending(conn)


def _run(conn: psycopg.Connection, blobs: BlobStore) -> expire.Expired:
    return expire.run(
        conn, LATER, profile=FULL, retention=CATALOG.retention, types=TYPES, rule="strict", blobs=blobs,
        disconnected=NO_ONE, lock=locks.PERCEPTION,
    )  # fmt: skip


def _two(conn: psycopg.Connection, blobs: BlobStore) -> None:
    ordered(conn, blobs, "<o1@lumen-oak.example>")
    ordered(conn, blobs, "<o2@lumen-oak.example>")
    assert n(conn, "SELECT count(*) FROM perception.observation WHERE purged_at IS NULL") == 2


def test_between_two_batches_another_session_can_take_the_lock(
    conn: psycopg.Connection, tmp_path: Path, test_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(expire, "BATCH", 1)
    spy = Spy(tmp_path / "blobs", FAKE_ROOT_SECRET)
    spy.free_between = []
    _two(conn, spy)
    spy.free_between.clear()
    with psycopg.connect(dsn(conn), autocommit=True) as other:
        spy.other = other
        done = _run(conn, spy)
    assert done.expired == 2
    assert len(spy.free_between) >= 2 and all(spy.free_between)


def test_a_batch_holds_the_lock_while_it_works(
    conn: psycopg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blobs = BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)
    _two(conn, blobs)
    held: list[bool] = []
    real = expire._apply

    with psycopg.connect(dsn(conn), autocommit=True) as other:

        def watch(*a: Any, **k: Any) -> bool:
            row = other.execute("SELECT pg_try_advisory_lock(%s)", (locks.PERCEPTION,)).fetchone()
            got = bool(row and row[0])
            if got:
                other.execute("SELECT pg_advisory_unlock(%s)", (locks.PERCEPTION,))
            held.append(not got)
            return real(*a, **k)

        monkeypatch.setattr(expire, "_apply", watch)
        _run(conn, blobs)
    assert held and all(held)


def test_a_batch_is_atomic(conn: psycopg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(expire, "BATCH", 2)
    blobs = BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)
    _two(conn, blobs)
    real, calls = expire._apply, []

    def boom(*a: Any, **k: Any) -> bool:
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("batch_failed")
        return real(*a, **k)

    monkeypatch.setattr(expire, "_apply", boom)
    with pytest.raises(RuntimeError):
        _run(conn, blobs)
    assert n(conn, "SELECT count(*) FROM perception.observation WHERE purged_at IS NULL") == 2
    assert n(conn, "SELECT count(*) FROM perception.part WHERE body IS NOT NULL") > 0
    monkeypatch.setattr(expire, "_apply", real)
    assert _run(conn, blobs).expired == 2  # the next run does the batch whole
