"""The passes (design 1.5): the orders the simulator measured, as the product runs them. Each takes one open
transaction of the caller, who holds the PERCEPTION lock. `now` is the caller's instant on the user's time
line (never read here); `zone` is the zone pisa follows."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import psycopg

from pisa.perception.live.deps import Deps
from pisa.perception.store import contradiction, copass, overdue
from pisa.perception.store import questions as questionsmod

KEPT = timedelta(days=1)  # a turn row or an unattached plan older than this is deleted by the night


@dataclass(frozen=True)
class Night:
    """What the night's pass did, counts only. The blobs' files are removed after the commit (the caller
    drains them), so `blobs_drained` is the caller's to fill."""

    corroborated: int
    contradictions: int
    released: int
    expired_turns: int
    blobs_drained: int = 0


# `on_release(released)` is called right after the release, before the pass goes on, inside the transaction:
# the simulator's bookkeeping of what was asked (it must see the store as the release left it). The product
# passes none.
OnRelease = Callable[[questionsmod.Released], None]


def after_item(
    conn: psycopg.Connection, now: datetime, zone: str, d: Deps, *, on_release: OnRelease | None = None
) -> questionsmod.Released:
    """refresh -> release -> know."""
    questionsmod.refresh(conn, d.types, d.calibration, d.questions)
    released = questionsmod.release(conn, now, d.questions, zone, types=d.types)
    if on_release is not None:
        on_release(released)
    overdue.know(conn, now)
    return released


def hour(
    conn: psycopg.Connection, now: datetime, zone: str, d: Deps, *, on_release: OnRelease | None = None
) -> overdue.Checked:
    """refresh -> release(guards_only) -> know -> overdue.check: the questions whose answer would prevent a
    pending alarm come first, so they are asked before the alarm's valve."""
    questionsmod.refresh(conn, d.types, d.calibration, d.questions)
    released = questionsmod.release(conn, now, d.questions, zone, types=d.types, guards_only=True)
    if on_release is not None:
        on_release(released)
    overdue.know(conn, now)
    return overdue.check(conn, now, d.types, zone)


def night(
    conn: psycopg.Connection,
    now: datetime,
    zone: str,
    d: Deps,
    *,
    between: Callable[[], None] | None = None,
    on_release: OnRelease | None = None,
) -> Night:
    """copass.nightly -> contradiction.nightly -> old turns and unattached plans deleted -> know -> refresh ->
    release -> know. No model call. `between` runs just before the refresh (the simulator's answers that fell
    due); the product passes none."""
    records = copass.records_of(d.field_maps, d.types.facets_of, d.types.events)
    done = copass.nightly(conn, corroboration=d.rule, records=records, types=d.types, known=now)
    found = contradiction.nightly(conn, types=d.types)
    turns = conn.execute("DELETE FROM perception.turn WHERE started_at < %s", (now - KEPT,)).rowcount
    conn.execute(
        "DELETE FROM perception.model_output WHERE observation_id IS NULL AND kept_at < %s", (now - KEPT,)
    )
    overdue.know(conn, now)
    if between is not None:
        between()
    questionsmod.refresh(conn, d.types, d.calibration, d.questions)
    released = questionsmod.release(conn, now, d.questions, zone, types=d.types)
    if on_release is not None:
        on_release(released)
    overdue.know(conn, now)
    return Night(len(done.added), len(found.found), len(released.released), turns)


def after_answer(conn: psycopg.Connection, now: datetime, zone: str, d: Deps) -> None:
    """refresh -> know; never a release (an answer cannot spend the day's budget)."""
    questionsmod.refresh(conn, d.types, d.calibration, d.questions)
    overdue.know(conn, now)
