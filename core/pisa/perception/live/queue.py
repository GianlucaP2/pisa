"""The queue (`perception.intake`, design 1.4): one row per source item, in `sent_at` order.

An erase and the queue (E1's ingest/erase race): a signed erase is recorded `queued` before it runs, and runs
perception's step (which clears the queue rows it reaches) before the family's own rows. So a mail an erase
that is queued or running reaches is never admitted, and the one transaction that stores an item re-checks,
under the PERCEPTION lock, that its queue row and its mail are still there and that no such erase reaches it
(`item.store`). No lock is added: the erase's perception step already holds PERCEPTION, and the erase job's
row is committed before it takes it."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, cast

import psycopg

from pisa.domain import erase as erase_rules
from pisa.domain.mail import may_go_to_model

TRIES = 3  # a third failed try ends the item (`failed`)
WAIT_MAX = timedelta(
    hours=6
)  # an earlier thread-mate pending longer than this no longer holds a later item back
BACKOFF = (timedelta(minutes=2), timedelta(minutes=10), timedelta(hours=1))


@dataclass(frozen=True)
class Row:
    sense: str
    source_ref: str
    sent_at: datetime
    attempts: int
    backfill: bool = False  # a row of the one read of the past days: it runs on that read's own cap


@dataclass(frozen=True)
class Mail:
    """A synced mail as the loop reads it: the fields Gmail's full-content read gave (no raw message)."""

    id: str
    sent_at: datetime
    from_name: str | None
    from_address: str | None
    to_addresses: tuple[str, ...]
    subject: str
    body: str | None
    labels: tuple[str, ...]
    fetched_at: datetime
    # the RFC 5322 threading headers Gmail's REST read gave, without angle brackets (None: MCP has none)
    rfc_message_id: str | None = None
    in_reply_to: str | None = None
    references: tuple[str, ...] | None = None
    thread_id: str | None = None  # Gmail's thread id (both transports); only `mail_of` reads it


def _mail(r: Sequence[Any], at: int) -> Mail:
    """A row's first nine columns, and from `at` its three threading headers."""
    refs = r[at + 2]
    return Mail(
        r[0], r[1], r[2], r[3], tuple(r[4]), r[5], r[6], tuple(r[7]), r[8],
        r[at], r[at + 1], tuple(refs) if refs is not None else None,
        r[at + 3] if len(r) > at + 3 else None,
    )  # fmt: skip


SENDER = "email_sender:"  # the user's "never from this sender" rule (`services.email_rules`)


def _skipped_code(m: Mail, never: Sequence[str], pisa_sent: bool) -> str | None:
    if not may_go_to_model(list(m.labels)):
        return "label"
    if pisa_sent:
        return "own_mail"
    if m.from_address and m.from_address.casefold() in never:
        return "never_sender"
    return None


@dataclass(frozen=True)
class Erasing:
    """A signed erase that is queued or running: its family, date, zone and the moment it was asked."""

    family: str
    before: date
    tz: str
    asked: datetime


def erasing(conn: psycopg.Connection) -> list[Erasing]:
    """The erases queued or running now (read under the PERCEPTION lock by the callers)."""
    return [
        Erasing(str(r[0]), r[1], str(r[2]), r[3])
        for r in conn.execute(
            "SELECT family, before, tz, created_at FROM erase_jobs WHERE state IN ('queued', 'running')"
        ).fetchall()
    ]


def reached(jobs: Sequence[Erasing], sense: str, when: datetime) -> bool:
    """Whether one of `jobs` erases perception's rows of an item of `sense` captured at `when`."""
    return any(
        erase_rules.reaches(part, job.before, job.tz, job.asked, sense, when)
        for job in jobs
        for part in erase_rules.PROVENANCE.get(cast(erase_rules.Family, job.family), ())
    )


def queued(conn: psycopg.Connection, sense: str, ref: str) -> bool:
    """The item still has its queue row (an erase that reached it took it)."""
    row = conn.execute(
        "SELECT 1 FROM perception.intake WHERE sense = %s AND source_ref = %s", (sense, ref)
    ).fetchone()
    return row is not None


def mail_there(conn: psycopg.Connection, ref: str) -> bool:
    return conn.execute("SELECT 1 FROM email_messages WHERE id = %s", (ref,)).fetchone() is not None


