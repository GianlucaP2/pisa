"""The closed sets the catalog's schemas lean on. They live in code, never in data: a catalog may declare
kinds, lanes and user-action kinds, but not a new act, author, guard or tool effect."""

from typing import Literal

# Layer 1 of the vocabulary: the nine acts a span of text can perform.
Act = Literal[
    "request", "promise", "report_done", "accept", "refuse_or_cancel", "offer", "inform", "question", "none"
]  # fmt: skip
ACTS: tuple[Act, ...] = (
    "request",
    "promise",
    "report_done",
    "accept",
    "refuse_or_cancel",
    "offer",
    "inform",
    "question",
    "none",
)

# The ten labels a chunk may carry: the nine acts, and the text that speaks to a program (never an event).
LABELS: tuple[str, ...] = (*ACTS, "instruction")

# The status an act asserts (None: it asserts nothing and never backs an event).
ACT_STATUS: dict[str, str | None] = {
    "request": "requested",
    "promise": "promised",
    "report_done": "done",
    "accept": "done",
    "refuse_or_cancel": "refused",
    "offer": "tentative",
    "inform": "done",
    "question": "requested",
    "none": None,
}

# A status that asserts an act besides the one `ACT_STATUS` names: a cancellation that happened is "done" by
# the extraction's own words for the statuses ("the text says it happened"), and it is as much a cancellation
# as "refused".
ALSO_ASSERTS: dict[str, frozenset[str]] = {"refuse_or_cancel": frozenset({"done"})}


def asserts(act: str, status: str | None) -> bool:
    """The status is one the act asserts."""
    return status is not None and (status == ACT_STATUS.get(act) or status in ALSO_ASSERTS.get(act, ()))


# What meets an ask (a request event's `fulfilled_by`): the user writes back; does a step the matter already
# expects of them; sends a document; pays. The model says which; a playbook says which of its steps discharge
# an ask met by a step (`discharges`), and only there does the ask become a note on that step.
FULFILMENTS: tuple[str, ...] = ("reply", "step", "document", "payment")

# Only these acts may take a storyline into a terminal state (loader invariant 4).
CLOSING_ACTS: frozenset[str] = frozenset({"report_done", "accept", "refuse_or_cancel"})

# The commitment acts the generic playbook must cover for both authors (loader invariant 6).
COMMITMENT_ACTS: tuple[str, ...] = ("request", "promise", "offer")

# The skill pins: structural conditions computed from turn facts by one function.
PINS: tuple[str, ...] = ("night", "research", "drawing", "drawing-blocks")

# The structural offer conditions a tool may declare with `when`.
TOOL_WHEN: tuple[str, ...] = ("open_storylines",)

# Languages the evaluation holds out: an example in one of them would leak the test set into the prompt.
HELD_OUT_LANGS: tuple[str, ...] = ("de",)
