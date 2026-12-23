"""Gmail and Calendar sync into the local caches (email_messages, calendars, calendar_events).

Gmail (every 2 min): the first run takes the last 7 days, at most 300 messages; then incremental from the
stored historyId; an expired history (404) means a full resync of the last 7 days.
Calendar (every 5 min): every calendar the user shows (selected), incremental with syncToken (410 → full
resync), window today - 1 day to today + 30 days. The window moves every day, so the first sync of a new day
is a full one (an unchanged event entering the window wouldn't come through the sync token).

After new mail, the threads it touched are read too (`sync_threads`): the messages of each thread that Pisa
doesn't hold yet, so sent mail and earlier replies are known. At most `THREAD_MESSAGES_MAX` messages of a
thread and `THREADS_PER_SYNC` threads a run; the rest wait for the next run or are marked truncated.

A run that can't get its advisory lock is skipped (another process is syncing). Failures are recorded on the
connector (status error + the real cause) and never raised to the scheduler.
"""

import contextlib
import math
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal, LiteralString
from zoneinfo import ZoneInfo

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from pisa.connectors.google.errors import ConnectorError
from pisa.connectors.google.gmail_mcp import McpGmailSource
from pisa.connectors.google.mcp import ApprovalRequired, GooglePrompt
from pisa.db.settings import delete_setting, get_setting, set_setting
from pisa.domain.calendar import CalendarEvent
from pisa.domain.errors import PisaError
from pisa.domain.mail import MailMessage
from pisa.domain.owner_model import OwnerModel
from pisa.infra import locks
from pisa.logging import get_logger
from pisa.ports.sources import CalendarSource, HistoryExpired, MailSource, SyncTokenExpired
from pisa.services import mail_hold, owner_identity, source_items
from pisa.services.google import GoogleService, is_off
from pisa.services.reader import note_hidden

FIRST_SYNC_DAYS = 7
FIRST_SYNC_MAX_MESSAGES = 300
FIRST_SYNC_BATCH = 25  # messages per round: a first sync goes on over rounds, within a low Gmail quota
# {"account", "point", "erased"}: the history point a first sync started from, and the ids its rounds fetched
# and did not store (before the erase floor), so that no round fetches them again; gone once the week is in
FIRST_SYNC_KEY = "gmail_first_sync"
# {"account", "threads": {thread id: fingerprint}}: what the MCP poll's last listing said of each thread
# (`McpGmailSource.seen`), saved with the cursor; at most `gmail_mcp.SEEN_MAX` threads
LISTING_KEY = "gmail_mcp_listing"
# {"account"}: the MCP poll has listed the whole week once (`McpGmailSource.catchup`), or a first sync did.
# Without it, the poll lists the week: the mail the `after:` poll of 0.1.14 lost comes back (once).
CATCHUP_KEY = "gmail_mcp_catchup_done"
# {"streak"}: the MCP polls in a row whose listing was short (`McpGmailSource.short`); 0 after a whole one.
# The watchdog says `gmail_stalled` at `gmail_watchdog.SHORT_IN_A_ROW`. A count only.
SHORT_KEY = "gmail_mcp_short"
# {"omitted": {reason code: count}, "at"}: the threads the MCP poll's last whole listing said it left out
# (`McpGmailSource.omitted`, security or DLP filters: never fetched), replaced by each whole listing; the
# doctor and the watchdog's `stalled_now` say them. Codes and counts only.
OMITTED_KEY = "gmail_mcp_omitted"
# {"from"}: armed at the first listing that left threads out (or Google's first held read); then, once
# `reach_back` ran, {"from", "done": true, "at", and its counts: days, windows, listed, short, capped,
# added}. The one-time catch-up after a withheld period: once a whole listing leaves nothing out and no
# Google question for Gmail waits, the poll reaches back to `from` (or the watchdog's withheld or
# approval_waiting stall's start, the earlier), at most `gmail_mcp.REACH_BACK_DAYS_MAX` days. Once done, a
# later withheld period does not arm it again. Counts and times only.
ACCESS_CATCHUP_KEY = "gmail_mcp_access_catchup"
# {"account", "threads": {thread id: {"mark", "cut", "context"}}}: the threads whose `get_thread` waits for
# the person's answer, each with its listing fingerprint (null: marked already), the day from which the pass
# takes mail as new (null: all of it), and whether all of it is only context (`sync_threads`)
ASKED_KEY = "gmail_mcp_asked"
# {"account", "threads": [thread ids], "failed": [thread ids]}: touched threads `sync_threads` has not read
# yet (past the run's cap, unreadable this time, or Google asked); the cursor has moved past their new mail:
# the next pass reads them, those that failed to read after the others (`failed`: the oldest failure first)
THREADS_DUE_KEY = "gmail_threads_due"
STALL_KEY = "gmail_stalled"  # the watchdog's state (`gmail_watchdog.STATE_KEY`, which imports this module)
THREAD_MESSAGES_MAX = 20  # messages fetched per thread in one run (the newest unknown ones)
THREADS_PER_SYNC = 50  # threads read per run (the newest first); the rest wait for the next run
WINDOW_DAYS_BEFORE = 1
WINDOW_DAYS_AFTER = 30
_LOCK_GMAIL = locks.GMAIL_SYNC
_LOCK_CALENDAR = locks.CALENDAR_SYNC
_log = get_logger("pisa.google.sync")


def _cause(exc: ConnectorError | PisaError) -> dict[str, object]:
    """What a sync failure logs: its class and its code or HTTP status, never its message (a calendar or mail
    error may quote an event or a message)."""
    if isinstance(exc, PisaError):
        return {"cause": type(exc).__name__, "code": exc.code}
    return {"cause": type(exc).__name__, "status": exc.status, "auth": exc.auth}


@dataclass(frozen=True)
class SyncResult:
    ran: bool
    changed: int = 0
    error: str | None = None


