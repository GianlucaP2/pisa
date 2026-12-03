"""Expectations (spec 3.6 and 5.2, T5.3): what a matter awaits next, rebuilt from every replay.

`derive(matter_id, matter, records, kinds, senses)` is pure: from the replay's records of one matter
(`store.replay`) and its playbook's `expect` lines, the expectations each entered state arms. `rebuild(conn,
matter_id, derived)` writes them to `perception.expectation` (migration 0013) inside the caller's
transaction; the replay calls it whenever it writes a matter (`replay.write`). `priming(conn, sense, at)`
and `record_priming(conn, observation_id, sense, at)` are the priming set of an extraction call: recorded,
never shown to a model yet.

**What is expected.** A record **enters** a state `S` at its event's valid time `t0` when it is applied, or
when a rule takes its step and only the link's grade holds it (`hypothesis`, `needs_confirmation`): the step
is believed to have happened, so what follows it is awaited even while the state waits for a firmer link (a
shipment linked by association still arms the wait for the delivery). An entry into the same state arms
anew (a rescheduled appointment), and so does a step reported again (one shipment held twice, a lure's
claim and then the courier's record): the later entry replaces the wait the earlier armed, unless it rests
on outside text from an author who is no anchored party (a lure never replaces a wait). Each `expect` line
whose `in` names `S` arms one expectation, unless the line also named the state the matter came from and
its last expectation was met there (a slot set while ordered is not awaited again once shipped; an entry
that itself met the line, a booking moved again, arms it anew). Its id is fixed by the matter, the line
(`expect.<i>`) and the event that entered `S` (`opened_by`), so a replay of the same inputs writes the same
rows. Its **window** is
the first alternative of the line's `window` code can resolve:

- `P1D/P5D`: from `t0` plus the first duration to `t0` plus the second;
- `stated` (a date in the evidence) and `role.facet/PT3H` (counted from a facet's time) need a date read from
  words or a facet's time, which code does not resolve yet: skipped.

When no alternative resolves, the window starts at `t0` and has no end: the event is awaited with no due
time, and is never missed.

**Grace** (A1's ruling): each line's `grace` (default 1) counts business days in the user's time zone
after the window's end before the expectation may be missed (`overdue.grace_end`): a step a day late raises
no alarm. Saturday and Sunday are no business days; public holidays are not counted (the product holds no
calendar of them). The window is stored as the playbook states it; only the overdue check adds the grace.

**Met, cancelled, open.** An expected **step** (`moves_state`) is met by the first later record of the
matter whose event kind is one the line names, up to the entry that arms the line again (another step in
between does not stop the awaited one from coming: a sale's shipment after its label), except a record held
as `again` (the step already taken, seen again from another source: a booking's calendar row after its mail
announces no move); an expected **check**
(`moves_state = false`: a calendar row, a payout) by the first such record from the entry on, the entering
one included, whose event the line's senses noticed (a booking read from the calendar is its own calendar
row). A record never meets anything when it restates (`restates`: a reminder is no new event), rests on
outside or tainted text alone (`outside_only`: a lure or an injected line never meets), or rests on outside
text alone from an author who is no anchored party (`unanchored`, W7-1: a forged sender stating the real key
never silences an alarm); a record held for its grade, or one no rule names (`context`), still meets: the
event came, whatever it may move.
Otherwise the expectation is **cancelled** when the matter left the state first (`left_by`): a later step
applied, or a held step that ends the wait (`ended`, W7-1); or when its line was armed again first (W8-2:
the later entry's wait replaces it, `left_by` that entry's event, so no wait is left open behind it). A
step held for its grade (`hypothesis`, `needs_confirmation`) or for resting on outside text
(`outside_only`), or applied on outside text from an author who is no anchored party (`unanchored`), is
believed: it arms what follows it, but it keeps the expectations of the state it would leave open until
the user answers its confirm question (an `owner` support on its edge), and a step resting on outside text
ends a wait only when its author is an anchored party (`replay.anchored_outside`: a lure stating the real key
never silences an alarm). The question's expiry unanswered ends nothing (A1's W8-2 ruling (iii): the step
stays "still proposed", and the alarm the question held fires, `store.overdue.hold_until`). Else **open**.

**The user's no** (M6, `Absence`, migration 0018): when the user answers an overdue question saying the
event has not happened, the line is armed again (`_reopened`) with its playbook's `after_no` window, counted
from the no, and its follow-up as `on_miss`; the original expectation stays as it was. The line armed
again is awaited like any other: met by the event that meets the original, cancelled (and its alarm
withdrawn) when the matter leaves the state, and missed only after its line's grace.

**Missed** is set only by the overdue check (`store.overdue.check`), on the store's valid time. A rebuild
keeps a missed row missed while it is still awaited (`open`): when an event meets it, it is met and its
overdue surprise is withdrawn (`overdue.withdraw`: the late arrival); when the matter left the state that
awaited it (`cancelled`: a later step implies the awaited one), its surprise is withdrawn too, met by that
step's event. A row no replay derives any more is deleted and its surprise cleared. A row keeps `missed_at`
once met or cancelled (migration 0020), so when the step that met or cancelled it is gone (erased: the
user's yes undone, W8-1) and the row is awaited again, it is `missed` again at the same instant, and a
surprise that step withdrew is open again (`overdue.reopen`): an undo restores the alarm exactly. An alarm
stands only for a step awaited from the matter's current state.

Nothing here logs; rows hold ids, codes and times only.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal
from uuid import UUID, uuid5

import psycopg
from psycopg.types.json import Jsonb
from psycopg.types.range import Range

from pisa.catalog.graph import NEW, Matter
from pisa.perception.store import overdue

if TYPE_CHECKING:
    from pisa.perception.store.replay import Record

STATES = ("open", "met", "cancelled", "missed")
# the replay outcomes whose event never meets an expectation (see the module docstring)
NOT_MEETING = ("restates", "outside_only")
# the held outcomes of a step a rule takes and only the link's grade holds: the step is believed to have
# happened, so what follows it is awaited
GRADE_HELD = ("hypothesis", "needs_confirmation")
# the replay outcome of a step already taken, seen again: it never meets an expected step
AGAIN = "again"
AWAITED = ("open", "missed")  # the states in which an expectation still waits for its event
_NS = UUID("0b6f5d64-9a3e-4c1f-8e27-5c1d9a7b3e40")
_DURATION = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?$")


@dataclass(frozen=True)
class Expected:
    """One expectation as `derive` makes it."""

    id: UUID
    matter_id: UUID
    rule_ref: str  # expect.<i>
    event_type: str  # the line's event, alternatives kept: "done_for_owner|acknowledged"
    from_role: str  # who owes it (the line's `by`)
    opened_by: UUID  # the event whose step entered the state
    entered: datetime  # its valid time: the window counts from it
    start: datetime
    end: datetime | None  # None: no due time
    senses: tuple[str, ...]
    cues: tuple[str, ...]
    on_miss: Literal["ask", "remind", "ignore"]
    moves_state: bool
    state: Literal["open", "met", "cancelled"]
    met_by: UUID | None = None
    left_by: UUID | None = None  # cancelled: the event of the step that left the state
    grace: int = overdue.DEFAULT_GRACE  # business days after `end` before the expectation may be missed

    @property
    def kinds(self) -> tuple[str, ...]:
        return tuple(self.event_type.split("|"))


def _duration(text: str) -> timedelta | None:
    m = _DURATION.match(text)
    if m is None or text == "P":
        return None
    d, h, mins = (int(x) if x else 0 for x in m.groups())
    return timedelta(days=d, hours=h, minutes=mins)


def window(code: str, entered: datetime) -> tuple[datetime, datetime | None]:
    """The window of an expectation armed at `entered` (see the module docstring)."""
    for alternative in code.split("|"):
        start, _, end = alternative.partition("/")
        a, b = _duration(start), _duration(end)
        if a is not None and b is not None:
            return entered + a, entered + b
    return entered, None


def expectation_id(matter_id: UUID, rule_ref: str, opened_by: UUID) -> UUID:
    return uuid5(_NS, f"{matter_id}/{rule_ref}/{opened_by}")


def entries(records: Sequence["Record"]) -> list[int]:
    """The indices of the records that enter a state for expectations (see the module docstring)."""
    return [i for i, r in enumerate(records) if r.applied or r.reasons[0] in GRADE_HELD]


@dataclass(frozen=True)
class Absence:
    """The user's no to an overdue question (migration 0018): the line `rule_ref` armed by `opened_by` has
    not happened, said at `said_at`."""

    id: UUID
    rule_ref: str
    opened_by: UUID
    said_at: datetime


def reopened_id(absence: UUID) -> UUID:
    return uuid5(_NS, f"absence/{absence}")


def derive(
    matter_id: UUID,
    matter: Matter,
    records: Sequence["Record"],
    kinds: Mapping[UUID, str],
    senses: Mapping[UUID, frozenset[str]] | None = None,
    ended: frozenset[UUID] = frozenset(),
    unanchored: frozenset[UUID] = frozenset(),
    absences: Sequence[Absence] = (),
) -> tuple[Expected, ...]:
    """The expectations of one matter from its replay records, in record order (pure). `kinds` maps each
    record's event to its kind (the node type without `event.`); `senses`, to the senses of the observations
    its `part_of` edge rests on (an expected check is met only through one of its senses); `ended`, the held
    steps that end the wait; `unanchored`, the events resting on outside text alone from an author who is no
    anchored party, which meet nothing; `absences`, the user's confirmed absences, which arm their lines
    again (see the module docstring)."""
    out: list[Expected] = []
    starts = entries(records)
    # the records after which the matter no longer awaits what its state awaited (see the module docstring)
    leaves = [
        i for i, r in enumerate(records)
        if (r.applied and r.event_id not in unanchored)
        or (r.event_id in ended and r.to_state != r.from_state)
    ]  # fmt: skip
    came_from = NEW
    for k, i in enumerate(starts):
        entry = records[i]
        state = entry.to_state
        nxt = next((j for j in leaves if j > i), None)
        for n, line in enumerate(matter.expect):
            states = line.in_.split("|")
            if state not in states:
                continue
            ref = f"expect.{n}"
            last = next((x for x in reversed(out) if x.rule_ref == ref), None)
            if (
                came_from in states
                and last is not None
                and last.state == "met"
                and last.met_by != entry.event_id
            ):
                continue  # met in the state the matter came from, which awaited it too: met once
            names = line.event.split("|")
            # awaited until the line is armed again (by a later entry into one of its states): another step
            # in between does not stop the awaited event from coming; an entry resting on outside text from
            # an author who is no anchored party never replaces a wait (a lure restating a step never ends
            # the wait the real one armed), so the wait goes on past it
            again = next(
                (
                    j
                    for j in starts[k + 1 :]
                    if records[j].to_state in states and records[j].event_id not in unanchored
                ),
                None,
            )
            steps = list(records[i + 1 : None if again is None else again + 1])
            if line.moves_state:  # the step already taken, seen again, is no next step
                scope = [r for r in steps if r.reasons[0] != AGAIN]
            else:  # an expected check: noticed through one of its senses, the entering event's own included
                scope = [
                    r for r in [entry, *steps]
                    if senses is None or senses.get(r.event_id, frozenset()) & set(line.senses)
                ]  # fmt: skip
            met = next(
                (
                    r
                    for r in scope
                    if r.reasons[0] not in NOT_MEETING
                    and r.event_id not in unanchored
                    and kinds.get(r.event_id) in names
                ),
                None,
            )
            # unmet, the wait ends where the matter left the state or the line was armed again, whichever is
            # first (W8-2: a wait armed again is replaced, never left open behind the new one)
            cut = min((j for j in (nxt, again) if j is not None), default=None)
            start, end = window(line.window, entry.t_event)
            out.append(
                Expected(
                    id=expectation_id(matter_id, ref, entry.event_id),
                    matter_id=matter_id,
                    rule_ref=ref,
                    event_type=line.event,
                    from_role=line.by,
                    opened_by=entry.event_id,
                    entered=entry.t_event,
                    start=start,
                    end=end,
                    senses=line.senses,
                    cues=line.cues,
                    on_miss=line.on_miss,
                    moves_state=line.moves_state,
                    state="met" if met is not None else ("open" if cut is None else "cancelled"),
                    met_by=met.event_id if met is not None else None,
                    left_by=records[cut].event_id if met is None and cut is not None else None,
                    grace=line.grace,
                )
            )
        came_from = state
    return tuple(out) + tuple(_reopened(matter, out, records, kinds, absences))


def _reopened(
    matter: Matter,
    derived: Sequence[Expected],
    records: Sequence["Record"],
    kinds: Mapping[UUID, str],
    absences: Sequence[Absence],
) -> list[Expected]:
    """The lines the user's no armed again (M6): for each owner-confirmed absence of an expectation not
    cancelled when the user said it, a new expectation of the same line with the window and the follow-up
    its playbook's `after_no` names, counted from the user's no (its own id: the original stays as the
    overdue check left it, so erasing the no deletes only this row). It is an awaited line like any other
    (W7-1): it shares the original's outcome (met by the same event, which an unanchored author's text never
    is; cancelled, with `left_by`, when the matter left the state later: withdrawal by implication), and the
    overdue check gives it its line's `grace` (`overdue.grace_of` reads it by `rule_ref`)."""
    out = []
    for a in sorted(absences, key=lambda x: (x.said_at, str(x.id))):
        x = next((e for e in derived if e.rule_ref == a.rule_ref and e.opened_by == a.opened_by), None)
        line = (
            matter.expect[int(a.rule_ref.removeprefix("expect."))]
            if a.rule_ref.startswith("expect.")
            else None
        )
        if x is None or line is None or line.after_no is None:
            continue
        if x.state == "cancelled" and _left_before(records, x.left_by, a.said_at):
            continue  # the matter had left the state when the user said no: nothing to await again
        start, end = window(line.after_no.window, a.said_at)
        out.append(
            Expected(
                id=reopened_id(a.id), matter_id=x.matter_id, rule_ref=x.rule_ref, event_type=x.event_type,
                from_role=x.from_role, opened_by=x.opened_by, entered=a.said_at, start=start, end=end,
                senses=x.senses, cues=x.cues, on_miss=line.after_no.on_miss, moves_state=x.moves_state,
                state=x.state, met_by=x.met_by, left_by=x.left_by, grace=line.grace,
            )
        )  # fmt: skip
    return out


