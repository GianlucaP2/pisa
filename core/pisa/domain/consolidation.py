"""The nightly consolidation's rules: small model calls over the day's records, every change decided by code,
logged (codes and ids) and undoable. Pure: no I/O.

- **Tastes and exclusions** (`k1_tastes`): the day's candidate claims of a taste (`like`) or an exclusion
  (`dislike`, `constraint`) pisa inferred (`KEPT_FROM`), never sensitive, never one he edited; one call says
  which are lasting. Code makes a lasting one active (`taste_kept`, `exclusion_kept`); a one-off stays a
  candidate (nothing is dropped).
- **Tidy memory** (`k2_tidy`): his active tastes and exclusions; one call names pairs that say the same thing.
  Code retires the weaker of a pair of the same kind (`memory_merged`), never one he said or confirmed.
- **Recipes** (`k3_recipes`): the day's good runs no skill guided become drafts (`recipe_drafted`), at most
  `DRAFTS_A_NIGHT`; each recipe is judged by its six checks (`recipe_kept`, `recipe_removed`).

Each step runs inside the night (its stop, its ledger budget `night`, the hard limits) and within its own
€ cap; a call that would pass it is not made.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal

NIGHT_EUR = Decimal("0.03")  # the consolidation's own share of the night's €0.25
EST_CALL_EUR = Decimal("0.002")  # one call's cost assumed before it runs, until the night's dearest is known
TASTES_MAX = 20  # the claims one call reads
TIDY_MAX = 40
DRAFTS_A_NIGHT = 2
STATEMENT_CHARS = 160  # a claim as the call reads it
WORDS_CHARS = 600  # his request as the draft's call reads it
LABEL_CHARS = 80  # a change's label as he reads it (`label`)
TASTE_KINDS = ("like",)
EXCLUSION_KINDS = ("dislike", "constraint")
LEARNED_FROM = ("inferred", "observed")  # what the tidy may retire: never his own words or his confirmation
# what the tastes step may make active: pisa's hunch, never what learning only observed
KEPT_FROM = "inferred"

ChangeKind = Literal[
    "taste_kept", "exclusion_kept", "memory_merged", "recipe_drafted", "recipe_kept", "recipe_removed"
]
CHANGE_KINDS: tuple[ChangeKind, ...] = (
    "taste_kept",
    "exclusion_kept",
    "memory_merged",
    "recipe_drafted",
    "recipe_kept",
    "recipe_removed",
)
Verdict = Literal["lasting", "once"]


def label(text: str | None) -> str | None:
    """What a change names for him to read: his taste's or exclusion's own words, or a recipe's title, on
    one line and cut to `LABEL_CHARS` (an ellipsis marks the cut); None when there is nothing left to name."""
    words = " ".join((text or "").split())
    if not words:
        return None
    return words if len(words) <= LABEL_CHARS else words[: LABEL_CHARS - 1].rstrip() + "…"


def eligible(claim: Mapping[str, Any]) -> bool:
    """A claim the tastes step may make active: a candidate taste or exclusion pisa inferred (never one it
    only observed: that waits for its evidence), not sensitive, not edited by him."""
    return (
        claim["state"] == "candidate"
        and claim["provenance"] == KEPT_FROM
        and claim["kind"] in (*TASTE_KINDS, *EXCLUSION_KINDS)
        and not claim["sensitive"]
        and not claim["owner_edited"]
    )


def kept_as(claim: Mapping[str, Any], verdict: Verdict) -> ChangeKind | None:
    """What the call's verdict does to an eligible claim: a lasting taste or exclusion is kept (active); a
    one-off changes nothing."""
    if verdict != "lasting" or not eligible(claim):
        return None
    return "taste_kept" if claim["kind"] in TASTE_KINDS else "exclusion_kept"


def tidy(claims: Sequence[Mapping[str, Any]], pairs: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """The merges code makes of the pairs the call named (indexes into `claims`): (kept, retired). Both
    active, of the same kind, not sensitive; the retired one is the weaker (lower confidence, then the
    newer) and was learned, never said or confirmed by him; a claim is retired once."""
    out: list[tuple[int, int]] = []
    gone: set[int] = set()
    for a, b in pairs:
        if a == b or not (0 <= a < len(claims) and 0 <= b < len(claims)) or {a, b} & gone:
            continue
        x, y = claims[a], claims[b]
        if x["kind"] != y["kind"] or x["state"] != "active" or y["state"] != "active":
            continue
        if x["sensitive"] or y["sensitive"]:
            continue
        keep, drop = (
            (a, b) if (x["confidence"], y["created_at"]) >= (y["confidence"], x["created_at"]) else (b, a)
        )
        if claims[drop]["provenance"] not in LEARNED_FROM or claims[drop]["owner_edited"]:
            continue
        out.append((keep, drop))
        gone.add(drop)
    return out
