"""A watchdog so Gmail sync can never starve silently: over Google's MCP server (no change feed), hourly, one
listing of the last day's threads (one page, 50 threads, 10 quota units) against the threads pisa holds.

Threads Gmail lists and pisa does not hold, still unheld at two checks in a row, while pisa stored no mail
for 6 hours, set the state `gmail_stalled` (app_settings): `{since, unheld_threads, hours}`, counts and times
only, never an id or a word of a mail. It clears on the next stored mail (`fetched_at` after `since`), at the
next check, and `stalled_now` reads it live (the doctor, `/readyz`), so it never shows stale. Over REST
(`history.list`) it does nothing. It only says; it never fixes the poll.

Two more causes set the same state, with `cause` (a code): `short`, the poll's listing was short
(`google_sync.SHORT_KEY`) at `SHORT_IN_A_ROW` polls in a row (a server that ignores the paging: the newest
mail still comes, the rest never does); `baseline`, the last 7 days stored under `BASELINE_SHARE` of the
weekly rate of the 28 days before, when those days stored at least `BASELINE_MIN_DAILY` a day. Stored mail
alone does not clear these: `short` takes a whole listing (no short streak) and mail stored since.
`baseline` keeps the weekly rate it was said against (`expected`): while it is set, each check measures the
week against that kept rate, not the 28 days before (they fill with the low days themselves), and it clears
once a week stores `BASELINE_SHARE` of it, after a whole listing. A cleared `baseline` is not said again for
`BASELINE_QUIET` (the week it measures refills first).

`withheld`: the poll's last whole listing said Gmail left threads out (`google_sync.OMITTED_KEY`, security
or DLP filters: never fetchable), the state keeps the counts above zero per reason code (`withheld`).
Stored mail does not clear it (mail may trickle in while the rest is held back): the next whole listing
with none left out does, live in `stalled_now` and at the next check.

`approval_waiting`: a Google question for Gmail waits unanswered in the app (Google's approval prompt, or
pisa's own 90-day re-check: `google_prompts`). While one waits the check lists nothing (the read would only
meet the prompt again, or the reads are stopped). Stored mail does not clear it: a whole listing stored
after it was said (`OMITTED_KEY`'s `at`) with none left out, while no question waits, does (one that still
leaves threads out makes it `withheld`), live in `stalled_now` and at the next check.

Which cause is said, at each check (the precedence): `unheld` (threads listed and still not held), then
`approval_waiting` (a question waits: nothing new can be read), then `withheld` (Gmail names why), then
`short`, then `baseline` (inferred from counts alone). `short` and `baseline`, once said, stay the cause
until they clear, except that `approval_waiting` and `withheld` replace them; a cleared `withheld` leaves
`BASELINE_QUIET` as it was (only a cleared `baseline` starts it).

`stalled_now` also carries `omitted`, the reason codes above zero of the threads the poll's last whole
listing said Gmail left out, read live, never stored with the state.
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
from pisa.services.google_sync import OMITTED_KEY, SHORT_KEY

# app_settings: {since, unheld_threads, hours}, and with a `cause`, `short` {checks} or `baseline` {week,
# expected: the weekly rate kept from when it was said} or `withheld` {withheld: {reason code: count}} or
# `approval_waiting`; absent: not stalled
STATE_KEY = "gmail_stalled"
CHECK_KEY = "gmail_watchdog_check"  # app_settings: the last check's {at, first, streak, digests}
QUERY = "newer_than:1d -in:trash -in:drafts -in:chats"
CHECKS_IN_A_ROW = 2
SILENT_FOR = timedelta(hours=6)
SHORT_IN_A_ROW = 3  # polls whose listing was short, in a row
WEEK, BASELINE_DAYS = timedelta(days=7), 28
BASELINE_SHARE = 0.25  # the week under this share of the weekly rate before it
BASELINE_MIN_DAILY = 5  # mails stored a day over the 28 days, or no baseline
BASELINE_QUIET = timedelta(days=7)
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


# a Google question for Gmail waits in the app: since when (NULL: none)
WAITING_SQL = "SELECT min(created_at) FROM google_prompts WHERE product = 'gmail' AND answered_at IS NULL"


def _listed_since(omitted_row: object, since: object) -> bool:
    """The poll stored a whole listing (`OMITTED_KEY`) after the state was said."""
    at = omitted_row.get("at") if isinstance(omitted_row, dict) else None
    if not at:
        return False
    now = datetime.now(UTC)
    return _moment(at, now) > _moment(since, now)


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
        row = await (
            await conn.execute(
                "SELECT max(fetched_at), count(*) FILTER (WHERE fetched_at >= %s), "
                "count(*) FILTER (WHERE fetched_at >= %s AND fetched_at < %s) FROM email_messages",
                (now - WEEK, now - WEEK - timedelta(days=BASELINE_DAYS), now - WEEK),
            )
        ).fetchone()
        last: datetime | None = row[0] if row else None
        week, before = (int(row[1]), int(row[2])) if row else (0, 0)
        state = await get_setting(conn, STATE_KEY)
        check = await get_setting(conn, CHECK_KEY) or {}
        streak_row = await get_setting(conn, SHORT_KEY)
        short = int(streak_row.get("streak") or 0) if isinstance(streak_row, dict) else 0
        listing = await get_setting(conn, OMITTED_KEY) or {}
        withheld = _above_zero(listing.get("omitted"))
        asked = await (await conn.execute(WAITING_SQL)).fetchone()
        waiting = asked is not None and asked[0] is not None
        listed_whole = not state or not state.get("cause") or short == 0  # a cause needs a whole listing
        kept_rate = int(state.get("expected") or 0) if state and state.get("cause") == "baseline" else None
        if state and state.get("cause") == "approval_waiting":  # answered, then a whole listing, none out
            over = not waiting and not withheld and _listed_since(listing, state.get("since"))
        elif state and state.get("cause") == "withheld":  # a whole listing with none left out
            over = not withheld
        elif kept_rate is not None:  # stored mail is not enough: a week back at a share of the kept rate
            over = listed_whole and week >= BASELINE_SHARE * kept_rate
        else:
            stored = last is not None and last > _moment((state or {}).get("since"), now)
            over = bool(state) and listed_whole and stored
        if state and over:
            await delete_setting(conn, STATE_KEY, CHECK_KEY)  # mail stored, or the week back: it is over
            quiet = {"baseline_after": (now + BASELINE_QUIET).isoformat()}
            check = quiet if state.get("cause") == "baseline" else {}
            if check:
                await set_setting(conn, CHECK_KEY, Jsonb(check))
            state, kept_rate = None, None
            _log.info("gmail_watchdog", cleared=1)
        if waiting:  # nothing new can be read: no listing (unheld threads, once said, still come first)
            if not (state and not state.get("cause")):
                hours = int((now - (last or now)).total_seconds() // 3600)
                since = state.get("since") if state else now.isoformat()
                state = {"since": since, "unheld_threads": 0, "hours": hours, "cause": "approval_waiting"}
                await set_setting(conn, STATE_KEY, Jsonb(state))
            _log.info("gmail_watchdog", waiting=1, stalled=1)
            return WatchResult(ran=True, stalled=True)
    if await google.prompts.reads_stopped("gmail"):  # the person said no to the re-check: no reads
        return WatchResult(ran=False, stalled=bool(state))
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
        kept = {"baseline_after": check["baseline_after"]} if check.get("baseline_after") else {}
        await set_setting(
            conn,
            CHECK_KEY,
            Jsonb(
                {"at": now.isoformat(), "first": first.isoformat(), "streak": streak, "digests": digests}
                | kept
            ),
        )
        silent = now - (last if last is not None else first)
        weekly_before = before * 7 // BASELINE_DAYS
        low = kept_rate is not None or (  # a kept rate: still under its share (else it cleared above)
            before >= BASELINE_MIN_DAILY * BASELINE_DAYS
            and week < BASELINE_SHARE * before * 7 / BASELINE_DAYS
            and now >= _moment(check.get("baseline_after"), now)
        )
        if streak >= CHECKS_IN_A_ROW and silent >= SILENT_FOR:
            cause: str | None = "unheld"  # kept as no cause: it clears on the next stored mail
        elif withheld:
            cause = "withheld"
        elif short >= SHORT_IN_A_ROW:
            cause = "short"
        else:
            cause = "baseline" if low else None
        if cause:
            since = state.get("since") if state else now.isoformat()
            hours = int(silent.total_seconds() // 3600)
            value: dict[str, Any] = {"since": since, "unheld_threads": len(unheld), "hours": hours}
            replaced = cause == "withheld" or (state or {}).get("cause") == "approval_waiting"
            kept_cause = cause if replaced else state.get("cause") if state else cause
            if kept_cause not in (None, "unheld"):
                value["cause"] = kept_cause
            if value.get("cause") == "short":  # the numbers its words say (counts only)
                value["checks"] = short
            elif value.get("cause") == "baseline":
                expected = kept_rate if kept_rate is not None else round(before * 7 / BASELINE_DAYS)
                value |= {"week": week, "expected": expected}
            elif value.get("cause") == "withheld":
                value["withheld"] = withheld
            await set_setting(conn, STATE_KEY, Jsonb(value))
            state = value
    _log.info(
        "gmail_watchdog", listed=len(listed), unheld=len(unheld), streak=streak, short=short, week=week,
        weekly_before=weekly_before, stalled=int(bool(state)),
    )  # fmt: skip
    return WatchResult(ran=True, stalled=bool(state), unheld=len(unheld))


def stalled_now(conn: psycopg.Connection[Any]) -> dict[str, Any] | None:
    """The state, read live (the doctor, `/readyz`): None once pisa has stored mail since it was set (for a
    `cause` of its own, also after a whole listing: no short streak; never for `baseline`, which only the
    check clears, on a week back at a share of its kept rate, nor for `withheld`, None once the last whole
    listing left none out, nor for `approval_waiting`, see below), or when it was never set or the table is
    not there.
    A Google question for Gmail waiting in the app makes it `approval_waiting` at once (no check needed),
    over any cause but `unheld`; once none waits, `approval_waiting` reads `withheld` while the last whole
    listing leaves threads out, and None once a whole listing after it left none out.
    With `omitted` ({reason code: count}, those above zero) when the poll's last whole listing said
    Gmail left threads out (`omitted_now`)."""
    try:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = %s AND NOT (EXISTS (SELECT 1 FROM email_messages "
            "WHERE fetched_at > (app_settings.value->>'since')::timestamptz) AND (value->>'cause' IS NULL OR "
            "(value->>'cause' NOT IN ('baseline', 'withheld', 'approval_waiting') AND "
            "COALESCE((SELECT (s.value->>'streak')::int FROM app_settings s WHERE s.key = %s), 0) = 0)))",
            (STATE_KEY, SHORT_KEY),
        ).fetchone()
        asked = conn.execute(WAITING_SQL).fetchone()
        listing = conn.execute("SELECT value FROM app_settings WHERE key = %s", (OMITTED_KEY,)).fetchone()
    except psycopg.Error:
        return None
    state: dict[str, Any] | None = dict(row[0]) if row else None
    waiting_since = asked[0] if asked else None
    omitted = omitted_now(conn)
    if waiting_since is not None and not (state is not None and not state.get("cause")):
        since = state.get("since") if state else waiting_since.isoformat()
        state = (state or {"unheld_threads": 0, "hours": 0}) | {"since": since, "cause": "approval_waiting"}
    elif state is not None and state.get("cause") == "approval_waiting":
        if omitted:
            state["cause"] = "withheld"
        elif _listed_since(listing[0] if listing else None, state.get("since")):
            return None
    if state is None:
        return None
    if state.get("cause") == "withheld" and not omitted:
        return None
    if omitted:
        state["omitted"] = omitted
    return state


def omitted_now(conn: psycopg.Connection[Any]) -> dict[str, int]:
    """The threads the poll's last whole listing said Gmail left out, per reason code, those above zero
    (`google_sync.OMITTED_KEY`); empty when none, or when it cannot be read."""
    try:
        row = conn.execute(
            "SELECT value->'omitted' FROM app_settings WHERE key = %s", (OMITTED_KEY,)
        ).fetchone()
    except psycopg.Error:
        return {}
    return _above_zero(row[0] if row else None)


def _above_zero(counts: object) -> dict[str, int]:
    """{reason code: count} of a stored listing's omitted threads, those above zero; empty if malformed."""
    if not isinstance(counts, dict):
        return {}
    return {str(k): v for k, v in counts.items() if type(v) is int and v > 0}
