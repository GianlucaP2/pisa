"""Overdue with late withdrawal (spec 3.6, T5.4): an expectation past its window raises a surprise; a late
arrival that meets it withdraws the surprise.

`check(conn, now, types, zone)` is the overdue check. `now` is a time on the store's valid-time axis, given by
the caller (the product's check passes the server's time; the simulator passes its own instant), never read
from a clock here. Inside the caller's transaction it marks every `open` expectation whose window has an end
and whose grace after that end has run out at or before `now` as `missed` (`missed_at = now`): the grace is
the playbook line's `grace`, business days in the user's time zone `zone` (`grace_end`; Saturday and Sunday
are no business days, and public holidays are not counted: the product holds no calendar of them). For
each whose `on_miss` is not `ignore`, and whose step did not come by another route (`met_elsewhere`: an
event of the awaited kind, through one of the line's senses, from the entry on, in another matter that binds
the same entity in a role the line's cues name by a key facet, such as the parcel a sale's label and a
courier record both name; W7-1), it records an `overdue` surprise (migration 0013): scope `matter`, the matter
(`node_a`, `matter_id`), the event that opened the expectation (`node_b`), the expectation, the expected
event kind (`slot`), the due time (`due_at`, the window's end: the grace delays the alarm, not the due time).
Its `detected_at` is `now`, the check's own time on the valid-time axis. One row per expectation (`idem`, a
digest of its id): a row withdrawn or cleared before is opened again when the expectation is missed again.

**Held for its question** (A1's W8-2 ruling (iii)): while a step the replay holds for the user's word
(`needs_confirmation` or `outside_only`) that would leave the state the expectation awaits from, entered after
it, with a clean support of its own (`replay.outside_only` false: never a lure's or an injected line's), on a
live edge the user has not spoken for, awaits its `confirm_step` question, the alarm is held (`hold_until`):
the expectation stays `open`. So is it (A1's W8-3 ruling 2) while an unanchored claim that would end the wait
(`questions.wait_claim`: held `outside_only` or as a `hypothesis`, a step the state awaits or a cancellation,
from no sender in doubt) awaits its question: the same valve. The release valve: a question not released yet
holds it to the end of the user's day (in `zone`) on which the grace ran out, its budget window; a released
one, to its `expires_at`. Once that instant passes with the question still unreleased, or expired unanswered,
the alarm fires at the next check with its normal due time (A1's W8-4 ruling 1: `guards` names the questions
not released yet that hold an alarm whose window has ended, before their valve, and `questions.release`
releases them first, within the day's budget); a no makes the step no longer held, so it fires at once; a yes
applies the step, which leaves the state, so the wait is cancelled and nothing fires. Nothing is silenced for
good: every hold ends at a bounded instant (`next_due` counts it).

**First known** (A1's W9 ruling 2, migration 0021): `know(conn, now)` stamps every expectation not stamped yet
with `known_at = now`, the caller's valid-time instant (the writer calls it after the writes that derived the
rows, in the user's time line; never a server clock). A wait first known after its grace ran out (an item
ingested late, while the step that would end it is already stored) takes its unreleased question's valve from
that instant: the end of the user's day on which it was first known (`_valve`), so the question can be asked
before the alarm fires; the valve still ends at most one user-day after first knowledge. Any other wait,
or one not stamped, keeps the valve of its grace's day. `check` returns the expectations it held
(`Checked.held`), for the measure "alarm held for a question that never came".

`withdraw(conn, expectation, met_by)` is called by the expectation rebuild (`store.expectation.rebuild`) when
an event meets a missed expectation: the open surprise becomes `withdrawn`, with `met_by` (the event) and
`withdrawn_at`, the valid time of the evidence that met it (the earliest start of `t_valid` among the
observations that support the event: a late arrival is withdrawn as of when its step happened), never the
time the replay that saw it ran. The replay that places the late event (on the late item's ingest) is the
one that withdraws. `clear(conn, expectations)` clears the open overdue surprises of expectations no replay
derives any more (their matter state was rebuilt without them). `reopen(conn, matter)` undoes a withdrawal
that no longer holds (the event that met the line is erased, or no longer meets it): the line is missed
again at the instant it was first missed (migration 0020), and its surprise is open again.

A surprise never changes a grade, a state or a candidate route. Each raised, withdrawn or cleared row writes
one `change_log` row (op `surprise`, codes only).
"""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any
from uuid import UUID, uuid4

