"""When a tool is offered at all: the structural conditions a tool declares with `when=` in its `@tool(...)`.
Pure rules over the turn's state, never over the user's words.

A condition is a name and its argument, `has_rows:reminders` or `kept:drawing`. It holds when the state says
so; when it does not, the tool is not offered on the turn (it is not even found by the tool search). That
decides whether a tool exists for the turn; whether it is in front of the model (`tier`) or found through
the search is the tool's tier, and the user's words decide neither.

- `has_rows:<kind>`: at least one row of this kind exists (`ROWS`). The service reads which kinds do, once
  per turn (`pisa.services.offers`).
- `kept:<what>`: the turn carries it (`KEPT`): the conversation's last drawing, the last research's findings.

The turn's state is unknown for a listing or an eval (no service): then no condition applies and every
declared tool is listed.
"""

from dataclasses import dataclass

from pisa.domain.tools import TOOLS

# the kinds of row a tool can be conditioned on, and what each one is
ROWS: dict[str, str] = {
    "reminders": "a reminder Pisa set that has not fired or been cancelled",
    "intentions_open": "an intention or a waiting-for that is proposed or open",
    "views": "a view they saved",
    "documents": "a bill, a receipt or a document in the vault: what the accountant's package holds",
    "storylines_open": "a storyline that is open or waiting",
    "autonomy_proposal_pending": "a level Pisa proposed for a kind of action",
    "autonomy_raised": "a kind of action raised above `ask`",
    "courses": "a source of a Pisa Learn course",
    "explore": "a stay or a fix of where they were (the fog of war, the map of the life)",
    "people_zone": "a person with a time zone",
    "aire_asked": "Pisa asked about the AIRE registration and the question is still fresh",
    "perception_on": "they turned the second reading of their mail on (the open list's tool needs it)",
}
KEPT: dict[str, str] = {
    "drawing": "the conversation's last drawing",
    "findings": "the last research's findings",
}


@dataclass(frozen=True)
class OfferState:
    """What is true of the turn that a condition reads."""

    rows: frozenset[str]
    kept: frozenset[str]


def parse(when: str) -> tuple[str, str]:
    """A condition's name and argument; ValueError for one that is not declared."""
    name, _, arg = when.partition(":")
    known = {"has_rows": ROWS, "kept": KEPT}
    if arg not in known.get(name, {}):
        raise ValueError(f"unknown tool offer condition: {when!r}")
    return name, arg


def holds(when: str, state: OfferState) -> bool:
    name, arg = parse(when)
    return arg in (state.rows if name == "has_rows" else state.kept)


def withheld(state: OfferState) -> frozenset[str]:
    """The declared tools whose condition does not hold: not offered this turn."""
    return frozenset(t.name for t in TOOLS if t.when is not None and not holds(t.when, state))


for _tool in TOOLS:  # a condition that is not declared fails at import, in every process
    if _tool.when is not None:
        parse(_tool.when)