def admit(conn: psycopg.Connection, now: datetime) -> int:
    """Insert the mail synced since the high-water mark and sent since the opt-in, then move the mark. A mail
    that must never reach a model (a label, pisa's own sent mail, the user's "never from this sender") is
    inserted `skipped` with its code. A mail a queued or running erase reaches is not inserted (it is being
    erased: no queue row names it, no model reads it). A first read still `pending` waits (not enqueued yet).
    Returns how many rows were inserted."""
    row = conn.execute(
        "SELECT started_at, enqueued_thru FROM perception.live WHERE one AND enabled"
    ).fetchone()
    if row is None or row[0] is None:
        return 0
    started, thru = row
    rows = conn.execute(
        "SELECT id, sent_at, from_name, from_address, to_addresses, subject, body, labels, fetched_at, "
        "EXISTS (SELECT 1 FROM pisa_sent_mail p WHERE p.gmail_message_id = email_messages.id), "
        'rfc_message_id, in_reply_to, "references" '
        "FROM email_messages WHERE fetched_at > %s AND sent_at >= %s AND intake_status <> 'pending' "
        "ORDER BY fetched_at, id",
        (thru or started, started),
    ).fetchall()
    never = [
        str(r[0]).removeprefix(SENDER).casefold()
        for r in conn.execute(
            "SELECT subject_key FROM profile_claims WHERE state <> 'retired' AND kind = 'source' "
            "AND subject_key LIKE 'email_sender:%%'"
        ).fetchall()
    ]
    jobs = erasing(conn)
    inserted = 0
    high = thru or started
    for r in rows:
        m = _mail(r, 10)
        high = max(high, m.fetched_at)
        if reached(jobs, "mail", m.sent_at):
            continue
        code = _skipped_code(m, never, bool(r[9]))
        got = conn.execute(
            "INSERT INTO perception.intake (sense, source_ref, sent_at, enqueued_at, state, code, done_at) "
            "VALUES ('mail', %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (m.id, m.sent_at, now, "skipped" if code else "pending", code, now if code else None),
        )
        inserted += got.rowcount
    conn.execute("UPDATE perception.live SET enqueued_thru = %s WHERE one", (high,))
    return inserted


def _window(
    conn: psycopg.Connection, now: datetime, days: int, *, off_ok: bool = False
) -> list[tuple[Mail, str | None]] | None:
    """The mail of the past `days` days that the opt-in did not take (sent before it, within the window, with
    no queue row yet), oldest first, each with the code that keeps it from every model (`_skipped_code`: a
    label, pisa's own sent mail, the user's "never from this sender"; the user's own sent mail has none: it is
    his act). None while perception was never turned on. A mail an erase that is queued or running reaches is
    left out."""
    row = conn.execute("SELECT started_at FROM perception.live WHERE one AND enabled").fetchone()
    if row is None or row[0] is None:
        if not off_ok:
            return None
        started = now
    else:
        started = row[0]
    rows = conn.execute(
        "SELECT id, sent_at, from_name, from_address, to_addresses, subject, body, labels, fetched_at, "
        "EXISTS (SELECT 1 FROM pisa_sent_mail p WHERE p.gmail_message_id = email_messages.id), "
        'rfc_message_id, in_reply_to, "references" '
        "FROM email_messages WHERE sent_at >= %s AND sent_at < %s AND intake_status <> 'pending' "
        "AND NOT EXISTS (SELECT 1 FROM perception.intake i WHERE i.sense = 'mail' "
        "AND i.source_ref = email_messages.id) ORDER BY sent_at, id",
        (now - timedelta(days=days), started),
    ).fetchall()
    never = [
        str(r[0]).removeprefix(SENDER).casefold()
        for r in conn.execute(
            "SELECT subject_key FROM profile_claims WHERE state <> 'retired' AND kind = 'source' "
            "AND subject_key LIKE 'email_sender:%%'"
        ).fetchall()
    ]
    jobs = erasing(conn)
    out: list[tuple[Mail, str | None]] = []
    for r in rows:
        m = _mail(r, 10)
        if not reached(jobs, "mail", m.sent_at):
            out.append((m, _skipped_code(m, never, bool(r[9]))))
    return out


def window_count(conn: psycopg.Connection, now: datetime, days: int, *, off_ok: bool = False) -> int:
    """How many mails of the past `days` days the read would send to a model: what is stated before it runs.
    Writes nothing. With `off_ok` (the preview the app shows before the user signs the opt-in) perception
    need not be on: the window is then the mail sent before `now`."""
    found = _window(conn, now, days, off_ok=off_ok)
    return 0 if found is None else sum(1 for _, code in found if code is None)