@contextlib.asynccontextmanager
async def _try_lock(pool: AsyncConnectionPool, key: int) -> AsyncIterator[bool]:
    async with pool.connection() as conn:
        row = await (await conn.execute("SELECT pg_try_advisory_lock(%s)", (key,))).fetchone()
        got = bool(row and row[0])
        try:
            yield got
        finally:
            if got:
                await conn.execute("SELECT pg_advisory_unlock(%s)", (key,))


async def _record_failure(
    pool: AsyncConnectionPool,
    google: GoogleService,
    source: Literal["gmail", "calendar"],
    exc: ConnectorError | PisaError,
    now: datetime | None = None,
) -> None:
    if isinstance(exc, ApprovalRequired):  # Google's prompt for a background read: paused, never answered
        await google.prompts.held(source, exc)
        if source == "gmail":
            async with pool.connection() as conn:
                await _arm_access_catchup(conn, now or datetime.now(UTC))
        return
    async with pool.connection() as conn:
        if isinstance(exc, ConnectorError) and exc.auth:
            # syncing pauses until the user reconnects
            await google.mark_reconnect(conn, exc.message, code=exc.error_code)
        else:
            await google.record_status(conn, source, error=exc.message)


async def _upsert_messages(
    conn: AsyncConnection,
    messages: list[MailMessage] | tuple[MailMessage, ...],
    account: str = "",
    *,
    context: bool = False,
) -> list[MailMessage]:
    """The one door every write of their mail goes through: stores new messages (`_store_messages`), returns
    those it took, never one sent before the erase floor, whoever fetched it (`mail_hold.floor`)."""
    async with conn.transaction():
        # the table lock first: an erase's last step holds it while it raises the floor, so the floor read
        # after it is that erase's
        await conn.execute("LOCK TABLE email_messages IN ROW EXCLUSIVE MODE")
        since = await mail_hold.floor(conn)
        kept = [m for m in messages if since is None or not since.takes(m.id, m.sent_at, m.sent_day)]
        await _store_messages(conn, kept, account, context=context)
    return kept


async def _store_messages(
    conn: AsyncConnection, messages: list[MailMessage], account: str, *, context: bool
) -> None:
    """`account`: his address, for the owner model (an empty one marks none of them his).
    `context`: messages read only as the rest of a thread: stored as skipped, so the intake does not read them
    (it reads what is new in the inbox), except the owner's own: his reply moves a storyline, so it is
    read."""
    owner = await owner_identity.load(conn, account) if account else OwnerModel("")
    if account:
        await owner_identity.learn(conn, account, messages)
    # the hidden runs left out of each new email, counted once (never a resync's)
    known = {
        r[0]
        for r in await (
            await conn.execute(
                "SELECT id FROM email_messages WHERE id = ANY(%s)", ([m.id for m in messages],)
            )
        ).fetchall()
    }
    await note_hidden(
        conn, "mail", sum(m.hidden for m in messages if m.id not in known), datetime.now(UTC).date()
    )
    async with conn.cursor() as cur:
        await cur.executemany(
            "INSERT INTO email_messages (id, thread_id, from_name, from_address, to_addresses, "
            "subject, sent_at, "
            "labels, snippet, body, owner_authored, intake_status, rfc_message_id, in_reply_to, "
            '"references") '
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (id) DO UPDATE SET labels = EXCLUDED.labels, "
            "rfc_message_id = coalesce(EXCLUDED.rfc_message_id, email_messages.rfc_message_id), "
            "in_reply_to = coalesce(EXCLUDED.in_reply_to, email_messages.in_reply_to), "
            '"references" = coalesce(EXCLUDED."references", email_messages."references")',
            [
                (
                    m.id,
                    m.thread_id,
                    m.sender.name if m.sender else None,
                    m.sender.address if m.sender else None,
                    [str(a) for a in m.to],
                    m.subject,
                    m.sent_at,
                    list(m.labels),
                    m.snippet,
                    m.body,
                    _own(owner, m),
                    "skipped" if context and not _own(owner, m) else "pending",
                    m.rfc_message_id,
                    m.in_reply_to,
                    list(m.references) if m.references is not None else None,
                )
                for m in messages
            ],
        )
        # what each says, as an item the extraction reads (the connector's cut of its new text: one chunk,
        # and the history under it as another; `source_items.mail_segments` is the seam)
        for m in messages:
            await source_items.store_mail(
                conn,
                message_id=m.id,
                thread_id=m.thread_id,
                sent_at=m.sent_at,
                new_text=m.new_text,
                quoted=m.quoted,
                body=m.body,
                owner_authored=_own(owner, m),
                chunks=m.chunks,
            )
        # the PDFs each email carries (metadata only), for the bills' reader and the accountant
        pdfs = [(m.id, a.part_id, a.filename, a.mime, a.size) for m in messages for a in m.attachments]
        if pdfs:
            await cur.executemany(
                "INSERT INTO email_attachments (email_id, part_id, filename, mime, size) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                pdfs,
            )
        # The people the user writes to (the correspondents, one lookup per email).
        sent = {
            (a.address.strip().lower(), m.sent_at)
            for m in messages
            if "SENT" in m.labels
            for a in m.to
            if "@" in a.address
        }
        if sent:
            await cur.executemany(
                "INSERT INTO email_correspondents (address, last_at) VALUES (%s, %s) ON CONFLICT (address) "
                "DO UPDATE SET last_at = greatest(email_correspondents.last_at, EXCLUDED.last_at)",
                sorted(sent),
            )
        # the invitations each email carries: their events arrived by email (`foreign.OWN_EVENT`)
        invites = sorted({uid for m in messages for uid in m.invites})
        if invites:
            await cur.executemany(
                "INSERT INTO mailed_invites (uid) VALUES (%s) ON CONFLICT DO NOTHING", [(u,) for u in invites]
            )