import psycopg

from pisa.catalog.graph import GraphTypes
from pisa.perception import when as whenmod

KIND = "overdue"
SCOPE = "matter"
OP = "surprise"
AGENT = "overdue.check"
DEFAULT_GRACE = 1  # business days (the catalog's default for a line's `grace`)


def idem(expectation: UUID) -> bytes:
    return hashlib.sha256(f"{KIND}/{expectation}".encode()).digest()


def _scope_key(matter: UUID) -> bytes:
    return hashlib.sha256(f"{SCOPE}/{matter}".encode()).digest()


def _journal(conn: psycopg.Connection, op_id: UUID, surprise: UUID, codes: Sequence[str]) -> None:
    conn.execute(
        "INSERT INTO perception.change_log (op_id, actor, agent, op, target_kind, target_id, codes) "
        "VALUES (%s, 'code', %s, %s, 'surprise', %s, %s)",
        (op_id, AGENT, OP, surprise, list(codes)),
    )


@dataclass(frozen=True)
class Checked:
    missed: tuple[UUID, ...] = ()  # expectations the check marked missed
    raised: tuple[UUID, ...] = ()  # overdue surprises raised or opened again
    held: tuple[UUID, ...] = ()  # expectations past their grace whose alarm a pending question holds


# the open expectations whose window has ended by `now` (the grace is added in code), with the matter's type
_ENDED_READ = """
SELECT x.id, n.type, x.rule_ref, upper(x.time_window), x.matter_id, x.opened_by, x.on_miss, x.known_at
FROM perception.expectation x
JOIN perception.node n ON n.id = x.matter_id
WHERE x.state = 'open' AND NOT upper_inf(x.time_window) AND upper(x.time_window) <= %(now)s
"""
_ENDED = _ENDED_READ + "FOR UPDATE OF x\n"
_MISS = """
UPDATE perception.expectation x SET state = 'missed', missed_at = %(now)s
FROM perception.node n
WHERE x.id = ANY(%(ids)s) AND x.state = 'open' AND n.id = x.matter_id
RETURNING x.id, x.matter_id, x.opened_by, x.event_type, upper(x.time_window), x.on_miss, n.type, x.senses,
    x.cues
"""


def grace_end(end: datetime, grace: int, zone: tzinfo) -> datetime:
    """`end` plus `grace` business days in `zone` (see the module docstring): each day is a calendar day at
    the same wall time, and a Saturday or Sunday it lands on moves it to the Monday."""
    local = end.astimezone(zone)
    for _ in range(grace):
        local += timedelta(days=1)
        while local.weekday() >= 5:
            local += timedelta(days=1)
    return local.astimezone(UTC)


def grace_of(types: GraphTypes, matter_type: str, rule_ref: str) -> int:
    """The grace of the line `rule_ref` (`expect.<i>`) of the playbook of a matter node type; the default
    when the playbook or the line is not found (a row of a playbook since changed, before its replay)."""
    m = types.matters.get(matter_type.removeprefix("matter."))
    head, _, n = rule_ref.partition(".")
    if m is None or head != "expect" or not n.isdigit() or int(n) >= len(m.expect):
        return DEFAULT_GRACE
    return m.expect[int(n)].grace


def _zone(zone: str) -> tzinfo:
    tz = whenmod.zone_of(zone)
    if tz is None:
        raise ValueError("unknown_zone")
    return tz


_RAISE = """
INSERT INTO perception.surprise (id, kind, scope, scope_key, matter_id, slot, node_a, node_b, expectation_id,
    due_at, idem, op_id, detected_at)
VALUES (%s, 'overdue', 'matter', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (idem) DO UPDATE SET state = 'open', cleared_at = NULL, withdrawn_at = NULL, met_by = NULL,
    due_at = EXCLUDED.due_at, detected_at = EXCLUDED.detected_at
WHERE perception.surprise.state <> 'open'
RETURNING id
"""