def admit_window(conn: psycopg.Connection, now: datetime, days: int) -> int:
    """Queue the mail of the past `days` days (`_window`), each row marked `backfill`: the ones that may
    reach a model `pending`, the others `skipped` with their code. Returns how many are `pending`. The
    caller's transaction holds the PERCEPTION lock and keeps the read to once for each opt-in."""
    found = _window(conn, now, days) or []
    pending_ = 0
    for m, code in found:
        conn.execute(
            "INSERT INTO perception.intake (sense, source_ref, sent_at, enqueued_at, state, code, done_at, "
            "backfill) VALUES ('mail', %s, %s, %s, %s, %s, %s, true) ON CONFLICT DO NOTHING",
            (m.id, m.sent_at, now, "skipped" if code else "pending", code, now if code else None),
        )
        pending_ += code is None
    return pending_


STOPPED_FETCH = "fetch_failed"  # `backfill_stopped` when the worker could not fetch the window (a code only)
STOPPED_CAP = "cap"  # `backfill_stopped` when its own cap ended it
STOPPED_OWNER = "stopped"  # `backfill_stopped` when the user stopped it (`POST /v1/perception/backfill/stop`)
_SKIPPED_AS = {STOPPED_CAP: "backfill_cap", STOPPED_OWNER: "backfill_stopped"}  # its pending rows' code


def stop_backfill(conn: psycopg.Connection, now: datetime, code: str = STOPPED_CAP) -> int:
    """The past-days read stops: at its cap (`STOPPED_CAP`) or by the user (`STOPPED_OWNER`). Its `pending`
    rows are `skipped` (`backfill_cap`, `backfill_stopped`), and the read says why it stopped. New mail is
    untouched. Returns how many rows it skipped."""
    done = conn.execute(
        "UPDATE perception.intake SET state = 'skipped', code = %s, next_try = NULL, "
        "done_at = %s WHERE backfill AND state = 'pending'",
        (_SKIPPED_AS[code], now),
    )
    conn.execute("UPDATE perception.live SET backfill_stopped = %s WHERE one", (code,))
    return done.rowcount


def purge_fetched(conn: psycopg.Connection, cutoff: datetime, refs: Sequence[str] | None = None) -> int:
    """Delete the mail the past-days read fetched beyond what the store keeps (sent before `cutoff`, fetched
    since the read was asked, stored as context) once its queue row is no longer pending: read, skipped or
    failed. With `refs`, only those. Returns how many rows went; the matters they produced stay (they hold
    the mail's reference, never its text). Data minimisation and storage limitation (GDPR Art. 5(1)(c),
    (e))."""
    done = conn.execute(
        "DELETE FROM email_messages m USING perception.live l, perception.intake i "
        "WHERE l.one AND l.backfill_at IS NOT NULL AND i.sense = 'mail' AND i.source_ref = m.id "
        "AND i.backfill AND i.state <> 'pending' AND m.sent_at < %s AND m.fetched_at >= l.backfill_at "
        "AND m.intake_status = 'skipped' AND (%s::text[] IS NULL OR m.id = ANY(%s))",
        (cutoff, None if refs is None else list(refs), None if refs is None else list(refs)),
    )
    return done.rowcount


def purge_unqueued(conn: psycopg.Connection, cutoff: datetime, refs: Sequence[str]) -> int:
    """Delete fetched mail (`refs`, older than `cutoff`) that no queue row names: the preview's fetch, or a
    mail the window left out. A mail with a queue row is `purge_fetched`'s."""
    done = conn.execute(
        "DELETE FROM email_messages m WHERE m.id = ANY(%s) AND m.sent_at < %s "
        "AND m.intake_status = 'skipped' "
        "AND NOT EXISTS (SELECT 1 FROM perception.intake i WHERE i.sense = 'mail' AND i.source_ref = m.id)",
        (list(refs), cutoff),
    )
    return done.rowcount


def pending(conn: psycopg.Connection, now: datetime, limit: int) -> list[Row]:
    return [
        Row(r[0], r[1], r[2], int(r[3]), bool(r[4]))
        for r in conn.execute(
            "SELECT sense, source_ref, sent_at, attempts, backfill FROM perception.intake "
            "WHERE state = 'pending' "
            "AND (next_try IS NULL OR next_try <= %s) ORDER BY sent_at, source_ref LIMIT %s",
            (now, limit),
        ).fetchall()
    ]


def gmail_thread(m: Mail) -> str | None:
    """The thread reference of a mail with no RFC threading headers (Gmail over MCP): its Gmail thread id,
    prefixed so it cannot be a Message-ID. None when the mail has RFC headers (they name the
    thread) or no id."""
    if m.rfc_message_id or m.references or not m.thread_id:
        return None
    return f"gmail-thread:{m.thread_id}"