async def sync_gmail(
    pool: AsyncConnectionPool,
    google: GoogleService,
    *,
    source: MailSource | None = None,
    now: datetime | None = None,
) -> SyncResult:
    now = now or datetime.now(UTC)
    async with _try_lock(pool, _LOCK_GMAIL) as got:
        if not got:
            return SyncResult(ran=False)
        async with pool.connection() as conn:
            account = await google.account(conn)
            off = await is_off(conn)  # switched off in Settings: no sync
        if account is None or account.needs_reconnect or off or await google.prompts.reads_stopped("gmail"):
            return SyncResult(ran=False)
        mail = source or google.gmail()
        reading_threads = False
        try:
            touched: set[str] = set()
            changed = await _gmail_round(
                pool, mail, account.gmail_history_id, account.account or "", touched=touched
            )
            reading_threads = True
            await _read_touched(pool, mail, touched, account.account or "")
            reading_threads = False
            changed += await _access_catchup(pool, google, mail, account.account or "", now)
        except (ConnectorError, PisaError) as exc:
            # (`sync_threads` keeps its own progress)
            if isinstance(exc, ApprovalRequired) and isinstance(mail, McpGmailSource) and not reading_threads:
                await _keep_pass(pool, mail, exc, account.account or "")
            await _record_failure(pool, google, "gmail", exc, now)
            _log.warning("gmail_sync_failed", **_cause(exc))
            return SyncResult(ran=True, error=exc.message)
        async with pool.connection() as conn:
            await conn.execute(
                "UPDATE connector_accounts SET gmail_synced_at = %s WHERE connector = 'google'", (now,)
            )
            await google.record_status(conn, "gmail", error=None)
        await google.prompts.resumed("gmail")
        _log.info("gmail_synced", changed=changed)
        return SyncResult(ran=True, changed=changed)


WINDOW_MESSAGES_MAX = 500  # the most threads one fetch of a past window lists


async def fetch_window(
    pool: AsyncConnectionPool, google: GoogleService, days: int, *, source: MailSource | None = None
) -> int:
    """The one signed read of the past days (D-188), when the store does not hold the window: only what pisa
    lacks of the last `days` days, with the same read-only access the sync uses (`MailSource.recent`, the
    gmail.readonly scope), stored as context so no other intake reads it. Returns how many messages it stored;
    0 when Google is not connected, off or stopped. A login failure is raised."""
    async with pool.connection() as conn:
        account = await google.account(conn)
        off = await is_off(conn)
    if account is None or account.needs_reconnect or off or await google.prompts.reads_stopped("gmail"):
        return 0
    async with pool.connection() as conn:
        known = frozenset(
            r[0] for r in await (await conn.execute("SELECT id FROM email_messages")).fetchall()
        )
    fetched = await (source or google.gmail()).recent(days=days, limit=WINDOW_MESSAGES_MAX, skip=known)
    fresh = [m for m in fetched if m.id not in known]
    async with pool.connection() as conn, conn.transaction():
        fresh = await _upsert_messages(conn, fresh, account.account or "", context=True)
        # the user's own mail is read as new for the other intake; this window is read by perception only
        await conn.execute(
            "UPDATE email_messages SET intake_status = 'skipped' "
            "WHERE id = ANY(%s) AND intake_status = 'pending'",
            ([m.id for m in fresh],),
        )
    _log.info("gmail_window_fetched", days=days, stored=len(fresh))
    return len(fresh)


async def list_window_ids(
    pool: AsyncConnectionPool, google: GoogleService, days: int, *, source: MailSource | None = None
) -> list[str]:
    """The mail of the last `days` days past what the store keeps (`FIRST_SYNC_DAYS`) that pisa lacks, as the
    provider's list call names it (`MailSource.list_ids`): ids only. Nothing is fetched, stored or read; this
    is what the preview before the user's yes counts. A listing of threads names threads, so a thread pisa
    holds a message of counts as held. Empty when Google is not connected, off or stopped."""
    async with pool.connection() as conn:
        account = await google.account(conn)
        off = await is_off(conn)
    if account is None or account.needs_reconnect or off or await google.prompts.reads_stopped("gmail"):
        return []
    async with pool.connection() as conn:
        held = await (await conn.execute("SELECT id, thread_id FROM email_messages")).fetchall()
    known = {str(i) for row in held for i in row if i}
    listed = await (source or google.gmail()).list_ids(
        days=days, older_than=FIRST_SYNC_DAYS, limit=WINDOW_MESSAGES_MAX
    )
    return [i for i in listed if i not in known]


async def _keep_pass(
    pool: AsyncConnectionPool, mail: McpGmailSource, exc: ApprovalRequired, account: str
) -> None:
    """A pass stopped at Google's question: what it read is stored and marked seen, and the thread that asked
    is noted, so the next pass goes on from there."""
    new, older = mail.read_before_stop()
    asked = str(exc.prompt.arguments.get("threadId") or "") if exc.prompt is not None else ""
    async with pool.connection() as conn, conn.transaction():
        await _upsert_messages(conn, new, account)
        await _upsert_messages(conn, older, account, context=True)
        await _mark_seen(conn, account, {t: mail.marks[t] for t in mail.read if t in mail.marks})
        if asked in mail.marks:
            cut = mail.cut.isoformat() if mail.cut else None
            await _note_asked(conn, account, asked, {"mark": mail.marks[asked], "cut": cut, "context": False})


async def _read_touched(pool: AsyncConnectionPool, mail: MailSource, touched: set[str], account: str) -> None:
    """`sync_threads` over this round's touched threads and those earlier rounds left unread."""
    async with pool.connection() as conn:
        due = await _threads_due(conn, account)
    await sync_threads(pool, mail, touched | due, account)


async def _threads_due(conn: AsyncConnection, account: str) -> set[str]:
    saved = await get_setting(conn, THREADS_DUE_KEY)
    if not isinstance(saved, dict) or saved.get("account") != account:
        return set()
    return {str(t) for t in saved.get("threads") or []}


async def _failed_due(conn: AsyncConnection, account: str) -> list[str]:
    saved = await get_setting(conn, THREADS_DUE_KEY)
    if not isinstance(saved, dict) or saved.get("account") != account:
        return []
    return [str(t) for t in saved.get("failed") or []]


