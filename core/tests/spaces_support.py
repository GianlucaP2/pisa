"""Shared by the spaces tests: a pool on the test database, the service at a fixed clock, and places rows
(a Google one, an OpenStreetMap one). Synthetic ids only."""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import psycopg

from pisa.services.spaces import SpaceFacts, SpaceService
from tests.conftest import dsn
from tests.owner import owner_at

NOW = datetime(2026, 12, 12, 9, tzinfo=UTC)


async def pool_of(db: psycopg.Connection) -> Any:
    from pisa.db.pool import open_pool

    pool = await open_pool(dsn(db), max_size=4)
    await pool.wait()
    return pool


def run(
    db: psycopg.Connection, body: Callable[[SpaceService], Awaitable[Any]], facts: SpaceFacts | None = None
) -> Any:
    async def go() -> Any:
        pool = await pool_of(db)
        try:
            return await body(SpaceService(pool, owner=owner_at(), clock=lambda: NOW, facts=facts))
        finally:
            await pool.close()

    return asyncio.run(go())


def place(db: psycopg.Connection, *, google: bool = True, lat: float = 43.771, lon: float = 11.254) -> str:
    """A place row: with a Google id (a Google place), or OpenStreetMap's only."""
    place_id = uuid.uuid4()
    db.execute(
        "INSERT INTO places (id, google_place_id, osm_id, lat, lon, coords_source, coords_at, created_at, "
        "updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (place_id, f"gid-{place_id.hex[:12]}" if google else None,
         None if google else f"node/{place_id.int % 99999}", lat, lon, "google" if google else "osm",
         NOW, NOW, NOW),
    )  # fmt: skip
    return str(place_id)
