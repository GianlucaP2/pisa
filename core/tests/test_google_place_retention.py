"""What pisa keeps of a Google place (D-183): its `place_id` long-term, its coordinates 30 days at most.

The purge is the places prune of the periodic job (`pisa.services.maintenance.prune_places`): it nulls
`lat` and
`lon` of a Google row older than 30 days and leaves the `place_id`; the place is found again when it is
needed.
A row with no clock of its own (`coords_at` missing) is never kept for good. Another source's coordinates
(the phone, OpenStreetMap) are not Google's and stay.
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import psycopg

from pisa.services.places import prune
from tests.conftest import dsn
from tests.places_env import PlaceEnv, run_places
from tests.places_fake import FakePlaces

NOW = datetime(2026, 10, 20, 11, 0, tzinfo=UTC)


def add_place(
    db: psycopg.Connection, name: str, source: str | None, at: datetime | None, google_id: str | None
) -> uuid.UUID:
    place = uuid.uuid4()
    db.execute(
        "INSERT INTO places (id, name, lat, lon, coords_source, coords_at, google_place_id, created_at, "
        "updated_at) VALUES (%s, %s, 45.46, 9.19, %s, %s, %s, %s, %s)",
        (place, name, source, at, google_id, NOW, NOW),
    )
    return place


def sweep(db: psycopg.Connection, now: datetime) -> dict[str, int]:
    async def go() -> dict[str, int]:
        async with await psycopg.AsyncConnection.connect(dsn(db), autocommit=True) as conn:
            return await prune(conn, now)

    return asyncio.run(go())


def row(db: psycopg.Connection, place: uuid.UUID) -> tuple[float | None, float | None, str | None]:
    found = db.execute("SELECT lat, lon, google_place_id FROM places WHERE id = %s", (place,)).fetchone()
    assert found is not None
    return found


def test_google_coordinates_go_at_30_days_and_the_place_id_stays(db) -> None:  # type: ignore[no-untyped-def]
    young = add_place(db, "Giovane", "google", NOW - timedelta(days=29, hours=23), "ChIJyoung000001")
    old = add_place(db, "Vecchio", "google", NOW - timedelta(days=30, minutes=1), "ChIJold00000001")
    sweep(db, NOW)
    assert row(db, young) == (45.46, 9.19, "ChIJyoung000001")
    assert row(db, old) == (None, None, "ChIJold00000001")  # coordinates gone, place_id kept
    sweep(db, NOW + timedelta(hours=2))  # a little more: the young one goes too
    assert row(db, young) == (None, None, "ChIJyoung000001")


def test_a_google_row_with_no_clock_is_not_kept_for_good(db) -> None:  # type: ignore[no-untyped-def]
    clockless = add_place(db, "Senza data", "google", None, "ChIJnoclock00001")
    sweep(db, NOW)
    assert row(db, clockless) == (None, None, "ChIJnoclock00001")


def test_other_sources_coordinates_are_not_googles_to_purge(db) -> None:  # type: ignore[no-untyped-def]
    phone = add_place(db, "Dal telefono", "phone", NOW - timedelta(days=90), None)
    osm = add_place(db, "Da OSM", "osm", NOW - timedelta(days=90), None)
    sweep(db, NOW)
    assert row(db, phone)[:2] == (45.46, 9.19) and row(db, osm)[:2] == (45.46, 9.19)


def test_the_job_runs_the_purge(db, app_settings) -> None:  # type: ignore[no-untyped-def]
    from pisa.services.maintenance import prune_places

    old = add_place(db, "Vecchio", "google", NOW - timedelta(days=31), "ChIJold00000002")
    counts = asyncio.run(prune_places(app_settings, NOW))
    assert counts["google_coords"] == 1 and row(db, old)[:2] == (None, None)


def test_a_purged_place_is_found_again_when_it_is_needed(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """Its `place_id` is what lasts: with the coordinates gone, a search puts them back for 30 more days."""

    async def go(env: PlaceEnv) -> tuple[float, float]:
        [found] = await env.places.search("Trattoria da Mario", near=None, limit=1, provider="google")
        place = uuid.UUID(found["id"])
        async with env.pool.connection() as conn:
            await conn.execute("UPDATE places SET lat = NULL, lon = NULL WHERE id = %s", (place,))
        return await env.places.coords(place)

    lat, lon = run_places(db, secrets_key, FakePlaces(), NOW, go, keys=("google",))
    assert (lat, lon) == (45.465, 9.094)
    [(source, at)] = db.execute("SELECT coords_source, coords_at FROM places").fetchall()
    assert source == "google" and at == NOW