async def _save_threads_due(
    conn: AsyncConnection, account: str, unread: list[str], failed: list[str]
) -> None:
    if unread:
        due = {"account": account, "threads": unread, "failed": [t for t in failed if t in unread]}
        await set_setting(conn, THREADS_DUE_KEY, Jsonb(due))
    else:
        await delete_setting(conn, THREADS_DUE_KEY)


async def _asked(conn: AsyncConnection, account: str) -> dict[str, Any]:
    saved = await get_setting(conn, ASKED_KEY)
    if not isinstance(saved, dict) or saved.get("account") != account:
        return {}
    threads = saved.get("threads")
    return dict(threads) if isinstance(threads, dict) else {}


async def _note_asked(conn: AsyncConnection, account: str, thread_id: str, note: dict[str, Any]) -> None:
    threads = await _asked(conn, account) | {thread_id: note}
    await set_setting(conn, ASKED_KEY, Jsonb({"account": account, "threads": threads}))


async def _mark_seen(conn: AsyncConnection, account: str, marks: dict[str, str]) -> None:
    """Add fingerprints to the listing the next pass compares with (`LISTING_KEY`)."""
    if not marks:
        return
    saved = await get_setting(conn, LISTING_KEY)
    held = saved.get("threads") if isinstance(saved, dict) and saved.get("account") == account else None
    threads = (held if isinstance(held, dict) else {}) | marks
    await set_setting(conn, LISTING_KEY, Jsonb({"account": account, "threads": threads}))


async def keep_answered_thread(
    pool: AsyncConnectionPool, google: GoogleService, prompt: GooglePrompt, body: dict[str, Any]
) -> None:
    """The thread the person's answer let Google hand over, stored as the pass that asked would have: only
    a thread a pass noted, only a whole read (never the reconcile's labels). Under the sync's lock, so a
    running pass ends first and a disconnect waits; and only while, at the write, Google is connected, Gmail
    is on and its reads are not stopped."""
    thread_id = str(prompt.arguments.get("threadId") or "")
    mail = google.gmail()
    if not isinstance(mail, McpGmailSource) or prompt.arguments.get("messageFormat") != "FULL_CONTENT":
        return
    async with locks.held(pool, _LOCK_GMAIL, wait=True):
        messages = await mail.answered_thread(thread_id, body)
        async with pool.connection() as conn, conn.transaction():
            account = await google.account(conn)
            if account is None or await is_off(conn) or await google.prompts.stopped_on(conn, "gmail"):
                return
            address = account.account or ""
            notes = await _asked(conn, address)
            note = notes.pop(thread_id, None)
            if not isinstance(note, dict):
                return
            cut = date.fromisoformat(note["cut"]) if note.get("cut") else None
            older = [
                m for m in messages
                if note.get("context") or (cut and m.sent_at.astimezone(mail.zone).date() < cut)
            ]  # fmt: skip
            await _upsert_messages(conn, [m for m in messages if m not in older], address)
            await _upsert_messages(conn, older, address, context=True)
            await _note_thread(conn, thread_id, len(messages))
            if note.get("mark"):
                await _mark_seen(conn, address, {thread_id: str(note["mark"])})
            due = await _threads_due(conn, address)
            if thread_id in due:  # read now: the next pass goes on with the rest
                failed = await _failed_due(conn, address)
                await _save_threads_due(conn, address, sorted(due - {thread_id}), failed)
            if notes:
                await set_setting(conn, ASKED_KEY, Jsonb({"account": address, "threads": notes}))
            else:
                await delete_setting(conn, ASKED_KEY)


async def _arm_access_catchup(conn: AsyncConnection, at: datetime) -> None:
    """The one-time catch-up's start: the first withheld listing (kept once set, and never once done)."""
    await conn.execute(
        "INSERT INTO app_settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO NOTHING",
        (ACCESS_CATCHUP_KEY, Jsonb({"from": at.isoformat()})),
    )


async def _access_catchup(
    pool: AsyncConnectionPool, google: GoogleService, mail: MailSource, account: str, now: datetime
) -> int:
    """Once access works again (this round's listing whole, nothing left out, no Google question for Gmail
    waiting): the catch-up back to the withheld period's start, once (`ACCESS_CATCHUP_KEY`). Returns how
    many messages it stored."""
    if (
        not isinstance(mail, McpGmailSource)
        or mail.listed_at is None
        or mail.short
        or any(n > 0 for n in mail.omitted.values())
    ):
        return 0
    async with pool.connection() as conn:
        armed = await get_setting(conn, ACCESS_CATCHUP_KEY)
        if not isinstance(armed, dict) or armed.get("done") or not armed.get("from"):
            return 0
        if await google.prompts.waiting(conn, "gmail"):
            return 0
        stall = await get_setting(conn, STALL_KEY)
        known = frozenset(
            r[0] for r in await (await conn.execute("SELECT id FROM email_messages")).fetchall()
        )
    starts = [_when(armed["from"], now)]
    if isinstance(stall, dict) and stall.get("cause") in ("withheld", "approval_waiting"):
        starts.append(_when(stall.get("since"), now))
    days = math.ceil((now - min(starts)).total_seconds() / 86400) + 1  # a day's margin: dates are days
    added, counts = await mail.reach_back(days, known)
    async with pool.connection() as conn, conn.transaction():
        added = await _upsert_messages(conn, added, account)
        done = {"from": armed["from"], "done": True, "at": now.isoformat()} | counts
        await set_setting(conn, ACCESS_CATCHUP_KEY, Jsonb(done))
    _log.info("gmail_access_catchup", **counts)
    return len(added)


def _when(raw: object, default: datetime) -> datetime:
    try:
        return datetime.fromisoformat(str(raw))
    except ValueError:
        return default


RECONCILE_THREADS_MAX = 40  # threads whose labels a reconcile reads again (one request each)
RECONCILE_MIN_HELD = 5  # an empty listing with this many messages held is not believed


