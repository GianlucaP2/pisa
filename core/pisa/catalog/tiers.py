"""The tier table's evaluator and its fixed rows.

The fixed rows are code, written against lane properties (never lane names), so they hold for any set of
lanes a catalog declares. They apply as a ceiling after the table: when the table's lane breaks one, the
kernel takes the highest-rank lane that satisfies every row that applies. No table can lift them.

Tiers are about certainty only. Nothing about urgency or time is an input.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from pisa.catalog.models import Lane, TierRow, Tiers

MONEY_HEALTH_LEGAL = frozenset({"money", "health", "legal"})


@dataclass(frozen=True)
class TierInputs:
    """All computed by code before the table is read. Every field is about how sure PISA is, or what a
    mistake would cost."""

    gate: str  # pass | flagged
    flag: str  # the first soft signal the gate raised, or none
    grade: str  # hard | structural | soft: the link between the item and the storyline
    confidence: str  # high | medium | low: the model's own word
    status: str  # requested | promised | done | refused | tentative
    conditional: bool
    stakes: str  # normal | money | health | legal: the playbook's
    sender_rule: str  # none | trusted | muted
    closes: bool  # the rule this event would fire leads into a terminal state
    by_owner: bool  # the user, naming the storyline (the user's tap is hard by construction)
    instruction: bool  # a chunk of the item is labelled as an instruction to an assistant
    asserted: bool  # the status is one the kind's act asserts
    origin: str  # new | forwarded
    joins: bool  # a hard or structural link to an open storyline: there is a card to show it on
    # judged at the event's own place in the storyline's time order (never the order things arrived in):
    expected: bool = False  # it moves the storyline from the state it is in: a rule of the playbook fires
    unexpected: bool = False  # it joins, moves nothing, and is not the same step again: nothing waits for it


@dataclass(frozen=True)
class FixedRow:
    id: str
    applies: Callable[[TierInputs], bool]
    allows: Callable[[Lane], bool]  # the property a lane must have
    implied_by: Callable[[TierRow], bool]  # a table row whose own conditions already force `applies`


def _only(values: tuple[object, ...] | None, *allowed: object) -> bool:
    """The row names this input, and only values among `allowed`."""
    return values is not None and set(values) <= set(allowed)


def _not_replaying(lane: Lane) -> bool:
    return not lane.replays


def _not_replaying_nor_on_card(lane: Lane) -> bool:
    return not lane.replays and lane.surface != "storyline"


FIXED_ROWS: tuple[FixedRow, ...] = (
    # F1: closing needs hard evidence or the user, naming it.
    FixedRow(
        "F1",
        lambda i: i.closes and not (i.grade == "hard" or i.by_owner),
        _not_replaying,
        lambda r: (
            _only(r.closes, True)
            and _only(r.by_owner, False)
            and r.grade is not None
            and "hard" not in r.grade
        ),
    ),
    # F2: closing with an instruction in the item is never replayed.
    FixedRow(
        "F2",
        lambda i: i.closes and i.instruction,
        _not_replaying,
        lambda r: _only(r.closes, True) and _only(r.instruction, True),
    ),
    # F3: money, health or the law on a soft link is never shown on a storyline.
    FixedRow(
        "F3",
        lambda i: i.stakes in MONEY_HEALTH_LEGAL and i.grade == "soft",
        _not_replaying_nor_on_card,
        lambda r: r.stakes is not None and set(r.stakes) <= MONEY_HEALTH_LEGAL and _only(r.grade, "soft"),
    ),
    # F4 (nothing extracted acts outward) is not a lane property: the tier executor is given the engine
    # only, never the broker. It has no row here.
    # F5: a status the act does not assert, or forwarded words, never replay.
    FixedRow(
        "F5",
        lambda i: not i.asserted or i.origin == "forwarded",
        _not_replaying,
        lambda r: _only(r.asserted, False) or _only(r.origin, "forwarded"),
    ),
    # F6: with no storyline to show it on, a non-replaying event is shown apart, not on a card.
    FixedRow(
        "F6",
        lambda i: not i.joins,
        lambda lane: lane.replays or lane.surface != "storyline",
        lambda r: _only(r.joins, False),
    ),
)


def matches(row: TierRow, inputs: TierInputs) -> bool:
    return all(getattr(inputs, name) in values for name, values in row.conditions.items())


def clamp(lanes: Mapping[str, Lane], lane: str, inputs: TierInputs) -> tuple[str, tuple[str, ...]]:
    """The lane after the fixed rows, and the ids of the rows that applied and were broken."""
    applying = [f for f in FIXED_ROWS if f.applies(inputs)]
    broken = tuple(f.id for f in applying if not f.allows(lanes[lane]))
    if not broken:
        return lane, ()
    fits = [n for n, ln in lanes.items() if all(f.allows(ln) for f in applying)]
    # The loader refuses a lane file where no lane satisfies the fixed rows, so `fits` is never empty.
    # A ceiling never lifts: the highest lane at or below the table's that fits, else the lowest that does.
    below = [n for n in fits if lanes[n].rank <= lanes[lane].rank]
    if below:
        return max(below, key=lambda n: lanes[n].rank), broken
    return min(fits, key=lambda n: lanes[n].rank), broken


def decide(tiers: Tiers, inputs: TierInputs) -> tuple[str, str, tuple[str, ...]]:
    """The first matching row, then the ceiling: `(lane, reason, fixed rows that bit)`."""
    row = next(r for r in tiers.rows if matches(r, inputs))
    lane, bitten = clamp(tiers.lanes, row.lane, inputs)
    return lane, row.reason if not bitten else f"fixed_{'_'.join(bitten).lower()}", bitten
