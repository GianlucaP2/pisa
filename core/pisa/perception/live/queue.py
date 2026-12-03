"""The queue (`perception.intake`, design 1.4): one row per source item, in `sent_at` order."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

import psycopg

from pisa.domain.mail import may_go_to_model

BACKOFF = (timedelta(minutes=2), timedelta(minutes=10), timedelta(hours=1))


@dataclass(frozen=True)
class Row:
    sense: str
    source_ref: str
    sent_at: datetime
    attempts: int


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


SENDER = "email_sender:"  # the user's "never from this sender" rule (`services.email_rules`)


def _skipped_code(m: Mail, never: Sequence[str], pisa_sent: bool) -> str | None:
    if not may_go_to_model(list(m.labels)):
        return "label"
    if pisa_sent:
        return "own_mail"
    if m.from_address and m.from_address.casefold() in never:
        return "never_sender"
    return None


def admit(conn: psycopg.Connection, now: datetime) -> int:
    """Insert the mail synced since the high-water mark and sent since the opt-in, then move the mark. A mail
    that must never reach a model (a label, pisa's own sent mail, the user's "never from this sender") is
    inserted `skipped` with its code. A first read still `pending` waits (not enqueued yet). Returns how many
    rows were inserted."""
    row = conn.execute(
        "SELECT started_at, enqueued_thru FROM perception.live WHERE one AND enabled"
    ).fetchone()
    if row is None or row[0] is None:
        return 0
    started, thru = row
    rows = conn.execute(
        "SELECT id, sent_at, from_name, from_address, to_addresses, subject, body, labels, fetched_at, "
        "EXISTS (SELECT 1 FROM pisa_sent_mail p WHERE p.gmail_message_id = email_messages.id) "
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
    inserted = 0
    high = thru or started
    for r in rows:
        m = Mail(r[0], r[1], r[2], r[3], tuple(r[4]), r[5], r[6], tuple(r[7]), r[8])
        code = _skipped_code(m, never, bool(r[9]))
        got = conn.execute(
            "INSERT INTO perception.intake (sense, source_ref, sent_at, enqueued_at, state, code, done_at) "
            "VALUES ('mail', %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (m.id, m.sent_at, now, "skipped" if code else "pending", code, now if code else None),
        )
        inserted += got.rowcount
        high = max(high, m.fetched_at)
    conn.execute("UPDATE perception.live SET enqueued_thru = %s WHERE one", (high,))
    return inserted


def pending(conn: psycopg.Connection, now: datetime, limit: int) -> list[Row]:
    return [
        Row(r[0], r[1], r[2], int(r[3]))
        for r in conn.execute(
            "SELECT sense, source_ref, sent_at, attempts FROM perception.intake WHERE state = 'pending' "
            "AND (next_try IS NULL OR next_try <= %s) ORDER BY sent_at, source_ref LIMIT %s",
            (now, limit),
        ).fetchall()
    ]


def mail_of(conn: psycopg.Connection, source_ref: str) -> Mail | None:
    r = conn.execute(
        "SELECT id, sent_at, from_name, from_address, to_addresses, subject, body, labels, fetched_at "
        "FROM email_messages WHERE id = %s",
        (source_ref,),
    ).fetchone()
    return Mail(r[0], r[1], r[2], r[3], tuple(r[4]), r[5], r[6], tuple(r[7]), r[8]) if r else None


def skip(conn: psycopg.Connection, sense: str, ref: str, code: str, now: datetime) -> None:
    conn.execute(
        "UPDATE perception.intake SET state = 'skipped', code = %s, next_try = NULL, done_at = %s "
        "WHERE sense = %s AND source_ref = %s AND state = 'pending'",
        (code, now, sense, ref),
    )


def tried(conn: psycopg.Connection, sense: str, ref: str, code: str, now: datetime, attempts: int) -> str:
    """One more failed try: backed off, or `failed` after the third. Returns the state."""
    n = attempts + 1
    if n >= 3:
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