async def reconcile_gmail(
    pool: AsyncConnectionPool,
    google: GoogleService,
    *,
    source: McpGmailSource | None = None,
    now: datetime | None = None,
) -> SyncResult:
    """Once a day, with the Gmail MCP server (it has no change feed): the last days' listing against what is
    held. A held message whose thread is no longer listed was deleted (the incremental sync's delete path);
    of the threads still listed, the newest held ones are read again for their labels and for a message gone
    from one. Does nothing over REST, which sees both through its history. A mail the user deletes can stay
    in Pisa up to a day."""
    now = now or datetime.now(UTC)
    async with _try_lock(pool, _LOCK_GMAIL) as got:
        if not got:
            return SyncResult(ran=False)
        async with pool.connection() as conn:
            account = await google.account(conn)
            off = await is_off(conn)
        if account is None or account.needs_reconnect or off or await google.prompts.reads_stopped("gmail"):
            return SyncResult(ran=False)
        mail = source or google.gmail()
        if not isinstance(mail, McpGmailSource):
            return SyncResult(ran=False)
        try:
            changed = await _reconcile_round(pool, mail, now)
        except (ConnectorError, PisaError) as exc:
            await _record_failure(pool, google, "gmail", exc)
            _log.warning("gmail_reconcile_failed", **_cause(exc))
            return SyncResult(ran=True, error=exc.message)
        _log.info("gmail_reconciled", changed=changed)
        return SyncResult(ran=True, changed=changed)


async def _reconcile_round(pool: AsyncConnectionPool, mail: McpGmailSource, now: datetime) -> int:
    listed = frozenset(await mail.window_threads(days=FIRST_SYNC_DAYS))
    # a message's day is all that is known of its time: stay inside the days the listing surely covers
    since = now - timedelta(days=FIRST_SYNC_DAYS - 2)
    async with pool.connection() as conn:
        held = await (
            await conn.execute(
                "SELECT id, thread_id, labels FROM email_messages WHERE sent_at >= %s ORDER BY sent_at DESC",
                (since,),
            )
        ).fetchall()
    if not listed and len(held) >= RECONCILE_MIN_HELD:  # a listing that says nothing: not taken for a purge
        _log.warning("gmail_reconcile_empty_listing", held=len(held))
        return 0
    gone = [str(r[0]) for r in held if str(r[1]) not in listed]
    relabelled: dict[str, tuple[str, ...]] = {}
    seen: list[str] = []
    for _, thread_id, _ in held:
        if str(thread_id) in listed and str(thread_id) not in seen:
            seen.append(str(thread_id))
    for thread_id in seen[:RECONCILE_THREADS_MAX]:
        now_labels = await mail.thread_labels(thread_id)
        if not now_labels:
            continue  # nothing said: a thread that answers empty is not taken for emptied
        for message_id, held_thread, labels in held:
            if str(held_thread) != thread_id:
                continue
            if str(message_id) not in now_labels:
                gone.append(str(message_id))
            elif list(now_labels[str(message_id)]) != list(labels or []):
                relabelled[str(message_id)] = now_labels[str(message_id)]
    if not gone and not relabelled:
        return 0
    async with pool.connection() as conn, conn.transaction():
        for message_id, labels in relabelled.items():
            await conn.execute(
                "UPDATE email_messages SET labels = %s WHERE id = %s", (list(labels), message_id)
            )
        if gone:
            await conn.execute("DELETE FROM email_messages WHERE id = ANY(%s)", (gone,))
            await source_items.purge_refs(conn, "mail", gone)
    return len(gone) + len(relabelled)


async def _gmail_round(
    pool: AsyncConnectionPool,
    mail: MailSource,
    history_id: str | None,
    account: str,
    *,
    touched: set[str] | None = None,
) -> int:
    """One round of new mail. `touched`: filled with the thread ids of the messages it stored."""
    if history_id is not None:
        async with pool.connection() as conn:
            held = frozenset(
                r[0] for r in await (await conn.execute("SELECT id FROM email_messages")).fetchall()
            )
        if isinstance(mail, McpGmailSource):
            await _load_seen(pool, mail, account)
            async with pool.connection() as conn:
                done = await get_setting(conn, CATCHUP_KEY)
            mail.catchup = not (isinstance(done, dict) and done.get("account") == account)
        try:
            changes = await mail.changes_since(history_id, held)
        except HistoryExpired:
            _log.info("gmail_history_expired_resync")
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE connector_accounts SET gmail_history_id = NULL WHERE connector = 'google'"
                )
                await delete_setting(conn, FIRST_SYNC_KEY, LISTING_KEY)
        else:
            async with pool.connection() as conn, conn.transaction():
                added = await _upsert_messages(conn, changes.added, account)
                for change in changes.relabelled:
                    await conn.execute(
                        "UPDATE email_messages SET labels = %s WHERE id = %s",
                        (list(change.labels), change.message_id),
                    )
                if changes.deleted:
                    await conn.execute(
                        "DELETE FROM email_messages WHERE id = ANY(%s)", (list(changes.deleted),)
                    )
                    # the FK that took their events along is gone: the adapter's purge does it
                    await source_items.purge_refs(conn, "mail", list(changes.deleted))
                await _set_history(conn, changes.history_id)
                if isinstance(mail, McpGmailSource):
                    await set_setting(conn, LISTING_KEY, Jsonb({"account": account, "threads": mail.seen}))
                    if mail.catchup and mail.checked:
                        await set_setting(conn, CATCHUP_KEY, Jsonb({"account": account}))
                    streak = await get_setting(conn, SHORT_KEY) if mail.short else None
                    count = (
                        int(streak.get("streak") or 0) + 1 if isinstance(streak, dict) else int(mail.short)
                    )
                    await set_setting(conn, SHORT_KEY, Jsonb({"streak": count}))
                    if not mail.short and mail.listed_at is not None:  # a whole listing's counts
                        omitted = {"omitted": mail.omitted, "at": mail.listed_at.isoformat()}
                        await set_setting(conn, OMITTED_KEY, Jsonb(omitted))
                    if mail.listed_at is not None and any(n > 0 for n in mail.omitted.values()):
                        await _arm_access_catchup(conn, mail.listed_at)
            if touched is not None:
                touched.update(m.thread_id for m in added if m.thread_id)
            return len(added) + len(changes.relabelled) + len(changes.deleted)
    return await _first_sync_round(pool, mail, account, touched)


