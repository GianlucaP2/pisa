"""A drawing pisa showed, read again by its id (`GET /v1/drawings/{id}`, contract 2.16) as the MCP Apps view.
Owner-wide: the server is one user's, so any of his paired devices reads it. It is kept with its conversation
alone (its retention, its erase family): once pruned it is nowhere, and reads `not_found`."""

import uuid
from typing import Any

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from pisa.domain import drawing as rules
from pisa.domain.errors import PisaError
from pisa.services import a2ui

GONE = "This drawing is no longer here."


async def view(pool: AsyncConnectionPool[AsyncConnection], drawing_id: str) -> dict[str, Any]:
    """The kept drawing's view; 404 `not_found` for one that is gone or never was."""
    gone = PisaError("not_found", GONE, "")
    try:
        key = uuid.UUID(drawing_id)
    except ValueError:
        raise gone from None
    async with pool.connection() as conn:
        row = await (
            await conn.execute(
                "SELECT title, summary, kind, html, data, basis FROM drawings WHERE id = %s", (key,)
            )
        ).fetchone()
    if row is None:
        raise gone
    title, summary, kind, html, data, basis = row
    return a2ui.mcp_app_from_drawing(
        # stored unsealed, as the talk keeps it: sealed again here, as every time a drawing is sent
        {"drawing_id": str(key), "title": title, "summary": summary, "kind": kind, "html": rules.seal(html),
         "data": data, "basis": basis, "libraries": rules.libraries(html)}
    )  # fmt: skip