def _left_before(records: Sequence["Record"], left_by: UUID | None, at: datetime) -> bool:
    """The step `left_by` (the event that left the state) happened before `at`, in valid time."""
    return left_by is None or any(r.event_id == left_by and r.t_event < at for r in records)


# -- the store ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Rebuilt:
    written: tuple[UUID, ...] = ()  # rows inserted or changed
    deleted: tuple[UUID, ...] = ()  # rows no replay derives any more
    withdrawn: tuple[UUID, ...] = ()  # overdue surprises a late arrival withdrew
    cleared: tuple[UUID, ...] = ()  # overdue surprises whose expectation is gone
    reopened: tuple[UUID, ...] = ()  # overdue surprises open again: the event that withdrew them is gone


_UPSERT = """
INSERT INTO perception.expectation (id, matter_id, rule_ref, event_type, from_role, time_window, senses, cues,
    on_miss, state, met_by, opened_by, moves_state, missed_at)
VALUES (%(id)s, %(matter)s, %(ref)s, %(event)s, %(role)s, %(window)s, %(senses)s, %(cues)s, %(on_miss)s,
    %(state)s, %(met_by)s, %(opened_by)s, %(moves)s, NULL)
ON CONFLICT (id) DO UPDATE SET rule_ref = EXCLUDED.rule_ref, event_type = EXCLUDED.event_type,
    from_role = EXCLUDED.from_role, time_window = EXCLUDED.time_window, senses = EXCLUDED.senses,
    cues = EXCLUDED.cues, on_miss = EXCLUDED.on_miss, moves_state = EXCLUDED.moves_state,
    state = CASE WHEN perception.expectation.missed_at IS NOT NULL AND EXCLUDED.state = 'open' THEN 'missed'
                 ELSE EXCLUDED.state END,
    missed_at = perception.expectation.missed_at,
    met_by = EXCLUDED.met_by
"""