async def _load_seen(pool: AsyncConnectionPool, mail: McpGmailSource, account: str) -> None:
    async with pool.connection() as conn:
        saved = await get_setting(conn, LISTING_KEY)
    if isinstance(saved, dict) and saved.get("account") == account:
        threads = saved.get("threads")
        mail.seen = {str(k): str(v) for k, v in threads.items()} if isinstance(threads, dict) else {}


async def _first_sync_round(
    pool: AsyncConnectionPool, mail: MailSource, account: str, touched: set[str] | None = None
) -> int:
    """One batch of the first sync (the last 7 days): what earlier rounds stored is not fetched again, and
    the history point taken by the first round becomes the incremental starting point once all is in."""
    if isinstance(mail, McpGmailSource):
        await _load_seen(pool, mail, account)
    async with pool.connection() as conn:
        started = await get_setting(conn, FIRST_SYNC_KEY)
        known = await (await conn.execute("SELECT id FROM email_messages")).fetchall()
    erased: set[str] = set()
    if isinstance(started, dict) and started.get("account") == account and started.get("point"):
        point = str(started["point"])
        erased = {str(i) for i in started.get("erased") or []}
    else:  # taken first, so nothing that arrives during the rounds is missed
        point = await mail.history_point()
        async with pool.connection() as conn:
            await set_setting(conn, FIRST_SYNC_KEY, Jsonb({"account": account, "point": point}))
    messages = await mail.recent(
        days=FIRST_SYNC_DAYS,
        limit=FIRST_SYNC_MAX_MESSAGES,
        skip=frozenset(row[0] for row in known) | erased,
        fetch=FIRST_SYNC_BATCH,
    )
    async with pool.connection() as conn, conn.transaction():
        kept = await _upsert_messages(conn, messages, account)
        erased |= {m.id for m in messages} - {m.id for m in kept}
        if touched is not None:
            touched.update(m.thread_id for m in kept if m.thread_id)
        if len(messages) < FIRST_SYNC_BATCH:  # all in (a message deleted meanwhile may end it early)
            await _set_history(conn, point)
            await delete_setting(conn, FIRST_SYNC_KEY)
            # the week is in: no catch-up to make (unless the server looped on a token: it is not in)
            if isinstance(mail, McpGmailSource) and not mail.repeated:
                await set_setting(conn, CATCHUP_KEY, Jsonb({"account": account}))
        elif erased:
            going = {"account": account, "point": point, "erased": sorted(erased)}
            await set_setting(conn, FIRST_SYNC_KEY, Jsonb(going))
    return len(kept)


async def sync_threads(
    pool: AsyncConnectionPool, mail: MailSource, thread_ids: set[str], account: str = ""
) -> int:
    """Read the threads that new messages touched (`threads.get`): of each, only the messages Pisa does not
    hold, the newest `THREAD_MESSAGES_MAX`; at most `THREADS_PER_SYNC` threads a run, the most recently
    touched first. They are stored as context (skipped by the intake), so sent mail and earlier replies are
    known. Every thread not read (past the run's cap, unreadable, or after an error) is kept for the next
    pass (`THREADS_DUE_KEY`); one that failed to read goes after the others there, so it starves none.
    A login failure is raised, and so is Google's question (`ApprovalRequired`),
    with the thread that asked noted. Returns how many messages it stored."""
    if not thread_ids:
        return 0
    async with pool.connection() as conn:
        order = await (
            await conn.execute(
                "SELECT thread_id FROM email_messages WHERE thread_id = ANY(%s) GROUP BY thread_id "
                "ORDER BY max(sent_at) DESC, thread_id",
                (sorted(thread_ids),),
            )
        ).fetchall()
    async with pool.connection() as conn:
        failed = await _failed_due(conn, account)
    rank = {t: i for i, t in enumerate(failed)}  # the others first, then the oldest failure
    unread = sorted((str(t) for (t,) in order), key=lambda t: rank.get(t, -1))
    stored = 0
    try:
        for thread_id in unread[:THREADS_PER_SYNC]:
            async with pool.connection() as conn:
                known = frozenset(
                    r[0]
                    for r in await (
                        await conn.execute("SELECT id FROM email_messages WHERE thread_id = %s", (thread_id,))
                    ).fetchall()
                )
            try:
                fetched = await mail.thread(thread_id, skip=known, limit=THREAD_MESSAGES_MAX)
            except ApprovalRequired as exc:  # never swallowed: the sync shows it (`_record_failure`)
                asked = str(exc.prompt.arguments.get("threadId") or "") if exc.prompt is not None else ""
                if asked:  # noted, so the answered read is kept, as context
                    async with pool.connection() as conn:
                        note = {"mark": None, "cut": None, "context": True}
                        await _note_asked(conn, account, asked, note)
                raise
            except ConnectorError as exc:
                if exc.auth:
                    raise
                _log.warning("gmail_thread_failed", **_cause(exc))
                failed = [t for t in failed if t != thread_id] + [thread_id]
                continue
            async with pool.connection() as conn, conn.transaction():
                kept = await _upsert_messages(conn, fetched.messages, account, context=True)
                await _note_thread(conn, thread_id, fetched.total)
            unread.remove(thread_id)
            stored += len(kept)
    finally:
        async with pool.connection() as conn:
            await _save_threads_due(conn, account, unread, failed)
    return stored


async def _note_thread(conn: AsyncConnection, thread_id: str, total: int) -> None:
    """The thread's row, from the messages Pisa now holds. `truncated`: Gmail has more than Pisa holds."""
    await conn.execute(
        "INSERT INTO email_threads (id, first_at, last_at, message_count, owner_last_at, truncated, "
        "fetched_at) SELECT thread_id, min(sent_at), max(sent_at), count(*), "
        "max(sent_at) FILTER (WHERE owner_authored), %s::int > count(*), now() "
        "FROM email_messages WHERE thread_id = %s GROUP BY thread_id "
        "ON CONFLICT (id) DO UPDATE SET first_at = EXCLUDED.first_at, last_at = EXCLUDED.last_at, "
        "message_count = EXCLUDED.message_count, owner_last_at = EXCLUDED.owner_last_at, "
        "truncated = EXCLUDED.truncated, fetched_at = EXCLUDED.fetched_at",
        (total, thread_id),
    )