# an event of an awaited kind, through one of the line's senses, from the entry on, in another matter that
# binds (by a role) the same entity (canonical) as this matter binds in one of `roles`: it came another way
_ELSEWHERE = """
SELECT EXISTS (
    SELECT 1 FROM perception.edge r
    JOIN perception.node x ON x.id = r.to_id
    JOIN perception.node y ON y.canonical_id = x.canonical_id
    JOIN perception.edge r2 ON r2.to_id = y.id AND r2.type = 'role' AND r2.status = 'live'
        AND upper_inf(r2.sys)
    JOIN perception.node m2 ON m2.id = r2.from_id AND m2.canonical_id <> (
        SELECT canonical_id FROM perception.node WHERE id = %(m)s)
    JOIN perception.edge p ON p.to_id = m2.id AND p.type = 'part_of' AND p.status = 'live'
        AND upper_inf(p.sys)
    JOIN perception.node e ON e.id = p.from_id AND e.type = ANY(%(types)s)
    JOIN perception.support s ON s.target_kind = 'node' AND s.target_id = e.id
    JOIN perception.observation o ON o.id = s.observation_id AND o.sense = ANY(%(senses)s)
    WHERE r.from_id = %(m)s AND r.type = 'role' AND r.status = 'live' AND upper_inf(r.sys)
      AND r.label = ANY(%(roles)s)
      AND coalesce(lower(e.valid), o.t_captured) >= (
          SELECT coalesce(lower(n.valid), '-infinity') FROM perception.node n WHERE n.id = %(opened)s))
"""


def key_roles(types: GraphTypes, matter_type: str, cues: Sequence[str]) -> list[str]:
    """The roles a line's cues name through a key facet (`parcel.tracking_number`): an entity bound there is
    the same thing wherever it is bound. A name (`venue.name`) is no such tie."""
    m = types.matters.get(matter_type.removeprefix("matter."))
    out: list[str] = []
    for cue in cues:
        role, dot, facet = cue.partition(".")
        if m is None or not dot or role in out:
            continue
        if any(types.facets_of(t).get(facet) == "key" for t in m.role_types(role)):
            out.append(role)
    return out


def met_elsewhere(conn: psycopg.Connection, types: GraphTypes, row: Sequence[Any]) -> bool:
    """The awaited step came by another route (see `_ELSEWHERE`): the alarm would be false."""
    _, matter, matter_type, opened_by, event_type, senses, cues = row
    roles = key_roles(types, matter_type, cues)
    if not roles:
        return False
    found = conn.execute(
        _ELSEWHERE,
        {"m": matter, "opened": opened_by, "roles": roles, "senses": list(senses),
         "types": [f"event.{k}" for k in event_type.split("|")]},
    ).fetchone()  # fmt: skip
    return bool(found and found[0])


# the steps the replay holds for the user's word that leave the state the expectation's entry entered, after
# that entry, on a live edge the user has not spoken for
_HELD_AFTER = """
SELECT ms.edge_id, ms.reasons[1], ms.from_state FROM perception.matter_state ms
JOIN perception.matter_state entry ON entry.matter_id = ms.matter_id AND entry.event_id = %(opened)s
JOIN perception.edge e ON e.edge_id = ms.edge_id AND upper_inf(e.sys) AND e.status = 'live'
WHERE ms.matter_id = %(m)s AND NOT ms.applied AND ms.reasons[1] = ANY(%(held)s) AND ms.seq > entry.seq
  AND ms.from_state = entry.to_state
  AND NOT EXISTS (SELECT 1 FROM perception.support o WHERE o.target_kind = 'edge'
                  AND o.target_id = ms.edge_id AND o.kind = 'owner')
ORDER BY ms.seq
"""
# the confirm_step questions that name an edge, and where each stands
_ASKED = """
SELECT id, state, expires_at FROM perception.question
WHERE kind = 'confirm_step' AND about @> %(about)s AND state IN ('candidate', 'released')
"""
QUESTION_HELD = ("needs_confirmation", "outside_only")  # the held steps a confirm question asks about
WAIT_HELD = (
    "outside_only",
    "hypothesis",
)  # an unanchored claim that would end the wait (`questions.wait_claim`)


