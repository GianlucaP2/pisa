"""Google's place details are never kept (D-183, A1's ruling): the card, the details and the sheet are read
from Google each time a place is opened. What lasts is the `place_id` and the coordinates (30 days).

The database check reads every row of every table as text and looks for what only a Details call brings: the
phone, the website, the reviews, Google's summaries and the photo credits and names. The tables and columns
that hold Google's search fields (`places.name`, `category`, `address`, `lat`, `lon`, `google_place_id`,
`coords_*`) are the identity pisa labels a place with; they are not details."""

import uuid
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg import sql

from tests.places_env import PlaceEnv, run_places
from tests.research_world import ResearchWorld

NOW = datetime(2026, 10, 20, 11, 0, tzinfo=UTC)

# only a Details call brings these (tests/research_world.py, the Osteria sul Ponte)
DETAILS_ONLY = (
    "osteriasulponte.example.it",  # the website
    "Terrazza proprio sul Naviglio",  # a review
    "Riepilogo creato con Gemini",  # Google's summary disclosure
    "La terrazza sul canale al tramonto",  # Google's review summary
    "Autore 0",  # a photo's credit
    "ph0abcd",  # a photo's name
    "maps.google.com/?cid=",  # the link to Google Maps
)


def everything_stored(db: psycopg.Connection) -> str:
    tables = [
        r[0]
        for r in db.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'schema_migrations'"
        ).fetchall()
    ]
    parts = []
    for table in tables:
        query = sql.SQL("SELECT t::text FROM {} t").format(sql.Identifier(table))
        for (text,) in db.execute(query).fetchall():
            parts.append(text)
    return "\n".join(parts)


def test_every_open_reads_google_again(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    world = ResearchWorld()

    async def go(env: PlaceEnv) -> None:
        [first] = await env.places.search("osteria naviglio", near=None, limit=1, provider="google")
        place = uuid.UUID(first["id"])
        await env.places.card(place, reviews=False, travel=False)
        await env.places.card(place, reviews=False, travel=False)
        assert world.routes("google.details") == ["google.details"] * 2  # a second open, a second call
        await env.places.detail_sheet(place)
        await env.places.detail_sheet(place)
        assert world.routes("google.details") == ["google.details"] * 4

    run_places(db, secrets_key, world, NOW, go, keys=("google",))


def test_no_google_detail_is_stored_but_the_place_id_and_the_coordinates(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    world = ResearchWorld()

    async def go(env: PlaceEnv) -> uuid.UUID:
        [first] = await env.places.search("osteria naviglio", near=None, limit=1, provider="google")
        place = uuid.UUID(first["id"])
        await env.places.card(place, reviews=True, travel=False)
        sheet = await env.places.detail_sheet(place)
        assert sheet["website"] and sheet["reviews"] and sheet["photos"]  # the sheet had them
        await env.places.photo(place, 0, 800)
        return place

    place = run_places(db, secrets_key, world, NOW, go, keys=("google",))
    assert db.execute("SELECT count(*) FROM place_cache").fetchone() == (0,)  # every column of it
    stored = everything_stored(db)
    for needle in DETAILS_ONLY:
        assert needle not in stored, needle
    row: Any = db.execute(
        "SELECT google_place_id, lat, lon, coords_source, coords_at FROM places WHERE id = %s", (place,)
    ).fetchone()
    assert row[0] == "ChIJpontenaviglio01" and row[1] is not None and row[3] == "google" and row[4] == NOW