def _range(x: Expected) -> Range[datetime]:
    return Range(x.start, x.end, "[)")


def rebuild(conn: psycopg.Connection, matter_id: UUID, derived: Sequence[Expected]) -> Rebuilt:
    """Write the matter's expectations as derived (see the module docstring); idempotent."""
    stored = {
        r[0]: (r[1], r[2], r[3], r[4], r[5], r[6])
        for r in conn.execute(
            "SELECT id, state, met_by, time_window, event_type, on_miss, missed_at "
            "FROM perception.expectation "
            "WHERE matter_id = %s",
            (matter_id,),
        ).fetchall()
    }
    written: list[UUID] = []
    withdrawn: list[UUID] = []
    for x in derived:
        before = stored.get(x.id)
        missed_at = before[5] if before is not None else None
        keep_missed = missed_at is not None and x.state == "open"
        after = (
            "missed" if keep_missed else x.state,
            x.met_by,
            _range(x),
            x.event_type,
            x.on_miss,
            missed_at,
        )
        if before == after:
            continue
        conn.execute(
            _UPSERT,
            {
                "id": x.id, "matter": matter_id, "ref": x.rule_ref, "event": x.event_type,
                "role": x.from_role, "window": _range(x), "senses": list(x.senses),
                "cues": Jsonb(list(x.cues)), "on_miss": x.on_miss, "state": x.state, "met_by": x.met_by,
                "opened_by": x.opened_by, "moves": x.moves_state,
            },
        )  # fmt: skip
        written.append(x.id)
        if x.state == "met" and x.met_by is not None:
            withdrawn += overdue.withdraw(conn, x.id, x.met_by)
        elif x.state == "cancelled" and x.left_by is not None:
            # the matter left the state by a later step, which implies the awaited one: its alarm is withdrawn
            withdrawn += overdue.withdraw(conn, x.id, x.left_by)
    gone = sorted(set(stored) - {x.id for x in derived}, key=str)
    cleared: list[UUID] = []
    if gone:
        cleared = overdue.clear(conn, gone)
        conn.execute("DELETE FROM perception.expectation WHERE id = ANY(%s)", (gone,))
    reopened = overdue.reopen(conn, matter_id)
    return Rebuilt(tuple(written), tuple(gone), tuple(withdrawn), tuple(cleared), tuple(reopened))