def day_end(at: datetime, zone: tzinfo) -> datetime:
    """The end of the user's day (midnight in `zone`) on which `at` falls: the one day boundary of the night
    step and every daily job (the valve, the night's passes, the question manager's step at night)."""
    local = at.astimezone(zone)
    start = datetime.combine(local.date(), datetime.min.time(), zone)
    return (start + timedelta(days=1)).astimezone(UTC)


def _valve(grace: datetime, known: datetime | None, zone: tzinfo) -> datetime:
    """The valve of an unreleased question that holds an alarm whose grace runs out at `grace`, of a wait the
    store first knew of at `known` (see the module docstring): the end of the user's day on which the grace
    ran out, or on which the wait was first known when that came later."""
    return day_end(known if known is not None and known > grace else grace, zone)


def know(conn: psycopg.Connection, now: datetime) -> int:
    """Stamp every expectation the store holds and has not stamped yet as first known at `now`, the caller's
    valid-time instant (migration 0021); the number stamped. Inside the caller's transaction."""
    return conn.execute(
        "UPDATE perception.expectation SET known_at = %s WHERE known_at IS NULL", (now,)
    ).rowcount


def holding(
    conn: psycopg.Connection,
    types: GraphTypes,
    zone: tzinfo,
    matter: UUID,
    opened_by: UUID,
    grace: datetime,
    known: datetime | None,
) -> dict[UUID, datetime]:
    """The questions that hold the alarm of the expectation of `matter` opened by `opened_by`, whose grace
    runs out at `grace`, first known at `known` (see the module docstring), each with its valve: the
    `confirm_step` questions, candidate or released, about the held steps with a clean support or a claim that
    ends the wait."""
    rows = conn.execute(
        _HELD_AFTER, {"m": matter, "opened": opened_by, "held": sorted({*QUESTION_HELD, *WAIT_HELD})}
    ).fetchall()
    if not rows:
        return {}
    from psycopg.types.json import Jsonb

    from pisa.perception.store import questions, replay  # replay imports this module through expectation

    events = {e.edge_id: e for e in replay.load(conn, matter, types=types)}
    node = conn.execute("SELECT type FROM perception.node WHERE id = %s", (matter,)).fetchone()
    out: dict[UUID, datetime] = {}
    for edge, reason, from_state in rows:
        e = events.get(edge)
        if e is None:
            continue
        clean = reason in QUESTION_HELD and not replay.outside_only(e)
        if not clean and not (
            reason in WAIT_HELD
            and node is not None
            and questions.wait_claim(conn, matter, node[0], from_state, f"event.{e.kind}", edge, types)
        ):
            continue  # no clean support of its own and no claim that ends the wait (a lure, an injected line)
        for qid, state, expires in conn.execute(
            _ASKED, {"about": Jsonb([{"kind": "edge", "id": str(edge)}])}
        ).fetchall():
            valve = expires if state == "released" and expires is not None else _valve(grace, known, zone)
            out[qid] = max(valve, out.get(qid, valve))
    return out


def hold_until(
    conn: psycopg.Connection,
    types: GraphTypes,
    zone: tzinfo,
    matter: UUID,
    opened_by: UUID,
    grace: datetime,
    known: datetime | None,
) -> datetime | None:
    """Until when the alarm of the expectation of `matter` opened by `opened_by`, whose grace runs out at
    `grace`, first known at `known`, is held for a question (see the module docstring): the latest valve of
    the questions that hold it (`holding`); None when nothing holds it."""
    valves = holding(conn, types, zone, matter, opened_by, grace, known).values()
    return max(valves) if valves else None


def guards(conn: psycopg.Connection, now: datetime, types: GraphTypes, zone: str) -> dict[UUID, datetime]:
    """The candidate questions whose answer would prevent a pending alarm (A1's W8-4 ruling 1): for each open
    expectation whose window has ended by `now` and that raises an alarm, the questions not released yet that
    hold it (`holding`), while their valve (`_valve`: the end of the user's day on which the grace runs out,
    or on which a wait known later was first known) has not passed; each with the earliest such valve.
    `questions.release` releases them first, so that the answer can come before the alarm would fire; once
    the valve has passed, releasing one would only delay the alarm, so it is no guard any more."""
    tz = _zone(zone)
    rows = conn.execute(_ENDED_READ, {"now": now}).fetchall()
    out: dict[UUID, datetime] = {}
    for _, type_, ref, end, matter, opened_by, on_miss, known in rows:
        if on_miss == "ignore":
            continue
        grace = grace_end(end, grace_of(types, type_, ref), tz)
        valve = _valve(grace, known, tz)
        if valve <= now:
            continue
        for qid in holding(conn, types, tz, matter, opened_by, grace, known):
            out[qid] = min(valve, out.get(qid, valve))
    if not out:
        return out
    pending = {
        r[0]
        for r in conn.execute(
            "SELECT id FROM perception.question WHERE id = ANY(%s) AND state = 'candidate'", (list(out),)
        ).fetchall()
    }
    return {q: v for q, v in out.items() if q in pending}