def mail_of(conn: psycopg.Connection, source_ref: str) -> Mail | None:
    r = conn.execute(
        "SELECT id, sent_at, from_name, from_address, to_addresses, subject, body, labels, fetched_at, "
        'rfc_message_id, in_reply_to, "references", thread_id FROM email_messages WHERE id = %s',
        (source_ref,),
    ).fetchone()
    return _mail(r, 9) if r else None


def skip(conn: psycopg.Connection, sense: str, ref: str, code: str, now: datetime) -> None:
    conn.execute(
        "UPDATE perception.intake SET state = 'skipped', code = %s, next_try = NULL, done_at = %s "
        "WHERE sense = %s AND source_ref = %s AND state = 'pending'",
        (code, now, sense, ref),
    )


def tried(conn: psycopg.Connection, sense: str, ref: str, code: str, now: datetime, attempts: int) -> str:
    """One more failed try: backed off, or `failed` after the third. Returns the state."""
    n = attempts + 1
    if n >= TRIES:
        conn.execute(
            "UPDATE perception.intake SET state = 'failed', code = %s, attempts = %s, next_try = NULL, "
            "done_at = %s WHERE sense = %s AND source_ref = %s",
            (code, n, now, sense, ref),
        )
        return "failed"
    conn.execute(
        "UPDATE perception.intake SET code = %s, attempts = %s, next_try = %s WHERE sense = %s "
        "AND source_ref = %s",
        (code, n, now + BACKOFF[min(n - 1, len(BACKOFF) - 1)], sense, ref),
    )
    return "pending"


def done(conn: psycopg.Connection, sense: str, ref: str, observation: bytes | None, now: datetime) -> None:
    conn.execute(
        "UPDATE perception.intake SET state = 'done', code = NULL, observation_id = %s, next_try = NULL, "
        "done_at = %s WHERE sense = %s AND source_ref = %s",
        (observation, now, sense, ref),
    )


def earlier_waiting(conn: psycopg.Connection, row: Row, now: datetime) -> bool:
    """An item of the same thread, sent earlier, is still `pending` (in its tries or its back-off): `row`
    waits for it, so the replay sees it stored, or marked unread, before this item's step (F4). The thread
    is the one `replay._UNREAD_BEFORE` reads in the observations: one names the other as its thread (a
    reply's first `References` entry is the root's Message-ID), or both name the same one; with no RFC
    headers on either (Gmail over MCP) the Gmail thread id is the thread (`gmail_thread`). Bounded: a row
    pending for more than `WAIT_MAX` since it was queued holds nothing back; its own tries end at the
    third (`tried`)."""
    found = conn.execute(
        "SELECT 1 FROM perception.intake a JOIN email_messages ma ON ma.id = a.source_ref, "
        "email_messages mb WHERE mb.id = %(ref)s AND a.sense = %(sense)s AND a.state = 'pending' "
        "AND a.source_ref <> %(ref)s AND (a.sent_at, a.source_ref) < (%(at)s, %(ref)s) "
        "AND a.enqueued_at > %(since)s AND ("
        '(ma."references"[1] IS NOT NULL AND ma."references"[1] = mb."references"[1]) '
        'OR mb."references"[1] = ma.rfc_message_id OR ma."references"[1] = mb.rfc_message_id '
        'OR (ma.rfc_message_id IS NULL AND mb.rfc_message_id IS NULL AND ma."references" IS NULL '
        "AND mb.\"references\" IS NULL AND ma.thread_id <> '' AND ma.thread_id = mb.thread_id)) LIMIT 1",
        {"ref": row.source_ref, "sense": row.sense, "at": row.sent_at, "since": now - WAIT_MAX},
    ).fetchone()
    return found is not None


def unread(
    conn: psycopg.Connection,
    sense: str,
    ref: str,
    observation: bytes,
    now: datetime,
    attempts: int,
    code: str = "plan_invalid",
) -> None:
    """The item's last try failed and it was stored unread (`item.store`): the row stays `failed` with its
    code, and names the observation, so the retention and the erase reach them together."""
    conn.execute(
        "UPDATE perception.intake SET state = 'failed', code = %s, attempts = %s, "
        "next_try = NULL, observation_id = %s, done_at = %s WHERE sense = %s AND source_ref = %s",
        (code, attempts, observation, now, sense, ref),
    )
