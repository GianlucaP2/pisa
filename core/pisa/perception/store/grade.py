"""The grade of a graph row: a pure function of its supports (spec 3.5). Nobody states a grade.

`grade(supports, *, corroboration) -> (grade, basis)`. `grade` is `hypothesis`, `corroborated` or
`confirmed`; `basis` is the kinds of the supports that count, in the order `evidence`, `structure`,
`key_match`, `owner` (the tools' `basis` field). `confirmed_by(grade, basis)` names the reason the table's
check ties to `confirmed`.

**What counts** (a support that does not count is history: it is kept and shown by "why?", and grades
nothing):

- `owner`: added by the owner, from an `owner_proven` observation (an answer or a correction), saying yes (or
  with no verdict: an attestation). It counts whatever its state: the owner's statement is an attested fact
  that survives the expiry of the source. The owner's no (`verdict = 'no'`, migration 0018) counts nothing:
  it holds the edge `rejected` (`graph`), and its erasure undoes that.
- `key_match`: added by code, on a span that is not a reading (fidelity `source`, `rendition` or `decoded`,
  and the stored quote is not "as read"). It counts whatever its state: a key match rests on the live key
  facets on both sides, which expiry does not remove (spec 3.4 keeps an edge that has "a key").
- `structure`: added by code, resolved (the same thread, uid or parent).
- `evidence`: resolved, on a segment that may be evidence (not labelled `instruction`, not of origin
  `signature` or `boilerplate`: spec 4.2 V4). An expired support, or one on any other segment, counts nothing.
  A model can never add anything but evidence.

**The grade**

- `confirmed` when an `owner` or a `key_match` support counts (`confirmed_by` is `owner` when the owner's
  word is there, else `key`);
- `corroborated` when a `structure` support counts, or when two counting `evidence` supports are
  independent and the corroboration rule accepts the pair (below);
- `hypothesis` otherwise.

**The corroboration rule** is a required argument, never a default; the caller takes it from the
perception settings:

- `strict`: the pair needs at least one support not added by a model. Evidence added by models alone, from
  any number of calls, is a hypothesis (the D-152 rule: a model is never the source of a grade above it).
- `two_reads`: spec 3.5 read literally. Two independent supports corroborate when they were read in two
  different model calls (different `turn_id`); a model's evidence alone can then reach `corroborated`, and
  never `confirmed`.

In both rules two supports from one model call never corroborate, and `none` taint is never trust.

**Independence** of two evidence supports (spec 3.5), all four at once:

1. their observations differ;
2. their segments' authors differ, or their observations' senses differ;
3. neither segment restates the other: neither is the `quote_of` of the other, and neither is a quoted or
   forwarded copy of the other (one is of origin `quoted` or `forwarded` and their content hashes are equal);
4. they are not two readings of one blob (the parts they point into render the same blob).

Two supports added by one model call (the same `turn_id`, or both with none) are never independent,
whatever they point at. A support with no segment is independent of nothing.

**Trust is not an input.** Whether the observation is outside text, or the gate gave its segment no taint
(`none`), changes nothing here: such a support counts exactly like any other evidence, and only an `owner`
support from an `owner_proven` observation ever stands for the owner.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import combinations
from typing import Literal
from uuid import UUID

Corroboration = Literal["strict", "two_reads"]
CORROBORATIONS: tuple[Corroboration, ...] = ("strict", "two_reads")
Grade = Literal["hypothesis", "corroborated", "confirmed"]
GRADES: tuple[Grade, ...] = ("hypothesis", "corroborated", "confirmed")
KINDS = ("evidence", "structure", "key_match", "owner")
MAKERS = ("model", "code", "owner")
NOT_EVIDENCE_ORIGINS = ("signature", "boilerplate")
RESTATING_ORIGINS = ("quoted", "forwarded")
READING = "reading"


@dataclass(frozen=True)
class SupportFacts:
    """One support with what the grade needs of its segment, part and observation."""

    kind: str  # evidence | structure | key_match | owner
    added_by: str  # model | code | owner
    observation_id: bytes
    sense: str
    trust: str  # the observation's level, computed by the core
    state: str = "resolved"  # resolved | expired | held
    turn_id: UUID | None = None  # the model call (an extraction plan's turn) that added it
    segment_id: bytes | None = None
    author: str | None = None  # the segment's author
    origin: str | None = None
    instruction: bool = False
    outside: bool = True  # carried for the record; never an input of the grade
    quote_of: bytes | None = None
    content_sha: bytes | None = None
    fidelity: str | None = None  # the fidelity of the part the segment lies in
    as_read: bool = False
    blob: bytes | None = None  # the blob the segment's part renders (its own, or the part it derives from)
    verdict: str | None = None  # an owner support's yes or no (None: an attestation, counted as yes)


HELD = "held"  # a code key fact the corroboration pass holds back (A1's collision rule, store/copass.py)


def _counts(s: SupportFacts) -> bool:
    if s.kind == "owner":
        return s.added_by == "owner" and s.trust == "owner_proven" and s.verdict != "no"
    if s.kind == "key_match":  # an expired key match still counts (keys are kept); a held one never does
        return s.added_by == "code" and s.fidelity != READING and not s.as_read and s.state != HELD
    if s.state != "resolved":
        return False
    if s.kind == "structure":
        return s.added_by == "code"
    if s.kind == "evidence":
        return s.segment_id is not None and not s.instruction and s.origin not in NOT_EVIDENCE_ORIGINS
    return False


def _restates(a: SupportFacts, b: SupportFacts) -> bool:
    if a.quote_of is not None and a.quote_of == b.segment_id:
        return True
    if b.quote_of is not None and b.quote_of == a.segment_id:
        return True
    copy = a.origin in RESTATING_ORIGINS or b.origin in RESTATING_ORIGINS
    return copy and a.content_sha is not None and a.content_sha == b.content_sha


def same_model_call(a: SupportFacts, b: SupportFacts) -> bool:
    return a.added_by == "model" and b.added_by == "model" and a.turn_id == b.turn_id


def independent(a: SupportFacts, b: SupportFacts) -> bool:
    """Spec 3.5's independence of two supports (see the module docstring)."""
    if a.segment_id is None or b.segment_id is None or same_model_call(a, b):
        return False
    if a.observation_id == b.observation_id:
        return False
    if a.author == b.author and a.sense == b.sense:
        return False
    if _restates(a, b):
        return False
    return a.blob is None or a.blob != b.blob


def grade(supports: Iterable[SupportFacts], *, corroboration: Corroboration) -> tuple[Grade, tuple[str, ...]]:
    if corroboration not in CORROBORATIONS:
        raise ValueError(f"corroboration_unknown: {corroboration}")
    counted = [s for s in supports if _counts(s)]
    kinds = {s.kind for s in counted}
    basis = tuple(k for k in KINDS if k in kinds)
    if "owner" in kinds or "key_match" in kinds:
        return "confirmed", basis
    if "structure" in kinds:
        return "corroborated", basis
    evidence: Sequence[SupportFacts] = [s for s in counted if s.kind == "evidence"]
    for a, b in combinations(evidence, 2):
        if (corroboration == "two_reads" or a.added_by != "model" or b.added_by != "model") and independent(
            a, b
        ):
            return "corroborated", basis
    return "hypothesis", basis


def confirmed_by(grade_: Grade, basis: Sequence[str]) -> str | None:
    """The edge's `confirmed_by`: `owner` or `key` for a confirmed grade, else None."""
    if grade_ != "confirmed":
        return None
    return "owner" if "owner" in basis else "key"