async def _set_history(conn: AsyncConnection, history_id: str) -> None:
    await conn.execute(
        "UPDATE connector_accounts SET gmail_history_id = %s WHERE connector = 'google'", (history_id,)
    )


def calendar_window(now: datetime, timezone: str) -> tuple[datetime, datetime]:
    """[today - 1 day, today + 31 days) at local midnight: the last included day is today + 30."""
    tz = ZoneInfo(timezone)
    today = now.astimezone(tz).date()
    start = datetime.combine(today - timedelta(days=WINDOW_DAYS_BEFORE), time.min, tzinfo=tz)
    end = datetime.combine(today + timedelta(days=WINDOW_DAYS_AFTER + 1), time.min, tzinfo=tz)
    return start, end


async def sync_calendar(
    pool: AsyncConnectionPool,
    google: GoogleService,
    *,
    timezone: str,
    source: CalendarSource | None = None,
    now: datetime | None = None,
) -> SyncResult:
    now = now or datetime.now(UTC)
    async with _try_lock(pool, _LOCK_CALENDAR) as got:
        if not got:
            return SyncResult(ran=False)
        async with pool.connection() as conn:
            account = await google.account(conn)
            off = await is_off(conn)  # switched off in Settings: no sync
        stopped = await google.prompts.reads_stopped("calendar")
        if account is None or account.needs_reconnect or off or stopped:
            return SyncResult(ran=False)
        calendar = source or google.calendar()
        try:
            changed = await _calendar_round(pool, calendar, calendar_window(now, timezone), now)
        except (ConnectorError, PisaError) as exc:
            await _record_failure(pool, google, "calendar", exc)
            _log.warning("calendar_sync_failed", **_cause(exc))
            return SyncResult(ran=True, error=exc.message)
        async with pool.connection() as conn:
            await conn.execute(
                "UPDATE connector_accounts SET calendar_synced_at = %s WHERE connector = 'google'", (now,)
            )
            await google.record_status(conn, "calendar", error=None)
        await google.prompts.resumed("calendar")
        _log.info("calendar_synced", changed=changed)
        return SyncResult(ran=True, changed=changed)


async def _calendar_round(
    pool: AsyncConnectionPool, calendar: CalendarSource, window: tuple[datetime, datetime], now: datetime
) -> int:
    time_min, time_max = window
    shown = await calendar.calendars()
    async with pool.connection() as conn:
        await conn.execute("DELETE FROM calendars WHERE NOT (id = ANY(%s))", ([c.id for c in shown],))
        stored = {
            r[0]: (r[1], r[2])
            for r in await (
                await conn.execute("SELECT id, sync_token, window_start FROM calendars")
            ).fetchall()
        }
    changed = 0
    for info in shown:
        token, window_start = stored.get(info.id, (None, None))
        full = token is None or window_start != time_min.date()
        events = None
        if not full:
            try:
                events = await calendar.events(
                    info.id, sync_token=token, time_min=time_min, time_max=time_max
                )
            except SyncTokenExpired:
                _log.info("calendar_sync_token_expired_resync", calendar=info.id)
                full = True
        if full:
            events = await calendar.events(info.id, sync_token=None, time_min=time_min, time_max=time_max)
        assert events is not None
        async with pool.connection() as conn, conn.transaction():
            await conn.execute(
                "INSERT INTO calendars (id, name, sync_token, window_start, synced_at, access_role) "
                "VALUES (%s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, sync_token = EXCLUDED.sync_token, "
                "window_start = EXCLUDED.window_start, synced_at = EXCLUDED.synced_at, "
                "access_role = EXCLUDED.access_role",
                (info.id, info.name, events.next_sync_token, time_min.date(), now, info.access_role),
            )
            owners: list[tuple[str, str | None, int | None, datetime | None]] = []
            if full:
                # The user's kind and minimum stay and "attended" are Pisa's own data: kept
                # across the full resync, which happens every day.
                owners = await (
                    await conn.execute(
                        "SELECT id, kind_owner, min_stay_owner, attended_at FROM calendar_events "
                        "WHERE calendar_id = %s AND (kind_owner IS NOT NULL OR min_stay_owner IS NOT NULL "
                        "OR attended_at IS NOT NULL)",
                        (info.id,),
                    )
                ).fetchall()
                # the outside mark too: once outside text, always (whatever the tag, a full
                # resync never reads a marked event back as their own)
                marked = [
                    str(r[0])
                    for r in await (
                        await conn.execute(
                            "SELECT id FROM calendar_events WHERE calendar_id = %s AND outside", (info.id,)
                        )
                    ).fetchall()
                ]
                await conn.execute("DELETE FROM calendar_events WHERE calendar_id = %s", (info.id,))
            for event in events.events:
                changed += 1
                if event.status == "cancelled" or event.end <= time_min or event.start >= time_max:
                    await conn.execute(
                        "DELETE FROM calendar_events WHERE calendar_id = %s AND id = %s", (info.id, event.id)
                    )
                else:
                    await _upsert_event(conn, event)
            if full and marked:
                await conn.execute(
                    "UPDATE calendar_events SET outside = true WHERE calendar_id = %s AND id = ANY(%s)",
                    (info.id, marked),
                )
            for event_id, kind, min_stay, attended in owners:
                await conn.execute(
                    "UPDATE calendar_events SET kind_owner = %s, min_stay_owner = %s, attended_at = %s "
                    "WHERE calendar_id = %s AND id = %s",
                    (kind, min_stay, attended, info.id, event_id),
                )
    return changed


