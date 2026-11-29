"""The daily request counter of Google's Workspace MCP servers.

Google's Standard Tier allows 5,000 requests a day per Cloud project and per product (Gmail, Calendar); a
`tools/call` is one request, except the ones weighed below. The day ends at midnight Pacific time. The count
lives in `app_settings` (one key per product), moved in one statement, so two processes never lose a count.

Reads stop at 90 % of the day (what is left is for the writes the user asked for); a write is counted and
never refused here. A refused read raises `DailyLimit`, which the sync records as its error and waits out.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Literal
from zoneinfo import ZoneInfo

from psycopg_pool import AsyncConnectionPool

from pisa.connectors.google.errors import ConnectorError
from pisa.logging import get_logger

Product = Literal["gmail", "calendar"]
LOG_EVERY = 250  # the count is logged each time it passes a multiple of this (numbers only)
_log = get_logger("pisa.google.budget")

DAILY_REQUESTS = 5_000
READ_SHARE = 0.9  # reads defer from here
RESET_ZONE = ZoneInfo("America/Los_Angeles")
KEY = "google_mcp_budget:"  # + the product: {"day": ISO date in Pacific time, "used": n}

# What a call counts against the day: the tools that count for more than one (Google's quota pages).
COSTS: dict[str, int] = {"search_threads": 10, "list_drafts": 10, "delete_event": 10}

LIMIT_TEXT = {
    "gmail": "Google's daily limit for the Gmail connection is used up. Pisa will pick it up tomorrow.",
    "calendar": "Google's daily limit for the Calendar connection is used up. Pisa will pick it up tomorrow.",
}


class DailyLimit(ConnectorError):
    """The day's requests are spent (for reads, 90 % of them): the sync waits for the next day."""

    def __init__(self, product: Product) -> None:
        super().__init__(LIMIT_TEXT[product], 429)


def cost_of(tool: str) -> int:
    return COSTS.get(tool, 1)


def day_of(now: datetime) -> str:
    """The quota day `now` falls in: the date in Pacific time."""
    return now.astimezone(RESET_ZONE).date().isoformat()


class McpBudget:
    def __init__(
        self,
        pool: AsyncConnectionPool,
        product: Product,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._pool = pool
        self._product: Product = product
        self._clock = clock

    async def charge(self, tool: str, *, write: bool = False) -> None:
        """Count one call of `tool` before it is made. A read that would pass 90 % of the day raises
        `DailyLimit` and is not counted; a write is always counted."""
        cost = cost_of(tool)
        cap = 10**9 if write else int(DAILY_REQUESTS * READ_SHARE)
        day = day_of(self._clock())
        async with self._pool.connection() as conn:
            row = await (
                await conn.execute(
                    "INSERT INTO app_settings (key, value, updated_at) "
                    "SELECT %(key)s, jsonb_build_object('day', %(day)s::text, 'used', %(cost)s::int), now() "
                    "WHERE %(cost)s::int <= %(cap)s::int "
                    "ON CONFLICT (key) DO UPDATE SET value = "
                    "jsonb_build_object('day', %(day)s::text, 'used', "
                    "CASE WHEN app_settings.value->>'day' = %(day)s::text "
                    "THEN (app_settings.value->>'used')::int ELSE 0 END + %(cost)s::int), "
                    "updated_at = now() "
                    "WHERE (CASE WHEN app_settings.value->>'day' = %(day)s::text "
                    "THEN (app_settings.value->>'used')::int ELSE 0 END) + %(cost)s::int <= %(cap)s::int "
                    "RETURNING (value->>'used')::int",
                    {"key": KEY + self._product, "day": day, "cost": cost, "cap": cap},
                )
            ).fetchone()
        if row is None:
            raise DailyLimit(self._product)
        used = int(row[0])
        if used // LOG_EVERY != (used - cost) // LOG_EVERY:  # the real usage, as numbers only
            _log.info("google_mcp_usage", product=self._product, used=used, daily=DAILY_REQUESTS)

    async def used(self) -> int:
        """Today's count (0 for a new day)."""
        async with self._pool.connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT value->>'day', (value->>'used')::int FROM app_settings WHERE key = %s",
                    (KEY + self._product,),
                )
            ).fetchone()
        return int(row[1]) if row and row[0] == day_of(self._clock()) else 0
