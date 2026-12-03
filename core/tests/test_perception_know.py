"""First known (A1's W9 ruling 2, migration 0021): the product's own writers stamp `expectation.known_at`
with the caller's valid-time instant, as the simulator once did alone. The ingest (`execute`, `execute_record`
through it) stamps what the item derived; the night's pass (`copass.nightly`) stamps what it derived; neither
reads a server clock, a later instant never moves an earlier stamp, and a caller that gives no instant stamps
nothing."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest

from pisa.perception.store import copass
from pisa.perception.store.blobs import BlobStore
from pisa.perception.tools.executor import execute
from tests.perception_examples import FAKE_ROOT_SECRET
from tests.test_perception_copass import MAPS, RECORDS, TYPES, passes
from tests.test_perception_expectations import fresh_store, order_mail, order_plan

ARRIVED = datetime(2026, 11, 12, 9, tzinfo=UTC)  # the order reaches the store
NIGHT = datetime(2026, 11, 13, 0, tzinfo=UTC)  # the end of that user's day, in the zone the caller gives


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    with fresh_store(test_database_url, "_know") as c:
        yield c


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)


def ingest_order(
    conn: psycopg.Connection,
    blobs: BlobStore,
    known: datetime | None,
    subject: str = "<o1@lumen-oak.example>",
) -> None:
    obs = order_mail(subject)
    ex = execute(
        conn, obs, order_plan(obs), types=TYPES, gate=passes, blobs=blobs, owner_zone="Europe/Rome",
        field_maps=MAPS, known=known,
    )  # fmt: skip
    assert ex.ingest.status == "inserted" and not ex.refusals


def stamps(conn: psycopg.Connection) -> list[Any]:
    return [r[0] for r in conn.execute("SELECT known_at FROM perception.expectation ORDER BY id").fetchall()]


def test_the_ingest_stamps_what_the_item_derived_with_the_instant_it_was_given(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    ingest_order(conn, blobs, ARRIVED)
    got = stamps(conn)
    assert got, "the order should derive its waits"
    assert set(got) == {ARRIVED}


def test_a_later_item_does_not_move_an_earlier_stamp(conn: psycopg.Connection, blobs: BlobStore) -> None:
    ingest_order(conn, blobs, ARRIVED)
    first = stamps(conn)
    ingest_order(conn, blobs, ARRIVED + timedelta(days=2), subject="<o2@lumen-oak.example>")
    assert [s for s in stamps(conn) if s == ARRIVED] and set(first) == {ARRIVED}
    assert set(stamps(conn)) <= {ARRIVED, ARRIVED + timedelta(days=2)}


def test_with_no_instant_nothing_is_stamped_and_no_clock_is_read(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    ingest_order(conn, blobs, None)
    got = stamps(conn)
    assert got and set(got) == {None}


def test_the_night_stamps_what_it_finds_unstamped_at_its_own_instant(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    ingest_order(conn, blobs, None)
    with conn.transaction():
        copass.nightly(conn, corroboration="strict", records=RECORDS, types=TYPES, known=NIGHT)
    assert set(stamps(conn)) == {NIGHT}


def test_a_night_with_no_instant_stamps_nothing(conn: psycopg.Connection, blobs: BlobStore) -> None:
    ingest_order(conn, blobs, None)
    with conn.transaction():
        copass.nightly(conn, corroboration="strict", records=RECORDS, types=TYPES)
    assert set(stamps(conn)) == {None}


def test_the_night_keeps_the_stamp_the_ingest_gave(conn: psycopg.Connection, blobs: BlobStore) -> None:
    ingest_order(conn, blobs, ARRIVED)
    with conn.transaction():
        copass.nightly(conn, corroboration="strict", records=RECORDS, types=TYPES, known=NIGHT)
    assert set(stamps(conn)) == {ARRIVED}