@dataclass(frozen=True)
class Stored:
    """One expectation row as stored."""

    id: UUID
    matter_id: UUID
    rule_ref: str
    event_type: str
    from_role: str | None
    opened_by: UUID
    start: datetime
    end: datetime | None
    senses: tuple[str, ...]
    cues: tuple[str, ...]
    on_miss: str
    moves_state: bool
    state: str
    met_by: UUID | None
    missed_at: datetime | None


def stored(conn: psycopg.Connection, matter_ids: Sequence[UUID] | None = None) -> list[Stored]:
    """The stored expectations (of `matter_ids`, else all), in a fixed order: matter, start, rule, id."""
    rows = conn.execute(
        "SELECT id, matter_id, rule_ref, event_type, from_role, opened_by, lower(time_window), "
        "upper(time_window), senses, cues, on_miss, moves_state, state, met_by, missed_at "
        "FROM perception.expectation WHERE %(all)s OR matter_id = ANY(%(m)s) "
        "ORDER BY matter_id, lower(time_window), rule_ref, id",
        {"all": matter_ids is None, "m": list(matter_ids or ())},
    ).fetchall()
    return [
        Stored(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], tuple(r[8]), tuple(r[9]), r[10], r[11], r[12],
               r[13], r[14])
        for r in rows
    ]  # fmt: skip


