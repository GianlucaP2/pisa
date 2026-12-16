"""An erase of their places (the location family) takes the cities pisa looked up where they were
(`place_cities`, a ~1 km cell each) before the date, and keeps the later ones. Synthetic cells only."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import psycopg

from pisa.domain import erase as erase_rules
from pisa.services import erase


def test_an_erase_of_places_takes_the_cities_looked_up_before_the_date(
    db: psycopg.Connection, app_settings: Any
) -> None:
    tz = app_settings.timezone
    now = datetime.now(UTC)
    cut = (now - timedelta(days=3)).astimezone(ZoneInfo(tz)).date()
    db.execute("DELETE FROM place_cities")
    for cell, at in (("c-old", now - timedelta(days=10)), ("c-new", now - timedelta(hours=1))):
        db.execute(
            "INSERT INTO place_cities (cell, lang, city, looked_up_at) VALUES (%s, 'it-IT', 'Città', %s)",
            (cell, at),
        )
    assert "place_cities" in {p.table for p in erase_rules.FAMILIES["places"]}

    async def run() -> dict[str, int]:
        async with await psycopg.AsyncConnection.connect(app_settings.database_url, autocommit=True) as conn:
            return (await erase.delete(conn, "places", cut, tz, now))[0]

    counts = asyncio.run(run())
    left = [r[0] for r in db.execute("SELECT cell FROM place_cities ORDER BY cell").fetchall()]
    assert counts["place_cities"] == 1
    assert left == ["c-new"]
