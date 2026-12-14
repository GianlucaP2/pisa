"""The opt-in state (design 2): one row, `perception.live`. The route belongs to the API; it calls these.

Nothing here reads a clock: the caller passes `now`. Codes and counts only.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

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
    # the one past-days read of this opt-in (D-188): None while none was asked, else what it stated and did
    backfill: "Backfill | None" = None


@dataclass(frozen=True)
class Backfill:
    """The past-days read, counts and codes only: the days signed, the mails stated before it ran, the cap,
    how many are read so far, and `stopped` (`cap` when the cap ended it)."""

    days: int
    asked_at: datetime
    mails: int | None  # None until the worker has fetched the window and counted it
    cap_eur: Decimal | None
    read: int
    stopped: str | None
    state: str  # `running`, `done`, `stopped_at_cap`, `stopped` or `failed`

    @property
    def total(self) -> int | None:
        return self.mails


def read_state(conn: psycopg.Connection) -> State:
    row = conn.execute(
        "SELECT enabled, started_at, stopped_at, paused, backfill_days, backfill_at, backfill_mails, "
        "backfill_cap_eur, backfill_stopped FROM perception.live WHERE one"
    ).fetchone() or (False, None, None, None, None, None, None, None, None)  # no row: never turned on
    counts = {
        str(r[0]): int(r[1])
        for r in conn.execute("SELECT state, count(*) FROM perception.intake GROUP BY state").fetchall()
    }
    paused = row[3] or {}
    since = paused.get("since")
    backfill = None
    if row[4] is not None:
        done = conn.execute(
            "SELECT count(*) FILTER (WHERE state IN ('done', 'failed')), "
            "count(*) FILTER (WHERE state = 'pending') "
            "FROM perception.intake WHERE backfill"
        ).fetchone()
        read, waiting = (int(done[0]), int(done[1])) if done else (0, 0)
        off = conn.execute(
            "SELECT count(*) FROM perception.intake WHERE backfill AND code = 'off'"
        ).fetchone()
        if row[8] == "cap":
            shown = "stopped_at_cap"
        elif row[8] == "fetch_failed":
            shown = "failed"
        elif row[8] == "stopped":
            shown = "stopped"  # the user stopped the read; reading itself stays on
        elif not row[0] and (row[6] is None or (off and off[0])):
            shown = "stopped"  # reading was turned off before the read was through
        else:
            shown = "running" if row[6] is None or waiting else "done"
        backfill = Backfill(
            int(row[4]), row[5], None if row[6] is None else int(row[6]),
            None if row[7] is None else Decimal(row[7]), read, row[8], shown,
        )  # fmt: skip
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
        backfill=backfill,
    )


def enabled(conn: psycopg.Connection) -> bool:
    row = conn.execute("SELECT enabled FROM perception.live WHERE one").fetchone()
    return bool(row and row[0])


def set_on(conn: psycopg.Connection, now: datetime) -> None:
    """Reading starts at `now`: `started_at` and the high-water mark are the opt-in instant, so no mail sent
    or fetched before it is read, except through the one signed read of the past days (`queue.admit_window`,
    D-188), which a new opt-in may ask again. A later "on" starts again: the mail in between is not read. The
    caller's transaction holds the PERCEPTION lock."""
    conn.execute(
        "INSERT INTO perception.live (one, enabled, started_at, enqueued_thru, hour_checked) "
        "VALUES (true, true, %s, %s, %s) ON CONFLICT (one) DO UPDATE SET enabled = true, "
        "started_at = EXCLUDED.started_at, enqueued_thru = EXCLUDED.enqueued_thru, stopped_at = NULL, "
        "paused = NULL, hour_checked = EXCLUDED.hour_checked, backfill_days = NULL, backfill_at = NULL, "
        "backfill_mails = NULL, backfill_cap_eur = NULL, backfill_stopped = NULL",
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