# -- the priming set (record-only) ---------------------------------------------------------------------------

# the awaited expectations of a sense whose window holds a time, and the live facets their cues name: a cue
# `role.facet` names the facets `facet` of the entities the matter binds in `role` (a cue `type:code`, such as
# `place:home`, names none)
_PRIMING = """
SELECT x.id, x.matter_id, x.event_type, x.cues,
       ARRAY(SELECT f.id FROM jsonb_array_elements_text(x.cues) c
             JOIN perception.edge r ON r.from_id = x.matter_id AND r.type = 'role' AND r.status = 'live'
                  AND upper_inf(r.sys) AND r.label = split_part(c, '.', 1)
             JOIN perception.facet f ON f.node_id = r.to_id AND upper_inf(f.sys)
                  AND f.name = split_part(c, '.', 2)
             WHERE position('.' IN c) > 0 ORDER BY f.id)
FROM perception.expectation x
WHERE x.state = ANY(%(awaited)s) AND x.time_window @> %(at)s::timestamptz AND %(sense)s = ANY (x.senses)
ORDER BY x.matter_id, x.id
"""


@dataclass(frozen=True)
class Primed:
    expectation_id: UUID
    matter_id: UUID
    event_type: str
    cues: tuple[str, ...]
    facets: tuple[UUID, ...]


def priming(conn: psycopg.Connection, sense: str, at: datetime) -> list[Primed]:
    """The priming set of an item of `sense` captured at `at`: what an extraction call would be told to look
    for (the awaited expectations of the sense whose window holds `at`, with their cues and the facets the
    cues name). Read-only."""
    rows = conn.execute(_PRIMING, {"awaited": list(AWAITED), "at": at, "sense": sense}).fetchall()
    return [Primed(r[0], r[1], r[2], tuple(r[3]), tuple(r[4])) for r in rows]


def record_priming(conn: psycopg.Connection, observation_id: bytes, sense: str, at: datetime) -> list[Primed]:
    """Record the priming set of one observation (record-only: the call is not shown it). Idempotent."""
    primed = priming(conn, sense, at)
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO perception.priming (observation_id, expectation_id, matter_id, event_type, cues, "
            "facets) VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            [(observation_id, p.expectation_id, p.matter_id, p.event_type, list(p.cues), list(p.facets))
             for p in primed],
        )  # fmt: skip
    return primed


__all__ = [
    "AGAIN",
    "AWAITED",
    "GRADE_HELD",
    "NOT_MEETING",
    "STATES",
    "Expected",
    "Primed",
    "Rebuilt",
    "Stored",
    "derive",
    "entries",
    "expectation_id",
    "priming",
    "rebuild",
    "record_priming",
    "stored",
    "window",
]