def fires_at(
    conn: psycopg.Connection, types: GraphTypes, zone: tzinfo, row: Sequence[Any]
) -> tuple[datetime, bool]:
    """When the overdue check may first mark an open expectation (`_ENDED`'s row) missed: its grace's end, or
    the end of the hold its question keeps on its alarm (`hold_until`; a line whose `on_miss` is `ignore`
    raises no alarm, so nothing holds it); and whether a hold set it."""
    _, type_, ref, end, matter, opened_by, on_miss, known = row
    grace = grace_end(end, grace_of(types, type_, ref), zone)
    if on_miss == "ignore":
        return grace, False
    held = hold_until(conn, types, zone, matter, opened_by, grace, known)
    return (held, True) if held is not None and held > grace else (grace, False)


def check(conn: psycopg.Connection, now: datetime, types: GraphTypes, zone: str) -> Checked:
    """The overdue check at `now` in the user's time zone `zone` (see the module docstring)."""
    tz = _zone(zone)
    op_id = uuid4()
    ended = conn.execute(_ENDED, {"now": now}).fetchall()
    due: list[UUID] = []
    held: list[UUID] = []
    for row in ended:
        if grace_end(row[3], grace_of(types, row[1], row[2]), tz) > now:
            continue
        at, hold = fires_at(conn, types, tz, row)
        if at <= now:
            due.append(row[0])
        elif hold:
            held.append(row[0])
    if not due:
        return Checked(held=tuple(sorted(held, key=str)))
    rows = sorted(conn.execute(_MISS, {"now": now, "ids": due}).fetchall(), key=lambda r: str(r[0]))
    raised: list[UUID] = []
    for x, matter, opened_by, event_type, due, on_miss, matter_type, senses, cues in rows:
        if on_miss == "ignore":
            continue
        if met_elsewhere(conn, types, (x, matter, matter_type, opened_by, event_type, senses, cues)):
            continue
        row = conn.execute(
            _RAISE,
            (uuid4(), _scope_key(matter), matter, event_type, matter, opened_by, x, due, idem(x), op_id, now),
        ).fetchone()
        if row is not None:
            raised.append(row[0])
            _journal(conn, op_id, row[0], [KIND, event_type, on_miss])
    return Checked(tuple(r[0] for r in rows), tuple(raised), tuple(sorted(held, key=str)))


# the withdrawal's time is the valid time of the evidence that met the expectation (the earliest start of
# `t_valid` among the observations that support the event), never the time the replay ran
_WITHDRAW = """
UPDATE perception.surprise SET state = 'withdrawn', met_by = %(met_by)s,
    withdrawn_at = COALESCE(
        (SELECT min(lower(o.t_valid)) FROM perception.support s JOIN perception.observation o
         ON o.id = s.observation_id WHERE s.target_kind = 'node' AND s.target_id = %(met_by)s),
        clock_timestamp())
WHERE kind = 'overdue' AND expectation_id = %(x)s AND state = 'open'
RETURNING id, slot
"""


def withdraw(conn: psycopg.Connection, expectation: UUID, met_by: UUID) -> list[UUID]:
    """Withdraw the open overdue surprise of `expectation`, met late by the event `met_by`."""
    rows = conn.execute(_WITHDRAW, {"met_by": met_by, "x": expectation}).fetchall()
    op_id = uuid4()
    for sid, slot in rows:
        _journal(conn, op_id, sid, [KIND, slot, "withdrawn"])
    return [r[0] for r in rows]


