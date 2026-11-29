"""A chat turn as the extraction contract sees it (V017-DESIGN 2.12). Pure, no I/O, no word of any language.

There is no extraction call for chat: the conversation model calls `storyline_progress` with the fields of an
event, and this builds the `Extraction` the gate checks, as if a model had read the user's words of this turn
and answered. The turn is one chunk: the user's words, authored by them, new. Everything the gate keeps an
event for is then the same for chat and mail: the quote is inside the chunk, the kind is one the user may
author, only the status its kind's act asserts steps a storyline.
"""

from collections.abc import Iterable
from dataclasses import dataclass

from pisa.domain import gate
from pisa.domain.playbooks import CATALOG

UNDO = "undo"
# The kinds a person's own words may state: the catalog's, whose author is the owner or anyone.
OWNER_KINDS: tuple[str, ...] = tuple(
    sorted(k for k, d in CATALOG.kinds.items() if d.author in ("owner", "any"))
)
NAME_MIN = 4  # the shortest name part that counts as naming someone
CHUNK_ID = (
    "w"  # no mail chunk: the gate points at nothing in the user's words (their quote is checked as said)
)


@dataclass(frozen=True)
class ChatEvent:
    """What the tool's arguments say, as an event's own fields (V017-DESIGN 2.12)."""

    refers_to: str  # a card's ref or an exact key
    kind: str  # one of `OWNER_KINDS`, or `UNDO`
    quote: str  # the user's words of this turn that say it
    status: str
    conditional: bool = False
    when: str = ""


@dataclass(frozen=True)
class Words:
    """The user's words of this turn, as the one chunk the gate reads."""

    text: str
    id: str = CHUNK_ID
    author: str = "owner"
    origin: str = "new"


def extraction(event: ChatEvent, words: Words, *, playbook: str, slot: str, lang: str) -> gate.Extraction:
    """The answer a reading of the turn would have given: the chunk labelled with the act of the kind, and the
    one event. Code fills what the model would not say here: high confidence, no second reading, no keys."""
    act = CATALOG.kinds[event.kind].act if event.kind in CATALOG.kinds else "none"
    return gate.Extraction(
        lang=lang,
        labels=[gate.Label(words.id, act, "new")],
        events=[
            gate.EventOut(
                (words.id,),
                event.quote,
                event.kind,
                playbook,
                event.status,
                event.conditional,
                slot,
                event.when,
                (),
                "high",
                "none",
                "",
            )
        ],
        effects=[],
    )


def tokens(text: str) -> set[str]:
    """The words of a text as folded letters and digits (any other character splits)."""
    return set("".join(c if c.isalnum() else " " for c in gate.fold(text)).split())


def names(words: str, *, keys: Iterable[str], who: Iterable[str]) -> bool:
    """The user's words name a storyline: one of its keys stands in them whole, or a part of the other side's
    stored name (a display name, a brand) is one of their words."""
    if any(gate.appears(key, words) for key in keys):
        return True
    spoken = tokens(words)
    return any(len(part) >= NAME_MIN and part in spoken for name in who for part in tokens(name))
