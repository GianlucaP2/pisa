"""A watchdog so Gmail sync can never starve silently: over Google's MCP server (no change feed), hourly, one
listing of the last day's threads (one page, 50 threads, 10 quota units) against the threads pisa holds.

Threads Gmail lists and pisa does not hold, still unheld at two checks in a row, while pisa stored no mail
for 6 hours, set the state `gmail_stalled` (app_settings): `{since, unheld_threads, hours}`, counts and times
only, never an id or a word of a mail. It clears on the next stored mail (`fetched_at` after `since`), at the
next check, and `stalled_now` reads it live (the doctor, `/readyz`), so it never shows stale. Over REST
(`history.list`) it does nothing. It only says; it never fixes the poll.
"""

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from pisa.connectors.google.errors import ConnectorError
from pisa.connectors.google.gmail_mcp import PAGE_SIZE, McpGmailSource
from pisa.db.settings import delete_setting, get_setting, set_setting
from pisa.domain.errors import PisaError
from pisa.logging import get_logger
from pisa.services.google import GoogleService, is_off

STATE_KEY = "gmail_stalled"  # app_settings: {since, unheld_threads, hours}; absent: not stalled
CHECK_KEY = "gmail_watchdog_check"  # app_settings: the last check's {at, first, streak, digests}
QUERY = "newer_than:1d -in:trash -in:drafts -in:chats"
CHECKS_IN_A_ROW = 2
SILENT_FOR = timedelta(hours=6)
_log = get_logger("pisa.gmail.watchdog")


@dataclass(frozen=True)
class WatchResult:
    ran: bool
    stalled: bool = False
    unheld: int = 0


def _digest(thread_id: str) -> str:
    """What the check keeps of a thread id between two checks: a short hash, so no id is stored."""
    return hashlib.sha256(thread_id.encode()).hexdigest()[:12]


def _moment(raw: object, default: datetime) -> datetime:
    try:
        return datetime.fromisoformat(str(raw))
    except ValueError:
        return default


async def watch(
    pool: AsyncConnectionPool,
    google: GoogleService,
    *,
    now: datetime | None = None,
    source: McpGmailSource | None = None,
) -> WatchResult:
    now = now or datetime.now(UTC)
    if google.transport != "mcp":
        return WatchResult(ran=False)
    async with pool.connection() as conn:
        account = await google.account(conn)
        off = await is_off(conn)
        if account is None or account.needs_reconnect or off:
            return WatchResult(ran=False)
        row = await (await conn.execute("SELECT max(fetched_at) FROM email_messages")).fetchone()
        last: datetime | None = row[0] if row else None
        state = await get_setting(conn, STATE_KEY)
        check = await get_setting(conn, CHECK_KEY) or {}
        if state and last is not None and last > _moment(state.get("since"), now):
            await delete_setting(conn, STATE_KEY, CHECK_KEY)  # mail was stored: the stall is over
            state, check = None, {}
            _log.info("gmail_watchdog", cleared=1)
    mail = source or google.gmail()
    if not isinstance(mail, McpGmailSource):
        return WatchResult(ran=False)
    try:
        listed = await mail._search(QUERY, PAGE_SIZE)  # the poll's own listing, one page
    except (ConnectorError, PisaError) as exc:
        _log.warning("gmail_watchdog_failed", cause=type(exc).__name__)
        return WatchResult(ran=True, stalled=bool(state))
    async with pool.connection() as conn:
        held = {
            str(r[0])
            for r in await (
                await conn.execute(
                    "SELECT DISTINCT thread_id FROM email_messages WHERE thread_id = ANY(%s)", (listed,)
                )
            ).fetchall()
        }
        unheld = [t for t in listed if t not in held]
        digests = sorted(_digest(t) for t in unheld)
        persisting = bool(set(digests) & set(check.get("digests") or ()))
        streak = int(check.get("streak") or 0) + 1 if persisting else (1 if unheld else 0)
        first = _moment(check.get("first"), now)
        await set_setting(
            conn,
            CHECK_KEY,
            Jsonb({"at": now.isoformat(), "first": first.isoformat(), "streak": streak, "digests": digests}),
        )
        silent = now - (last if last is not None else first)
        if streak >= CHECKS_IN_A_ROW and silent >= SILENT_FOR:
            since = state.get("since") if state else now.isoformat()
            hours = int(silent.total_seconds() // 3600)
            await set_setting(
                conn, STATE_KEY, Jsonb({"since": since, "unheld_threads": len(unheld), "hours": hours})
            )
            state = {"since": since}
    _log.info(
        "gmail_watchdog", listed=len(listed), unheld=len(unheld), streak=streak, stalled=int(bool(state))
    )
    return WatchResult(ran=True, stalled=bool(state), unheld=len(unheld))


def stalled_now(conn: psycopg.Connection[Any]) -> dict[str, int] | None:
    """The state, read live (the doctor, `/readyz`): None once pisa has stored mail since it was set, or when
    it was never set or the table is not there."""
    try:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = %s AND NOT EXISTS (SELECT 1 FROM email_messages "
            "WHERE fetched_at > (app_settings.value->>'since')::timestamptz)",
            (STATE_KEY,),
        ).fetchone()
    except psycopg.Error:
        return None
    return dict(row[0]) if row else None