def clear(conn: psycopg.Connection, expectations: Sequence[UUID]) -> list[UUID]:
    """Clear the open overdue surprises of expectations that are no longer derived."""
    rows = conn.execute(
        "UPDATE perception.surprise SET state = 'cleared', cleared_at = clock_timestamp() "
        "WHERE kind = 'overdue' AND expectation_id = ANY(%s) AND state = 'open' RETURNING id, slot",
        (list(expectations),),
    ).fetchall()
    op_id = uuid4()
    for sid, slot in sorted(rows, key=lambda r: str(r[0])):
        _journal(conn, op_id, sid, [KIND, slot, "cleared"])
    return [r[0] for r in rows]


# a withdrawn overdue whose expectation is missed again: the event that met it or left its state is gone
# (erased: `met_by` set null by the delete) or no longer meets it (a later replay), so the line is awaited
# again and keeps the instant it was missed (`missed_at`, migration 0020)
_REOPEN = """
UPDATE perception.surprise s SET state = 'open', withdrawn_at = NULL, met_by = NULL
FROM perception.expectation x
WHERE s.kind = 'overdue' AND s.expectation_id = x.id AND s.state = 'withdrawn'
  AND x.matter_id = %(m)s AND x.state = 'missed'
RETURNING s.id, s.slot
"""


def reopen(conn: psycopg.Connection, matter: UUID) -> list[UUID]:
    """Undo a withdrawal that no longer holds (W8-1: erasing the user's yes, or the capture, that met the
    line; or a replay on which that event no longer meets it): a withdrawn overdue surprise of the matter
    whose expectation is missed again after the rebuild is open again, as it was before that event came,
    with its first detection time. Called by the expectation rebuild (`store.expectation.rebuild`)."""
    rows = conn.execute(_REOPEN, {"m": matter}).fetchall()
    op_id = uuid4()
    for sid, slot in sorted(rows, key=lambda r: str(r[0])):
        _journal(conn, op_id, sid, [KIND, slot, "reopened"])
    return [r[0] for r in rows]


def surprises(conn: psycopg.Connection) -> list[dict[str, Any]]:
    """Every overdue surprise, for readers (the export, the question manager), in a fixed order."""
    keys = (
        "id", "matter", "opened_by", "expectation", "slot", "due_at", "state", "detected_at", "withdrawn_at",
        "met_by", "cleared_at",
    )  # fmt: skip
    rows = conn.execute(
        "SELECT id, matter_id, node_b, expectation_id, slot, due_at, state, detected_at, withdrawn_at, "
        "met_by, cleared_at FROM perception.surprise WHERE kind = 'overdue' ORDER BY detected_at, id"
    ).fetchall()
    return [dict(zip(keys, r, strict=True)) for r in rows]


def next_due(
    conn: psycopg.Connection, types: GraphTypes, zone: str, before: datetime | None = None
) -> datetime | None:
    """The earliest time an open, bounded window's grace runs out, or the hold a question keeps on its alarm
    ends (`fires_at`), before `before` when given: when the next check can find something missed."""
    tz = _zone(zone)
    rows = conn.execute(
        "SELECT x.id, n.type, x.rule_ref, upper(x.time_window), x.matter_id, x.opened_by, x.on_miss, "
        "x.known_at FROM perception.expectation x JOIN perception.node n ON n.id = x.matter_id "
        "WHERE x.state = 'open' AND NOT upper_inf(x.time_window)"
    ).fetchall()
    # a hold only delays: walk the rows by grace end and stop once no later one can come first
    first: datetime | None = None
    for grace, row in sorted(
        ((grace_end(r[3], grace_of(types, r[1], r[2]), tz), r) for r in rows),
        key=lambda x: (x[0], str(x[1][0])),
    ):
        if first is not None and grace >= first:
            break
        at, _ = fires_at(conn, types, tz, row)
        if before is not None and at >= before:
            continue
        first = at if first is None or at < first else first
    return first


__all__ = [
    "DEFAULT_GRACE",
    "KIND",
    "QUESTION_HELD",
    "Checked",
    "check",
    "clear",
    "day_end",
    "fires_at",
    "grace_end",
    "grace_of",
    "guards",
    "hold_until",
    "holding",
    "idem",
    "key_roles",
    "know",
    "met_elsewhere",
    "next_due",
    "surprises",
    "withdraw",
]
