"""The expiry job's intake purge (`store.expire.purge_intake`): a done or skipped queue row holds a source id
and a code only, so it goes 30 days after it finished; pending and failed rows stay at any age; the count is
in the job's result, never a ref."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest

from pisa.perception.store import expire
from pisa.perception.store.blobs import BlobStore
from tests.perception_examples import FAKE_ROOT_SECRET
from tests.test_perception_copass import TYPES
from tests.test_perception_expectations import fresh_store
from tests.test_perception_expire import CATALOG, FULL, NO_ONE

NOW = datetime(2026, 12, 5, 3, tzinfo=UTC)
DAY = timedelta(days=1)


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    with fresh_store(test_database_url, "_intake_purge") as c:
        yield c


def put(conn: psycopg.Connection, ref: str, state: str, age_days: float) -> None:
    done = None if state in ("pending", "failed") else NOW - age_days * DAY
    conn.execute(
        "INSERT INTO perception.intake (sense, source_ref, sent_at, enqueued_at, state, code, done_at) "
        "VALUES ('mail', %s, %s, %s, %s, %s, %s)",
        (ref, NOW - (age_days + 1) * DAY, NOW - (age_days + 1) * DAY, state, "example_code", done),
    )


def refs(conn: psycopg.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT source_ref FROM perception.intake").fetchall()}


def test_done_and_skipped_rows_older_than_30_days_go_and_younger_stay(conn: psycopg.Connection) -> None:
    put(conn, "old-done", "done", 31)
    put(conn, "old-skipped", "skipped", 45)
    put(conn, "new-done", "done", 29)
    put(conn, "new-skipped", "skipped", 1)
    assert expire.purge_intake(conn, NOW) == 2
    assert refs(conn) == {"new-done", "new-skipped"}


def test_pending_and_failed_rows_stay_at_any_age(conn: psycopg.Connection) -> None:
    put(conn, "old-pending", "pending", 400)
    put(conn, "old-failed", "failed", 400)
    assert expire.purge_intake(conn, NOW) == 0
    assert refs(conn) == {"old-pending", "old-failed"}


def test_it_runs_in_batches_and_a_second_run_changes_nothing(conn: psycopg.Connection) -> None:
    for i in range(expire.INTAKE_BATCH * 2 + 3):
        put(conn, f"old-{i}", "done", 60)
    put(conn, "keep", "pending", 60)
    assert expire.purge_intake(conn, NOW) == expire.INTAKE_BATCH * 2 + 3
    assert refs(conn) == {"keep"}
    assert expire.purge_intake(conn, NOW) == 0


def test_the_job_counts_the_purge_without_a_ref(conn: psycopg.Connection, tmp_path: Path) -> None:
    put(conn, "old-done-ref-example", "done", 31)
    put(conn, "old-pending", "pending", 31)
    result = expire.run(
        conn, NOW, profile=FULL, retention=CATALOG.retention, types=TYPES, rule="strict",
        blobs=BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET), disconnected=NO_ONE,
    )  # fmt: skip
    assert result.columns["intake.purged"] == 1
    assert not any("ref" in key for key in result.columns)
    assert refs(conn) == {"old-pending"}
