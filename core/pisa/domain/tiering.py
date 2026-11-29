"""What the tier table reads from one event: the inputs, computed by code from the gate's answer and from
facts about the link, the playbook and the user's sender rules. Pure: no I/O and no clock (tiers are about
certainty only, never about urgency).

An event of an older schema (no confidence, no status) is read as high, asserted and unconditional.
"""

from pisa.catalog import Catalog
from pisa.catalog.tiers import TierInputs
from pisa.domain.gate import Event

# the order a soft signal is named in: the first one the gate raised. `quote_relocated` comes first: its
# evidence is a sentence or chunk the code cut, not the span the model quoted, and a near copy can say the
# opposite ("pay" and "not pay"), so no event acts on it, step or close (E1 RL-1)
FLAG_ORDER = ("quote_relocated", "act_mismatch", "second_reading", "date_unresolved", "author_unknown")

# what the app is told, as codes: why an item waits apart (closed set of contract 2.6)
WHY_FORSE = (
    "medium_confidence",
    "second_reading",
    "unresolved_date",
    "high_stakes",
    "recheck_disagreed",
    "unexpected",
    "no_opener",
)
_WHY_OF_FLAG = {"second_reading": "second_reading", "date_unresolved": "unresolved_date"}


def tier_inputs(
    ev: Event,
    *,
    grade: str,
    stakes: str,
    sender_rule: str,
    closes: bool,
    instruction: bool,
    joins: bool,
    expected: bool = False,
    unexpected: bool = False,
) -> TierInputs:
    """The table's inputs for one event. `grade`: the link to the storyline (hard, structural or soft; hard
    for an event that opens one). `closes`: the rule the event would fire leads into a terminal state.
    `expected`, `unexpected`: what the event does to the storyline at its own place in time (`playbooks.fit`);
    both false for an event that joins none."""
    return TierInputs(
        gate="flagged" if ev.flags else "pass",
        flag=next((f for f in FLAG_ORDER if f in ev.flags), "none"),
        grade=grade,
        confidence=ev.confidence or "high",
        status=ev.status or "done",
        conditional=ev.conditional,
        stakes=stakes,
        sender_rule=sender_rule,
        closes=closes,
        by_owner=ev.actor == "owner" and ev.origin == "new",
        instruction=instruction,
        asserted=ev.asserted,
        origin=ev.origin,
        joins=joins,
        expected=expected and joins,
        unexpected=unexpected and joins,
    )


def why_forse(inputs: TierInputs, flags: tuple[str, ...]) -> tuple[str, ...]:
    """The reasons an item waits apart, as codes (never prose), in the closed order of `WHY_FORSE`."""
    got = {_WHY_OF_FLAG[f] for f in flags if f in _WHY_OF_FLAG}
    if inputs.confidence != "high":
        got.add("medium_confidence")
    if inputs.stakes != "normal":
        got.add("high_stakes")
    if inputs.unexpected:
        got.add("unexpected")
    return tuple(c for c in WHY_FORSE if c in got)


def stakes_of(catalog: Catalog, playbook: str | None, kind: str) -> str:
    """What a mistake on this event would cost: the kind's own stakes where it declares them (a courier's
    status is no money matter in any playbook), else its playbook's."""
    decl = catalog.kinds.get(kind)
    if decl is not None and decl.stakes is not None:
        return decl.stakes
    pb = catalog.playbooks.get(playbook or "")
    return pb.stakes if pb is not None else "normal"