# Pisa's own create, from its approval (the planner's MADE_BY_PISA join). A
# Pisa move rewrites the event's tag with the move's approval, and the daily full resync re-inserts every
# event: the create's approval keeps it Pisa's whatever the tag says now.
_PISA_CREATED: LiteralString = (
    "(EXISTS (SELECT 1 FROM approvals a WHERE a.kind = 'calendar_create' AND a.status = 'done' "
    "AND a.payload->'body'->>'id' = %s) "
    # over Google's MCP server the event's id is Google's: Pisa's ledger of what it wrote says it (0040)
    "OR EXISTS (SELECT 1 FROM google_pisa_event g WHERE g.event_id = %s))"
)


# the mark a row takes when written, whatever Google's copy says now:
# - Pisa's create whose approval says outside text was behind it (`after_outside`, also set when it carried
#   an outside value; any status: a `failed` create may have reached Google), event or series;
# - the durable ledger `event_outside` (migration 0110): every event or series id ever marked, kept outside
#   the sync window, so a row written fresh (back in the window, a new instance) keeps the mark;
# - a marked copy Pisa already holds: the same event on another of their calendars (a move), or its series.
# Its parameters: `_outside_params(e)`.
_PISA_OUTSIDE: LiteralString = (
    # the MCP ledger's mark (0040): an event Pisa wrote after outside text, by Google's id for it
    "(EXISTS (SELECT 1 FROM google_pisa_event g WHERE g.outside AND g.event_id IN (%s, %s)) OR "
    "(EXISTS (SELECT 1 FROM approvals a WHERE a.kind = 'calendar_create' "
    "AND coalesce((a.payload->>'after_outside')::boolean, false) "
    "AND a.payload->'body'->>'id' IN (%s, %s)) "
    "OR EXISTS (SELECT 1 FROM event_outside l WHERE l.event_id IN (%s, %s)) "
    "OR EXISTS (SELECT 1 FROM calendar_events o WHERE o.outside AND (o.id IN (%s, %s) "
    "OR o.recurring_event_id = %s)) "
    # the backfill's rule at every write: Pisa's (its tag, an id or a series in Pisa's 32-hex shape,
    # or an approval's) and no clean approval proves it theirs. Clean: no outside text behind it, `done` or
    # still `approved` (a sync can land while Pisa's own create is executing)
    "OR ((%s OR %s ~ '^[0-9a-f]{32}$' OR %s ~ '^[0-9a-f]{32}$' "
    "OR EXISTS (SELECT 1 FROM approvals a WHERE a.kind = 'calendar_create' "
    "AND (a.payload->'body'->>'id' IN (%s, %s) OR replace(a.id::text, '-', '') IN (%s, %s)))) "
    "AND NOT EXISTS (SELECT 1 FROM approvals a WHERE a.kind = 'calendar_create' "
    "AND a.status IN ('approved', 'done') AND NOT coalesce((a.payload->>'after_outside')::boolean, false) "
    "AND a.payload->'body'->>'id' IN (%s, %s)))))"
)


def _outside_params(e: CalendarEvent) -> tuple[str | bool, ...]:
    """`_PISA_OUTSIDE`'s parameters: the event's id and its series' (its own id when it has none), and whether
    its tag says Pisa made it."""
    series = e.recurring_event_id or e.id
    return (e.id, series, e.id, series, e.id, series, e.id, series, series,
            e.made_by_pisa, e.id, series, e.id, series, e.id, series, e.id, series)  # fmt: skip


async def _upsert_event(conn: AsyncConnection, e: CalendarEvent) -> None:
    await conn.execute(
        "INSERT INTO calendar_events (calendar_id, id, title, starts_at, ends_at, all_day, "
        "start_date, end_date, "
        "location, status, updated, attendees, accepted, guests, recurring_event_id, event_type, visibility, "
        "made_by_pisa, outside, ical_uid, creator_self, organizer_self) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
        "%s OR " + _PISA_CREATED + ", %s OR " + _PISA_OUTSIDE + ", %s, %s, %s) "
        "ON CONFLICT (calendar_id, id) DO UPDATE SET title = EXCLUDED.title, starts_at = EXCLUDED.starts_at, "
        "ends_at = EXCLUDED.ends_at, all_day = EXCLUDED.all_day, start_date = EXCLUDED.start_date, "
        "end_date = EXCLUDED.end_date, location = EXCLUDED.location, status = EXCLUDED.status, "
        "updated = EXCLUDED.updated, attendees = EXCLUDED.attendees, accepted = EXCLUDED.accepted, "
        "guests = EXCLUDED.guests, recurring_event_id = EXCLUDED.recurring_event_id, "
        "event_type = EXCLUDED.event_type, visibility = EXCLUDED.visibility, "
        # Google's word on where it came from, as Google says it now (services/foreign.py)
        "ical_uid = EXCLUDED.ical_uid, creator_self = EXCLUDED.creator_self, "
        "organizer_self = EXCLUDED.organizer_self, "
        # once Pisa's, Pisa's (a backfilled row keeps it)
        "made_by_pisa = calendar_events.made_by_pisa OR EXCLUDED.made_by_pisa, "
        # once outside text, always: a re-sync never clears the mark
        "outside = calendar_events.outside OR EXCLUDED.outside",
        (
            e.calendar_id,
            e.id,
            e.title,
            e.start,
            e.end,
            e.all_day,
            e.start_date,
            e.end_date,
            e.location,
            e.status,
            e.updated,
            e.attendees,
            e.accepted,
            Jsonb([{"email": a, "name": n} for a, n in e.guests]) if e.guests else None,
            e.recurring_event_id,
            e.event_type,
            e.visibility,  # private / confidential: never named on the wrist
            e.made_by_pisa,
            e.id,
            e.id,
            e.outside,
            *_outside_params(e),
            e.ical_uid,
            e.creator_self,
            e.organizer_self,
        ),
    )


def _own(owner: Any, message: Any) -> bool:
    """RAIL (E1 SP-1): a message is the user's own only when Gmail filed it as SENT and its From is their
    account or a confirmed alias; an inbound mail spoofing their address is never their words."""
    sender = message.sender.address if message.sender else None
    return "SENT" in message.labels and bool(owner.authored(sender))
