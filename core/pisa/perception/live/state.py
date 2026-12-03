"""The opt-in state (design 2): one row, `perception.live`. The route belongs to the API; it calls these.

Nothing here reads a clock: the caller passes `now`. Codes and counts only.
"""

from dataclasses import dataclass
from datetime import datetime

import psycopg
from psycopg.types.json import Jsonb


@dataclass(frozen=True)
class State:
    """`perception.live` and the queue's counts, for `GET /v1/perception` (codes and counts only)."""

    enabled: bool
    started_at: datetime | None
    stopped_at: datetime | None
    paused_code: str | None
    paused_since: datetime | None
    pending: int
    done: int
    skipped: int
    failed: int


def read_state(conn: psycopg.Connection) -> State:
    row = conn.execute(
        "SELECT enabled, started_at, stopped_at, paused FROM perception.live WHERE one"
    ).fetchone() or (False, None, None, None)  # no row: reading was never turned on
    counts = {
        str(r[0]): int(r[1])
        for r in conn.execute("SELECT state, count(*) FROM perception.intake GROUP BY state").fetchall()
    }
    paused = row[3] or {}
    since = paused.get("since")
    return State(
        enabled=bool(row[0]),
        started_at=row[1],
        stopped_at=row[2],
        paused_code=paused.get("code"),
        paused_since=datetime.fromisoformat(since) if since else None,
        pending=counts.get("pending", 0),
        done=counts.get("done", 0),
        skipped=counts.get("skipped", 0),
        failed=counts.get("failed", 0),
    )


def enabled(conn: psycopg.Connection) -> bool:
    row = conn.execute("SELECT enabled FROM perception.live WHERE one").fetchone()
    return bool(row and row[0])


def set_on(conn: psycopg.Connection, now: datetime) -> None:
    """Reading starts at `now`: `started_at` and the high-water mark are the opt-in instant, so no mail sent
    or fetched before it is read (no backfill, D6). A later "on" starts again: the mail in between is not
    read. The caller's transaction holds the PERCEPTION lock."""
    conn.execute(
        "INSERT INTO perception.live (one, enabled, started_at, enqueued_thru, hour_checked) "
        "VALUES (true, true, %s, %s, %s) ON CONFLICT (one) DO UPDATE SET enabled = true, "
        "started_at = EXCLUDED.started_at, enqueued_thru = EXCLUDED.enqueued_thru, stopped_at = NULL, "
        "paused = NULL, hour_checked = EXCLUDED.hour_checked",
        (now, now, now),
    )


def set_off(conn: psycopg.Connection, now: datetime) -> None:
    """Reading stops, in the caller's one transaction: pending rows are skipped `off`, the plans kept for
    them are dropped, released questions expire. What the store holds stays under retention (D7)."""
    conn.execute(
        "UPDATE perception.live SET enabled = false, stopped_at = %s, paused = NULL WHERE one", (now,)
    )
    conn.execute(
        "UPDATE perception.intake SET state = 'skipped', code = 'off', next_try = NULL, done_at = %s "
        "WHERE state = 'pending'",
        (now,),
    )
    conn.execute("DELETE FROM perception.model_output WHERE observation_id IS NULL")
    conn.execute("UPDATE perception.question SET state = 'expired' WHERE state = 'released'")


def pause(conn: psycopg.Connection, code: str, now: datetime) -> None:
    """The loop stops trying for a reason outside the items (design 1.8); a pause keeps its first instant."""
    conn.execute(
        "UPDATE perception.live SET paused = CASE WHEN paused ->> 'code' = %s THEN paused "
        "ELSE %s END WHERE one",
        (code, Jsonb({"code": code, "since": now.isoformat()})),
    )


def resume(conn: psycopg.Connection) -> None:
    conn.execute("UPDATE perception.live SET paused = NULL WHERE one AND paused IS NOT NULL")
