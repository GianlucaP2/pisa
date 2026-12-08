"""The matter state replay (spec 3.6): a matter's state is a cache of a pure function of its events.

`replay(matter, events)` is pure: no model, no clock, no store. The same inputs, in any order, give the same
records, byte for byte. `load(conn, matter_id, as_of=None)` reads its inputs from the store's view at system
time `as_of` (the current view when None); `run(conn, matter_ids, types)` replays each matter and writes
`matter_state`, `matter_head` and the `confirm_step` question candidates, inside the caller's transaction.

**The inputs.** The events with a `part_of` edge into the matter live at `as_of`, each with that edge's
grade, the event's kind (`event.<kind>`), its `relation` attribute, its valid time, the earliest capture
that supports it, who wrote its evidence, and the facts of the edge's supports (`grade.SupportFacts`).
Ordered by the event's valid time, then the earliest supporting capture, then by content: the event's
kind, the message key (source, subject, revision) and span (part, selector) of its earliest supporting
capture, and the keys it states (W9, A1's ruling (a): never the event's random id, so the same captures
replay the same records in every store).

**One step per event**, from the state `s` the matter is in (`@new` before the first applied step). The
first condition that holds records the event as held (`applied = false`) with its reason:

1. `restates`: the event's relation is `restates` (a reminder, a forward, a repeat). Recorded, never applied.
2. No rule fires: no rule of the playbook takes this event kind from `s` for this actor whose guard holds.
   - `again`: a rule of this kind leads into `s` (the same step seen again, by another source);
   - `opens`: `s` is `@new` (the event opens the matter, provisional, and moves nothing: an enquiry, the
     user's own report of what the other side must do);
   - `context`: no rule of the playbook names the kind at all (a delivery slot, a note): evidence by its
     nature, never a surprise;
   - `unexpected`: otherwise.
3. `again`: the rule leads into `s` and is not `repeatable`.
4. `outside_only` (A1's M5 rule, ruled `terminal`): the step leads into a terminal state or moves money
   and the edge holds no **clean** support, at any grade; or every support of the edge that counts lies on a
   tainted or instruction segment, whatever the step. **Outside text** is the
   text of an observation whose trust is `outside` or `lookalike`: text anyone could send. A support is
   clean when it counts for the grade (`counts`), lies on no tainted segment (labelled `instruction`, or of
   origin `quoted` or `forwarded`), and is one of: the owner's answer; evidence on a segment that is not
   outside (`segment.outside` false: the user's own new, untainted words); a field map's evidence on a
   record's field (added by code, origin `structured`) from a source that is not outside text (a connected
   calendar or courier feed); code's `key_match` on a span that is not outside text; code's `structure`
   support with at least one end that is not outside text (a reply in a thread the user wrote in, a record
   of a connected source). A key match or a thread tie on outside text alone shows that the text names the
   matter, never that its claim is true (A1's M4 ruling 4: a real key with a false claim). Outside text
   alone may take a non-terminal, non-money step under the grade rules below (a hypothesis still never
   advances past `@new`, and at `@new` a sender in doubt's text, or any step that skips the playbook's
   opening, is only a proposal: 5); it never closes a
   matter or moves money, and a tainted copy moves nothing.
5. `proposal` (A1's ruling 4, narrowed): `s` is `@new`, the step neither closes the matter nor moves money,
   the edge holds no **clean** support (as for `outside_only`), no evidence of the event comes from the
   matter's own party (`EventIn.party`: a sender `store.party.from_party` finds among the party's anchors,
   the catalog's carriers included; a look-alike's is never one), and either (a) its sender is in doubt
   (`EventIn.doubt`, `store.party.Doubt`): (i) a look-alike is in play (a live `lookalike` surprise on the
   matter, or the sender's domain is confusable with a known party domain, among them the recipients of
   the user's own sent mail in the matter), or (ii) the matter already has an anchored party in the store
   and this sender is not it (another organization by the Public Suffix List); or (b) an earlier item of
   the event's thread could not be read (`EventIn.unread_before`: the model's answer was not the plan's
   schema, after its retry): the matter's first word may be in that item, and an event that says it
   restates it (a reminder) would otherwise open the matter here; or (c) the step skips the
   playbook's opening (`skips_opening`: the first rule that takes `@new` is the opening, and this rule is
   another event that also takes the state the opening leads to, as `shipped` follows `ordered`): outside
   text alone never starts a matter in the middle. With neither, a first contact takes the step as before
   (the opening step itself, from anyone). A proposal is recorded and never applied
   until anchored (a second aligned mail, the user's own mail to it, the user's yes) or a clean support
   comes (a record of a source the user connected, the user's own words); it becomes a question candidate
   (`confirm_step`), as `needs_confirmation` does.
6. `needs_confirmation` (V14, the D-152 rule): the rule leads into a terminal state or moves money
   (`money`), and the edge is not `confirmed`. It becomes a question candidate (`confirm_step`). **Unless
   the owner's key-match promotion takes it** (D-175 item 3, `store.policy`: a signed setting, off by
   default): with it on, a terminal step that moves no money, stated by a record of a source the user
   connected and tied to the matter by a second statement of that record's key from an anchored source
   (`promotable`), is applied with no question; its record says so (`by = "key_promotion"`), so the step
   can be shown and undone (the user's no on its edge rejects it, as for any edge), and the edge's grade is
   left as it was. A money step is never promoted. Each such step makes one `applied` card (`_applied`,
   contract 2.10); the user's undo of that card holds the step again, as if the promotion had not applied
   it, and the promotion never holds for that edge again (`undone`).
7. `hypothesis`: the edge is a hypothesis and `s` is not `@new` (a hypothesis may open a provisional matter,
   never advance one).

Steps 6 and 7 and the standing read the edge's grade, except that an edge with no clean support is graded
without code's key matches on outside text (`effective_grade`): a spoofed party stating the real key
confirms nothing (A1's M4 ruling 4).

Otherwise the step is applied: `s` becomes the rule's `to`.

**By your yes** (A1's ruling on outside-only claims): an event code made from the user's yes
(`store.answers`: the user's own event standing for a step only outside text states, or an overdue's yes)
carries the typed attribute `by = "your_yes"`; its record carries it too (`Record.by`, in the record's
JSON and so in the digest only when set), so the timeline shows the step was taken on the user's word. The
outside text's own edge keeps its grade: the yes is never written on it.

**The actor** of an event is `owner` when every evidence support of its edge lies on the user's own words
(a segment authored by the user, of an origin other than `structured`: a record's field is the record's
issuer's statement, as a calendar row is the venue's); `other` otherwise. A rule's `actor` names whose
event it waits for. **Guards:** `owner_report` holds when the user's evidence comes from an `owner_proven`
observation; `when_time_or_key_changed` (a repeated appointment) holds when the event is no opening
statement (its relation is not `opens`: the first word of a source about a booking states its time, it
announces no move) and it states a time other than the matter's, or a key no applied step stated. Times are
compared as the periods code resolved the `when` words to (`perception.when`, V10): two periods differ when
they do not meet (two instants within one clock minute meet). Where neither side resolved, the hashes of
the stored words are compared; where only one did, nothing is known to have moved. The matter's time is the
last applied step's that tracks it; a step held as `again` (the same step from another source) gives the
matter its period when no applied step did.

**The head.** `standing` is `confirmed` once an applied step's edge is confirmed or two applied steps rest on
independent supports (`grade.independent`), else `provisional`; `status` is `closed` in a terminal state,
else `open`; `who_owes` is the role the playbook's `waiting` names for the state. `replay_sha` is the
SHA-256 of the canonical JSON of the records; the head also holds the playbook's digest, so a changed
playbook is seen (`stale`).

**When it runs:** after every extraction plan and field map's plan (the executor, after the regrade), at
night after the corroboration pass, and for every matter whose playbook digest moved (`stale`). A full
replay of a matter is cheap (tens of events), so a late event that sorts earlier, an erasure or a regrade
need no special case. Writing is idempotent: a replay whose records and playbook digest equal the head's
writes nothing. A replay that writes also rebuilds the matter's expectations from its records
(`store.expectation`: what each entered state awaits, met or cancelled by the later records), which may
withdraw an overdue surprise a late arrival met (`store.overdue`). Every replay, written or not, rebuilds the
matter's key claims (`store.keyclaim`, A1's ruling 9): a held step whose edge a key match grades raises a
`key_claim` surprise, never a state change.

Nothing here logs; the records hold ids, codes and times only.
"""

import hashlib
import hmac
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb
from pydantic import SecretStr, ValidationError

from pisa.catalog.graph import NEW, GraphTypes, Matter, MatterRule
from pisa.perception import when as whenmod
from pisa.perception.observation import canonical
from pisa.perception.store import expectation, keyclaim, party, policy, questions
from pisa.perception.store.blobs import derive_subkey
from pisa.perception.store.grade import (
    GRADES,
    NOT_EVIDENCE_ORIGINS,
    RESTATING_ORIGINS,
    Grade,
    SupportFacts,
    grade,
    independent,
)
from pisa.perception.store.grade import (
    HELD as HELD_KEY,
)
from pisa.settings import get_settings

RESTATES = "restates"
APPLIED = "applied"
# the reasons a step is held, in the order the replay tests them
HELD = (
    "restates",
    "again",
    "opens",
    "context",
    "unexpected",
    "outside_only",
    "proposal",
    "needs_confirmation",
    "hypothesis",
)
QUESTIONED = ("proposal", "needs_confirmation")  # the held reasons that become `confirm_step` candidates
QUESTION_KIND = "confirm_step"
OUTSIDE_TRUST = ("outside", "lookalike")  # text anyone could send
BY_YOUR_YES = "your_yes"  # an event's `by` attribute: the user's own event, made by their yes (store.answers)
# a record's `by`: a terminal step applied by the owner's key-match promotion, with no question (store.policy)
BY_KEY_PROMOTION = "key_promotion"


@dataclass(frozen=True)
class EventIn:
    """One event of the matter, with what the replay reads of it and of its `part_of` edge."""

    event_id: UUID
    edge_id: UUID
    kind: str  # the event kind: the node type without `event.`
    t_event: datetime  # lower(node.valid), else the earliest supporting capture
    t_captured: datetime  # the earliest capture that supports the event
    grade: Grade  # the part_of edge's grade
    relation: str | None = None
    supports: tuple[SupportFacts, ...] = ()  # the part_of edge's supports
    partners: tuple[str | None, ...] = ()  # per support: the trust of its other end's observation, or None
    when: bytes | None = None  # the hash of the words the event states its time in
    keys: frozenset[bytes] = frozenset()  # hashes of the keys the event states
    when_at: tuple[datetime, datetime] | None = None  # the period code resolved its `when` to (V10)
    party: bool = False  # an evidence support's observation is from the matter's own (anchored) party
    doubt: bool = False  # an evidence support's sender is in doubt (`store.party.Doubt`)
    # an item of an evidence support's thread, captured earlier, could not be read (`perception.unread`)
    unread_before: bool = False
    by: str | None = None  # `your_yes`: the user's own event, made by their yes (`store.answers`)
    # the message key and span of its earliest supporting capture, as canonical JSON: the order among equal
    # times (with its kind and keys), never the random event id
    span: str = ""
    # a code key fact of the edge (the `soft_key` route's `structure` or `key_match`, or V9's key match) has
    # a statement whose author is not anchored for the matter (`party.key_anchored`: unanchored or look-alike
    # outside text): it never raises the grade (held: `store.copass`, `tools.run.code_supports`) and is a key
    # claim (`store.keyclaim`, A1's W9 ruling (b))
    key_unanchored: bool = False
    # the owner's key-match promotion is on (`store.policy`) and holds for this edge (`promotable`): a
    # terminal step that moves no money applies without the user's yes
    promoted: bool = False

    @property
    def order(self) -> tuple[datetime, datetime, str, str, tuple[bytes, ...]]:
        return (self.t_event, self.t_captured, self.kind, self.span, tuple(sorted(self.keys)))


@dataclass(frozen=True)
class Record:
    seq: int
    event_id: UUID
    edge_id: UUID
    t_event: datetime
    from_state: str
    to_state: str
    applied: bool
    reasons: tuple[str, ...]  # the outcome (`applied` or a held reason), then `rule.<i>` and the grade
    # `your_yes`: the step is the user's own event, made by their yes; `key_promotion`: a terminal step
    # the owner's key-match promotion applied with no question
    by: str | None = None

    def doc(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "seq": self.seq,
            "event": str(self.event_id),
            "edge": str(self.edge_id),
            "t_event": self.t_event.isoformat(),
            "from": self.from_state,
            "to": self.to_state,
            "applied": self.applied,
            "reasons": list(self.reasons),
        }
        if self.by is not None:
            out["by"] = self.by
        return out


@dataclass(frozen=True)
class Replayed:
    records: tuple[Record, ...]
    state: str
    standing: Literal["provisional", "confirmed"]
    status: Literal["open", "closed"]
    who_owes: str | None
    sha: bytes
    standings: tuple[str, ...] = ()  # the standing after each record, in order (not part of the digest)

    def held(self, reason: str) -> list[Record]:
        return [r for r in self.records if not r.applied and r.reasons[0] == reason]


# -- the pure part ---------------------------------------------------------------------------------------


def actor_of(e: EventIn) -> str:
    """`owner` when every evidence support of the edge lies on the user's own words, else `other`."""
    ev = [s for s in e.supports if s.kind == "evidence" and s.segment_id is not None]
    if ev and all(s.author == "owner" and s.origin != "structured" for s in ev):
        return "owner"
    return "other"


def _tainted(s: SupportFacts) -> bool:
    return s.instruction or s.origin in RESTATING_ORIGINS


def counts(s: SupportFacts) -> bool:
    """Whether the support counts for the grade (the same rule as `grade.grade`)."""
    if s.kind == "owner":
        return s.added_by == "owner" and s.trust == "owner_proven" and s.verdict != "no"
    if s.kind == "key_match":
        return s.added_by == "code" and s.fidelity != "reading" and not s.as_read and s.state != "held"
    if s.state != "resolved":
        return False
    if s.kind == "structure":
        return s.added_by == "code"
    if s.kind == "evidence":
        return s.segment_id is not None and not s.instruction and s.origin not in NOT_EVIDENCE_ORIGINS
    return False


def clean(s: SupportFacts, partner: str | None = None) -> bool:
    """A support that may move a state (A1's M5 rule; see the module docstring). `partner` is the trust of
    the observation at the other end of a code structure support, when it has one."""
    if not counts(s) or (s.segment_id is not None and _tainted(s)):
        return False
    if s.kind == "owner":
        return True
    outside = s.trust in OUTSIDE_TRUST
    if s.kind == "key_match":
        return not outside
    if s.kind == "structure":
        return not outside or (partner is not None and partner not in OUTSIDE_TRUST)
    if s.added_by == "code" and s.origin == "structured":
        return not outside  # a field map's reading of a connected source's record
    return not s.outside


def keyed(e: EventIn) -> bool:
    """The edge holds a code key match that counts for its grade (`store.keyclaim`)."""
    return any(s.kind == "key_match" and counts(s) for s in e.supports)


def stated_at(e: EventIn) -> tuple[datetime, datetime] | None:
    """The time an event states: the period code resolved its `when` to, else, for an event a connected
    source's record states (a field map's evidence on a record's field), its valid time (the record's own
    time field); None for anything else (a capture time states nothing)."""
    if e.when_at is not None:
        return e.when_at
    record = any(
        s.kind == "evidence" and s.added_by == "code" and s.origin == "structured" for s in e.supports
    )
    return (e.t_event, e.t_event) if record else None


def collision(matter: Matter, events: Sequence[EventIn]) -> frozenset[UUID]:
    """The edges into the matter a key match may not confirm (A1's collision rule; `store.keyclaim`). Every
    edge, when the matter's members carry conflicting values for one slot: two events of one kind that no
    rule of the playbook repeats, stating times that do not meet (one parcel delivered on two days: two
    matters that share a key). Else the edges whose step the matter's state contradicts (the replay holds
    them `unexpected`). Pure."""
    once = {r.event for r in matter.rules} - {r.event for r in matter.rules if r.repeatable}
    timed = [(e, t) for e in events if e.kind in once and e.relation != RESTATES and (t := stated_at(e))]
    for i, (a, ta) in enumerate(timed):
        for b, tb in timed[i + 1 :]:
            if a.kind == b.kind and a.event_id != b.event_id and not whenmod.meet(ta, tb):
                return frozenset(e.edge_id for e in events)
    return frozenset(r.edge_id for r in replay(matter, events).records if r.reasons[0] == "unexpected")


def blocked(conn: psycopg.Connection, types: GraphTypes, matter_id: UUID) -> frozenset[UUID]:
    """`collision` on the store's current view of one matter (empty for a node that is no known matter)."""
    m = matter_of(conn, types, matter_id)
    return collision(m, load(conn, matter_id, types=types)) if m is not None else frozenset()


def outside_only(e: EventIn) -> bool:
    partners = e.partners or (None,) * len(e.supports)
    return not any(clean(s, p) for s, p in zip(e.supports, partners, strict=True))


@dataclass
class _Track:
    last_when: bytes | None = None
    last_at: tuple[datetime, datetime] | None = None
    keys: set[bytes] = field(default_factory=set)


def time_moved(e: EventIn, track: _Track) -> bool:
    """The event states a time other than the matter's (see the module docstring)."""
    if e.when_at is not None and track.last_at is not None:
        return not whenmod.meet(e.when_at, track.last_at)
    if e.when_at is None and track.last_at is None:
        return e.when is not None and track.last_when is not None and e.when != track.last_when
    return False


def _guard(rule: MatterRule, e: EventIn, track: _Track) -> bool:
    if rule.guard == "owner_report":
        return any(
            s.kind == "evidence" and s.author == "owner" and s.trust == "owner_proven" for s in e.supports
        )
    if rule.guard == "when_time_or_key_changed":
        if e.relation == "opens":
            return False
        return time_moved(e, track) or bool(track.keys and e.keys - track.keys)
    return True


def _tracks(m: Matter, kind: str) -> bool:
    return any(r.event == kind and (r.tracks_when or r.guard == "when_time_or_key_changed") for r in m.rules)


def _rule(m: Matter, e: EventIn, state: str, actor: str, track: _Track) -> tuple[int, MatterRule] | None:
    for i, rule in enumerate(m.rules):
        if rule.event != e.kind or state not in rule.from_:
            continue
        if rule.actor != "any" and rule.actor != actor:
            continue
        if _guard(rule, e, track):
            return i, rule
    return None


def _independent(a: EventIn, b: EventIn) -> bool:
    return any(independent(x, y) for x in a.supports for y in b.supports)


def records_sha(records: Sequence[Record]) -> bytes:
    return hashlib.sha256(canonical([r.doc() for r in records]).encode()).digest()


def effective_grade(e: EventIn) -> Grade:
    """The grade the replay reads: the edge's, except that an edge with no clean support is graded without
    code's key matches on outside text (A1's M4 ruling 4: a real key in a mail anyone could send, even from
    a look-alike of the party, proves the mail names the matter, never its claim). Never above the stored
    grade; the product's rule (`strict`) for the rest."""
    if not outside_only(e) or not any(s.kind == "key_match" for s in e.supports):
        return e.grade
    kept = [s for s in e.supports if not (s.kind == "key_match" and s.trust in OUTSIDE_TRUST)]
    without, _ = grade(kept, corroboration="strict")
    return e.grade if GRADES.index(e.grade) <= GRADES.index(without) else without


def tainted_only(e: EventIn) -> bool:
    """No support that counts lies off a tainted or instruction segment (quoted, forwarded, injected)."""
    return not any(counts(s) and not (s.segment_id is not None and _tainted(s)) for s in e.supports)


def _step(
    matter: Matter, e: EventIn, state: str, track: _Track, outside_rule: str
) -> tuple[str, MatterRule | None, str | None]:
    """What one event does from `state`: (outcome, the rule, its ref). The outcome is `applied` or the held
    reason, tested in the module docstring's order."""
    if e.relation == RESTATES:
        return "restates", None, None
    found = _rule(matter, e, state, actor_of(e), track)
    if found is None:
        if any(r.event == e.kind and r.to == state for r in matter.rules):
            return "again", None, None
        if state == NEW:
            return "opens", None, None
        if not any(r.event == e.kind for r in matter.rules):
            return "context", None, None
        return "unexpected", None, None
    i, rule = found
    ref = f"rule.{i}"
    if rule.to == state and not rule.repeatable:
        return "again", rule, ref
    closing = rule.to in matter.state.terminal or rule.money
    if outside_only(e) and (outside_rule == "all" or closing or tainted_only(e)):
        return "outside_only", rule, ref
    if (
        state == NEW
        and not closing
        and not e.party
        and outside_only(e)
        and (e.doubt or e.unread_before or skips_opening(matter, rule))
    ):
        return "proposal", rule, ref
    grade_ = effective_grade(e)
    if closing and grade_ != "confirmed":
        if promotes(matter, rule, e):
            return APPLIED, rule, ref
        return "needs_confirmation", rule, ref
    if grade_ == "hypothesis" and state != NEW:
        return "hypothesis", rule, ref
    return APPLIED, rule, ref


def skips_opening(matter: Matter, rule: MatterRule) -> bool:
    """Whether a rule taken at `@new` jumps over the playbook's opening: the opening is the first rule (in the
    playbook's order) that takes `@new`, and a rule skips it when it is another event that the playbook says
    follows the opening, that is, it also takes the state the opening leads to (a `shipped` that follows
    `ordered`). Read from the playbook's rules alone: no step is named."""
    opening = next((r for r in matter.rules if NEW in r.from_), None)
    return opening is not None and rule.event != opening.event and opening.to in rule.from_


def promotes(matter: Matter, rule: MatterRule, e: EventIn) -> bool:
    """Whether the owner's key-match promotion takes this unconfirmed step with no question: it holds for
    the edge (`EventIn.promoted`), and the step ends a wait (a terminal state) and moves no money."""
    return e.promoted and rule.to in matter.state.terminal and not rule.money


def replay(
    matter: Matter, events: Iterable[EventIn], *, outside_rule: Literal["terminal", "all"] = "terminal"
) -> Replayed:
    """The matter's records and head from its events (see the module docstring). Pure.

    `outside_rule` is A1's M5 rule: `terminal` (the product's) holds a terminal or money step whose edge
    has no clean support, and any step whose every counting support lies on a tainted or instruction
    segment; `all` (a measured arm only, never set by the product) holds every step with no clean support.
    """
    state = NEW
    track = _Track()
    records: list[Record] = []
    applied: list[EventIn] = []
    standings: list[str] = []
    confirmed = False
    for seq, e in enumerate(sorted(events, key=lambda x: x.order), start=1):
        outcome, rule, ref = _step(matter, e, state, track, outside_rule)
        to = rule.to if rule is not None else state
        detail = (ref, effective_grade(e)) if ref is not None else (effective_grade(e),)
        by = e.by
        if outcome == APPLIED and rule is not None and effective_grade(e) != "confirmed":
            if (rule.to in matter.state.terminal or rule.money) and promotes(matter, rule, e):
                by = BY_KEY_PROMOTION  # V14 would have asked: the record says who took the step
        records.append(
            Record(
                seq, e.event_id, e.edge_id, e.t_event, state, to, outcome == APPLIED, (outcome, *detail), by
            )
        )
        if outcome == APPLIED and rule is not None:
            lifted = effective_grade(e) == "confirmed" or any(_independent(a, e) for a in applied)
            confirmed = confirmed or lifted
            applied.append(e)
            state = rule.to
            if rule.tracks_when or rule.guard == "when_time_or_key_changed":
                track.last_when = e.when if e.when is not None else track.last_when
                track.last_at = e.when_at if e.when_at is not None else track.last_at
            track.keys |= e.keys
        elif (
            outcome == "again" and track.last_at is None and e.when_at is not None and _tracks(matter, e.kind)
        ):
            track.last_at = e.when_at  # the same step from another source: the matter's time, if none yet
        standings.append("confirmed" if confirmed else "provisional")
    terminal = state in matter.state.terminal
    return Replayed(
        tuple(records),
        state,
        "confirmed" if confirmed else "provisional",
        "closed" if terminal else "open",
        None if terminal else matter.state.waiting.get(state),
        records_sha(records),
        tuple(standings),
    )


def playbook_digest(matter: Matter) -> bytes:
    """The digest of one playbook: SHA-256 of the canonical JSON of its parsed declaration."""
    return hashlib.sha256(canonical(matter.model_dump(mode="json", by_alias=True)).encode()).digest()


# -- the store -------------------------------------------------------------------------------------------

# the live part_of edges into the matter at the view's system time, with their event nodes
_EVENTS = """
    SELECT e.edge_id, e.grade, n.id, n.type, n.attrs->>'relation', lower(n.valid), n.attrs->>'by'
    FROM perception.edge e JOIN perception.node n ON n.id = e.from_id
    WHERE e.to_id = %(m)s AND e.type = 'part_of' AND e.status = 'live' AND n.class = 'event'
      AND (CASE WHEN %(at)s::timestamptz IS NULL THEN upper_inf(e.sys) ELSE e.sys @> %(at)s::timestamptz END)
    ORDER BY e.edge_id
"""
_SUPPORTS = """
    SELECT s.target_id, s.kind, s.added_by, s.observation_id, o.sense, o.trust, s.state, s.turn_id,
           s.segment_id, g.author, g.origin, g.instruction, g.outside, g.quote_of, g.content_sha, p.fidelity,
           s.as_read, coalesce(p.blob_digest, d.blob_digest), x.trust, o.actor_ids, o.proof_ref, s.verdict,
           s.route, s.partner_observation
    FROM perception.support s
    JOIN perception.observation o ON o.id = s.observation_id
    LEFT JOIN perception.observation x ON x.id = s.partner_observation
    LEFT JOIN perception.segment g ON g.id = s.segment_id
    LEFT JOIN perception.part p ON p.observation_id = g.observation_id AND p.part_id = g.part_id
    LEFT JOIN perception.part d ON d.observation_id = p.observation_id AND d.part_id = p.derived_from
    WHERE s.target_kind = 'edge' AND s.target_id = ANY(%(e)s)
      AND (%(at)s::timestamptz IS NULL OR s.added_at <= %(at)s::timestamptz)
    ORDER BY s.target_id, s.id
"""
# per event: the earliest supporting capture, the hash of its `when` words, the keys it states, the period
# code resolved its `when` to (the first in the words' hash order, as for the hash), and the message key
# and span of the earliest supporting capture (the order among equal times, `EventIn.span`)
_EVENT_FACTS = """
    SELECT s.target_id, min(o.t_captured),
           (array_agg(s.quote_sha ORDER BY s.quote_sha)
                FILTER (WHERE s.slot = 'when' AND s.quote_sha IS NOT NULL))[1],
           array_remove(array_agg(DISTINCT s.quote_sha) FILTER (WHERE s.slot = 'key'), NULL),
           (array_agg(s.when_valid ORDER BY s.quote_sha, lower(s.when_valid))
                FILTER (WHERE s.slot = 'when' AND s.when_valid IS NOT NULL))[1],
           (array_agg(jsonb_build_array(o.source, o.subject, o.revision, g.part_id, g.selector)
                ORDER BY o.t_captured, o.source, o.subject, o.revision, g.part_id, g.selector::text))[1]
    FROM perception.support s JOIN perception.observation o ON o.id = s.observation_id
    LEFT JOIN perception.segment g ON g.id = s.segment_id
    WHERE s.target_kind IN ('node', 'edge') AND s.target_id = ANY(%(n)s)
      AND (%(at)s::timestamptz IS NULL OR s.added_at <= %(at)s::timestamptz)
    GROUP BY s.target_id
"""
_EVENT_KEYS = """
    SELECT f.node_id, f.name, f.issuer, f.value_norm FROM perception.facet f
    WHERE f.node_id = ANY(%(n)s) AND f.strength IN ('key', 'soft')
      AND (CASE WHEN %(at)s::timestamptz IS NULL THEN upper_inf(f.sys) ELSE f.sys @> %(at)s::timestamptz END)
"""


def _raw(v: Any) -> bytes | None:
    return bytes(v) if v is not None else None


def load(
    conn: psycopg.Connection, matter_id: UUID, as_of: datetime | None = None, types: GraphTypes | None = None
) -> list[EventIn]:
    """The replay's inputs for one matter from the store's view at system time `as_of` (None: current).
    `party` reads the matter's party anchors (`store.party.addresses`, with `types` the catalog's carriers)
    from the current view, whatever `as_of`."""
    rows = conn.execute(_EVENTS, {"m": matter_id, "at": as_of}).fetchall()
    if not rows:
        return []
    edges = [r[0] for r in rows]
    nodes = [r[2] for r in rows]
    supports: dict[UUID, list[SupportFacts]] = {}
    partners: dict[UUID, list[str | None]] = {}
    emails, anchored = party.addresses(conn, matter_id, types)
    carried = party.carriers(conn, matter_id, types)
    doubted = party.doubt(conn, matter_id, types)
    from_party: set[UUID] = set()
    in_doubt: set[UUID] = set()
    key_ends: list[tuple[UUID, bytes, bytes | None]] = []
    held_keys: set[UUID] = set()
    promoted = (
        promotable(conn, matter_id, edges, types) - undone(conn, matter_id)
        if policy.key_promotion(conn)
        else frozenset()
    )
    for r in conn.execute(_SUPPORTS, {"e": edges, "at": as_of}).fetchall():
        partners.setdefault(r[0], []).append(r[18])
        if r[2] == "code" and r[22] == KEY_ROUTE and r[1] in ("structure", "key_match"):
            key_ends.append((r[0], bytes(r[3]), _raw(r[23])))
        elif r[2] == "code" and r[1] == "key_match" and r[22] is None and r[6] == HELD_KEY:
            held_keys.add(r[0])  # V9's key match with a statement no anchored author made (`tools.run`)
        if (
            r[1] == "evidence"
            and (emails or anchored or carried)
            and party.from_party(r[19] or [], r[20], emails, anchored, carried)
        ):
            from_party.add(r[0])
        if r[1] == "evidence" and doubted.of(r[19] or [], r[20]):
            in_doubt.add(r[0])
        supports.setdefault(r[0], []).append(
            SupportFacts(
                kind=r[1], added_by=r[2], observation_id=bytes(r[3]), sense=r[4], trust=r[5], state=r[6],
                turn_id=r[7], segment_id=_raw(r[8]), author=r[9], origin=r[10], instruction=bool(r[11]),
                outside=bool(r[12]) if r[12] is not None else True, quote_of=_raw(r[13]),
                content_sha=_raw(r[14]), fidelity=r[15], as_read=bool(r[16]), blob=_raw(r[17]),
                verdict=r[21],
            )
        )  # fmt: skip
    unread_before = {
        bytes(r[0])
        for r in conn.execute(
            _UNREAD_BEFORE,
            {"o": list({x.observation_id for ss in supports.values() for x in ss if x.kind == "evidence"})},
        ).fetchall()
    }
    unanchored = unanchored_keys(conn, matter_id, key_ends, types) | held_keys
    facts = {r[0]: r[1:] for r in conn.execute(_EVENT_FACTS, {"n": [*nodes, *edges], "at": as_of}).fetchall()}
    keys: dict[UUID, set[bytes]] = {}
    for node, name, issuer, value in conn.execute(_EVENT_KEYS, {"n": nodes, "at": as_of}).fetchall():
        keys.setdefault(node, set()).add(hashlib.sha256(canonical([name, issuer, value]).encode()).digest())
    out = []
    for edge_id, grade_, node, type_, relation, valid, by in rows:
        node_facts, edge_facts = facts.get(node), facts.get(edge_id)
        times = [x[0] for x in (node_facts, edge_facts) if x is not None and x[0] is not None]
        if not times and valid is None:
            continue  # no support visible at `as_of` and no valid time: the edge was not believed then
        captured = min(times) if times else valid
        first = min(
            ((x[0], canonical(x[4])) for x in (node_facts, edge_facts) if x is not None and x[0] is not None),
            default=(None, ""),
        )
        stated = {bytes(k) for x in (node_facts, edge_facts) if x is not None for k in (x[2] or ())}
        when = next(
            (bytes(x[1]) for x in (node_facts, edge_facts) if x is not None and x[1] is not None), None
        )
        period = next((x[3] for x in (node_facts, edge_facts) if x is not None and x[3] is not None), None)
        when_at = (period.lower, period.upper) if period is not None else None
        out.append(
            EventIn(
                event_id=node,
                edge_id=edge_id,
                kind=type_.removeprefix("event."),
                t_event=valid if valid is not None else captured,
                t_captured=captured,
                grade=grade_,
                relation=relation,
                supports=tuple(supports.get(edge_id, ())),
                partners=tuple(partners.get(edge_id, ())),
                when=when,
                keys=frozenset(stated | keys.get(node, set())),
                when_at=when_at,
                party=edge_id in from_party,
                doubt=edge_id in in_doubt,
                unread_before=any(
                    x.kind == "evidence" and x.observation_id in unread_before
                    for x in supports.get(edge_id, ())
                ),
                by=by if by == BY_YOUR_YES else None,
                span=first[1],
                # an anchored key match that counts settles it: a key claim names no edge a key confirmed
                key_unanchored=edge_id in unanchored
                and not any(x.kind == "key_match" and counts(x) for x in supports.get(edge_id, ())),
                promoted=edge_id in promoted,
            )
        )
    return out


KEY_ROUTE = "soft_key"  # the route of code's key facts (`store.copass`)

# The edges a record of a connected source states (code's evidence on a record's field, from an observation
# of trust `known`: the user's own feed), each with the keys of that record: the key and soft facets of an
# entity another observation of the same source and subject supports (the record's earlier revision: one
# parcel), whether a live role of the matter binds that entity, and that other observation.
_RECORD_KEYS = """
    SELECT DISTINCT s.target_id, f.value_norm, o1.id,
           EXISTS (SELECT 1 FROM perception.edge r JOIN perception.node b ON b.id = r.to_id
                   WHERE r.from_id = %(m)s AND r.type = 'role' AND r.status = 'live' AND upper_inf(r.sys)
                     AND b.canonical_id = n.canonical_id)
    FROM perception.support s
    JOIN perception.observation o ON o.id = s.observation_id AND o.trust = 'known'
    JOIN perception.segment g ON g.id = s.segment_id AND g.origin = 'structured'
    JOIN perception.observation o1 ON o1.source = o.source AND o1.subject = o.subject AND o1.id <> o.id
         AND o1.trust = 'known'
    JOIN perception.support ns ON ns.observation_id = o1.id AND ns.target_kind = 'node'
    JOIN perception.node n ON n.id = ns.target_id AND n.class = 'entity'
    JOIN perception.facet f ON f.node_id = n.id AND upper_inf(f.sys) AND f.strength IN ('key', 'soft')
    JOIN perception.support fs ON fs.target_kind = 'facet' AND fs.target_id = f.id
         AND fs.observation_id = o1.id AND fs.kind = 'evidence' AND NOT fs.as_read
    WHERE s.target_kind = 'edge' AND s.target_id = ANY(%(e)s) AND s.kind = 'evidence'
      AND s.added_by = 'code' AND s.state = 'resolved'
"""


def mark_unread(conn: psycopg.Connection, observation_id: bytes, unread: bool) -> None:
    """Record that the model could not give a plan for this observation (or, with `unread` False, that it
    gave one now). Idempotent."""
    if unread:
        conn.execute(
            "INSERT INTO perception.unread (observation_id) VALUES (%s) ON CONFLICT DO NOTHING",
            (observation_id,),
        )
    else:
        conn.execute("DELETE FROM perception.unread WHERE observation_id = %s", (observation_id,))


# The observations (of the ones asked) that have an unread thread-mate captured earlier: the same thread
# reference, one naming the other as its thread (a reply's `thread_ref` is the root mail's `subject`, its
# Message-ID: the root has no thread reference of its own), or the same source and subject (a record's
# revision chain), as the binder's thread route.
_UNREAD_BEFORE = """
    SELECT DISTINCT o.id FROM perception.observation o
    JOIN perception.observation u ON u.id <> o.id AND u.t_captured < o.t_captured
         AND ((u.thread_ref IS NOT NULL AND u.thread_ref = o.thread_ref)
              OR o.thread_ref = u.subject OR u.thread_ref = o.subject
              OR (u.source = o.source AND u.subject = o.subject))
    JOIN perception.unread x ON x.observation_id = u.id
    WHERE o.id = ANY(%(o)s)
"""


def promotable(
    conn: psycopg.Connection, matter_id: UUID, edges: Sequence[UUID], types: GraphTypes | None = None
) -> frozenset[UUID]:
    """The edges the owner's key-match promotion holds for (`store.policy`; D-175 item 3: only anchored
    sources): a record of a source the user connected states the step (the user's own feed counts as
    anchored), and a second statement of that record's own key, from an anchored source, ties it to the
    matter: an earlier record of the same source and subject holds the key on an entity the matter binds by
    a role (the parcel the feed tracks), or the matter's own mail, the user's or an anchored party's, states
    the key whole (`candidates.keys_stated`). A record alone, a key only an unanchored sender states, or a
    record tied to its matter by association only is not promoted: the step is asked about."""
    from pisa.perception.store import candidates  # candidates reads tools.run, which reads this package

    rows = conn.execute(_RECORD_KEYS, {"m": matter_id, "e": list(edges)}).fetchall()
    out = {r[0] for r in rows if r[3]}
    loose = {r[1] for r in rows if not r[3]}
    if loose:
        stated = candidates.keys_stated(conn, [matter_id], sorted(loose), types).get(matter_id, frozenset())
        out |= {r[0] for r in rows if r[1] in stated}
    return frozenset(out)


def unanchored_keys(
    conn: psycopg.Connection,
    matter_id: UUID,
    ends: Sequence[tuple[UUID, bytes, bytes | None]],
    types: GraphTypes | None,
) -> frozenset[UUID]:
    """The edges among (edge, own end, other end) of code key facts with an end whose author is not
    anchored for the matter (`party.key_anchored`; A1's W9 ruling (b))."""
    if not ends:
        return frozenset()
    ok = party.key_anchored(conn, matter_id, {o for _, a, b in ends for o in (a, b) if o is not None}, types)
    return frozenset(e for e, a, b in ends if a not in ok or (b is not None and b not in ok))


def matter_of(conn: psycopg.Connection, types: GraphTypes, matter_id: UUID) -> Matter | None:
    """The playbook of a matter node, or None (not a matter, or a kind the catalog does not hold)."""
    row = conn.execute(
        "SELECT type FROM perception.node WHERE id = %s AND class = 'matter'", (matter_id,)
    ).fetchone()
    return types.matter_of(row[0]) if row is not None else None


def at(
    conn: psycopg.Connection, types: GraphTypes, matter_id: UUID, as_of: datetime | None = None
) -> Replayed | None:
    """The replay of one matter at system time `as_of`, written nowhere (the "as believed on day D" read)."""
    m = matter_of(conn, types, matter_id)
    return replay(m, load(conn, matter_id, as_of, types)) if m is not None else None


@dataclass(frozen=True)
class Written:
    matter_id: UUID
    replayed: Replayed
    changed: bool


def _question(conn: psycopg.Connection, matter_id: UUID, kind: str, held: Sequence[Record]) -> None:
    """The `confirm_step` question candidates of the matter: one per state its held steps lead to, naming
    every held edge of that transition (the question manager, `store.questions`, prices and releases them);
    the stale candidates dropped."""
    groups: dict[str, list[Record]] = {}
    for r in held:
        groups.setdefault(r.to_state, []).append(r)
    want = {
        questions.question_id(QUESTION_KIND, matter_id, to, rs[0].edge_id): rs for to, rs in groups.items()
    }
    conn.execute(
        "DELETE FROM perception.question WHERE kind = %s AND state = 'candidate' AND about @> %s "
        "AND NOT (id = ANY(%s))",
        (QUESTION_KIND, Jsonb([{"kind": "matter", "id": str(matter_id)}]), list(want)),
    )
    for qid, rs in sorted(want.items(), key=lambda x: x[1][0].seq):
        about: list[dict[str, str]] = [{"kind": "matter", "id": str(matter_id)}]
        for r in rs:
            about += [{"kind": "edge", "id": str(r.edge_id)}, {"kind": "node", "id": str(r.event_id)}]
        conn.execute(
            "INSERT INTO perception.question (id, kind, about, options, value, cost) "
            "VALUES (%s, %s, %s, %s, 0, 0) ON CONFLICT (id) DO UPDATE SET about = EXCLUDED.about "
            "WHERE perception.question.state = 'candidate'",
            (
                qid,
                QUESTION_KIND,
                Jsonb(about),
                Jsonb([{"code": "confirm", "to": rs[0].to_state}, {"code": "reject"}]),
            ),
        )


def _applied(conn: psycopg.Connection, matter_id: UUID, records: Sequence[Record]) -> None:
    """The `applied` cards of the matter (contract 2.10): one per step the owner's key promotion applied with
    no question (`by = "key_promotion"`), a candidate the question manager releases at once, outside the
    day's budget (`questions.release`). Its id is fixed by the step, so a replay again never makes a second
    one, and a card once released, decided or expired stays as it is; a candidate whose step is no longer
    promoted is dropped."""
    taken = [r for r in records if r.applied and r.by == BY_KEY_PROMOTION]
    want = {questions.question_id(questions.APPLIED, matter_id, r.edge_id): r for r in taken}
    conn.execute(
        "DELETE FROM perception.question WHERE kind = %s AND state = 'candidate' AND about @> %s "
        "AND NOT (id = ANY(%s))",
        (questions.APPLIED, Jsonb([{"kind": "matter", "id": str(matter_id)}]), list(want)),
    )
    for qid, r in sorted(want.items(), key=lambda x: x[1].seq):
        about = [
            {"kind": "matter", "id": str(matter_id)},
            {"kind": "edge", "id": str(r.edge_id)},
            {"kind": "node", "id": str(r.event_id)},
        ]
        conn.execute(
            "INSERT INTO perception.question (id, kind, about, options, value, cost) "
            "VALUES (%s, %s, %s, %s, 0, 0) ON CONFLICT (id) DO NOTHING",
            (
                qid,
                questions.APPLIED,
                Jsonb(about),
                Jsonb([{"code": questions.APPLIED_REPLY, "to": r.to_state}]),
            ),
        )


def undone(conn: psycopg.Connection, matter_id: UUID) -> frozenset[UUID]:
    """The edges of the matter whose promoted step the user took back (an `applied` card answered `undo`):
    the user's own statement against the promotion, so it never holds for them again (`load`); the step is
    held and asked about as if the promotion had not applied it."""
    return frozenset(
        UUID(r[0])
        for r in conn.execute(
            "SELECT a ->> 'id' FROM perception.question q, jsonb_array_elements(q.about) a "
            "WHERE q.kind = %s AND q.reply = %s AND q.about @> %s AND a ->> 'kind' = 'edge'",
            (questions.APPLIED, questions.APPLIED_REPLY, Jsonb([{"kind": "matter", "id": str(matter_id)}])),
        ).fetchall()
    )


JOURNAL_INFO = b"pisa.perception.journal.replay-sha.v1"


def _secrets_key() -> SecretStr | None:
    """The root secret, or None when there is none or no server settings at all (the simulator, a bare library
    caller: no `PISA_TIMEZONE`), so a replay never fails on reading them: it journals no hash."""
    try:
        return get_settings().secrets_key
    except ValidationError:
        return None


def journal_key(secrets_key: SecretStr | None) -> bytes | None:
    """The key the journal's hashes are made under: an HKDF subkey of the root secret with its own info
    string, never stored. None without a root secret."""
    return derive_subkey(secrets_key, JOURNAL_INFO)


def _journaled(sha: Any) -> bytes | None:
    """What the journal keeps of a replay's state hash: an HMAC of it, so that a guessed fact cannot be
    confirmed from a journal that outlives its erased mail (the plain hash stays in `matter_head`, which goes
    with its matter). Without a root secret, nothing."""
    key = journal_key(_secrets_key())
    return hmac.new(key, bytes(sha), hashlib.sha256).digest() if key is not None else None


def write(
    conn: psycopg.Connection,
    matter_id: UUID,
    matter: Matter,
    kind: str,
    types: GraphTypes | None = None,
    *,
    ask: bool = True,
) -> Written:
    """Replay one matter on the current view and store it, with its expectations (idempotent; see the
    module docstring). `ask=False` (an erase's replay, A1) recomputes state only: it never creates, deletes
    or moves a `confirm_step` question row."""
    events = load(conn, matter_id, types=types)
    done = replay(matter, events)
    digest = playbook_digest(matter)
    head = conn.execute(
        "SELECT replay_sha, playbook_digest FROM perception.matter_head WHERE matter_id = %s FOR UPDATE",
        (matter_id,),
    ).fetchone()
    kinds = {e.event_id: e.kind for e in events}
    # the key claims follow the edges' key matches, which the records need not show (a key match on outside
    # text leaves the grade the replay reads as it was): rebuilt on every replay, written or not
    keys = frozenset(e.edge_id for e in events if keyed(e))
    held_back = collision(matter, events)
    unanchored = frozenset(e.edge_id for e in events if e.key_unanchored)
    keyclaim.rebuild(conn, matter_id, keyclaim.claims(done.records, kinds, keys, held_back, unanchored))
    if head is not None and bytes(head[0]) == done.sha and bytes(head[1]) == digest:
        return Written(matter_id, done, False)
    conn.execute("DELETE FROM perception.matter_state WHERE matter_id = %s", (matter_id,))
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO perception.matter_state (matter_id, seq, event_id, edge_id, t_event, from_state, "
            "to_state, applied, reasons) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [
                (matter_id, r.seq, r.event_id, r.edge_id, r.t_event, r.from_state, r.to_state, r.applied,
                 list(r.reasons))
                for r in done.records
            ],
        )  # fmt: skip
    conn.execute(
        """
        INSERT INTO perception.matter_head (matter_id, playbook, playbook_digest, state, standing, status,
            who_owes, replay_sha, replayed_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, clock_timestamp())
        ON CONFLICT (matter_id) DO UPDATE SET playbook = EXCLUDED.playbook,
            playbook_digest = EXCLUDED.playbook_digest, state = EXCLUDED.state, standing = EXCLUDED.standing,
            status = EXCLUDED.status, who_owes = EXCLUDED.who_owes, replay_sha = EXCLUDED.replay_sha,
            replayed_at = EXCLUDED.replayed_at
        """,
        (matter_id, kind, digest, done.state, done.standing, done.status, done.who_owes, done.sha),
    )
    if ask:
        _question(
            conn, matter_id, kind, sorted((r for h in QUESTIONED for r in done.held(h)), key=lambda r: r.seq)
        )
        _applied(conn, matter_id, done.records)
    senses = {e.event_id: frozenset(s.sense for s in e.supports) for e in events}
    expectation.rebuild(
        conn,
        matter_id,
        expectation.derive(
            matter_id,
            matter,
            done.records,
            kinds,
            senses,
            *waits(conn, matter_id, events, done, types),
            absences(conn, matter_id),
        ),
    )
    conn.execute(
        "INSERT INTO perception.change_log (op_id, actor, agent, op, target_kind, target_id, codes, "
        "before_sha, after_sha) "
        "VALUES (gen_random_uuid(), 'code', 'perception.replay', 'replay', 'node', %s, %s, %s, %s)",
        (matter_id, [], _journaled(head[0]) if head is not None else None, _journaled(done.sha)),
    )
    return Written(matter_id, done, True)


def answered(e: EventIn) -> bool:
    """The user answered the step's confirm question: an `owner` support of theirs holds its edge."""
    return any(s.kind == "owner" and counts(s) for s in e.supports)


def anchored_outside(
    conn: psycopg.Connection, matter_id: UUID, events: Sequence[EventIn], types: GraphTypes | None = None
) -> frozenset[UUID]:
    """The events with a support that counts, off a tainted segment, from an observation whose sender is an
    anchored party of the matter (`store.party.anchored_observations`: the user's own sent mail to the
    address, an anchored facet, with `types` the catalog's carriers; never a look-alike, a display name or a
    model). The one place the expectations read the party anchors (W7-1)."""
    wanted = {
        s.observation_id for e in events for s in e.supports
        if counts(s) and not (s.segment_id is not None and _tainted(s))
    }  # fmt: skip
    from_party = party.anchored_observations(conn, matter_id, wanted, types)
    return frozenset(
        e.event_id for e in events
        if any(bytes(s.observation_id) in from_party for s in e.supports if counts(s) and not _tainted(s))
    )  # fmt: skip


def waits(
    conn: psycopg.Connection,
    matter_id: UUID,
    events: Sequence[EventIn],
    done: "Replayed",
    types: GraphTypes | None = None,
) -> tuple[frozenset[UUID], frozenset[UUID]]:
    """What the expectations read of the matter's events (`store.expectation.derive`): the held steps that end
    the wait of the state they would leave (answered by the user; for a step resting on outside text,
    written by an anchored party too), and the events resting on outside text alone from an author who is no
    anchored party (they meet nothing: a lure stating the real key never silences an alarm). A confirm
    question that expires unanswered ends nothing (A1's W8-2 ruling (iii): the step stays "still proposed",
    and the alarm its question held fires, `store.overdue`)."""
    by_id = {e.event_id: e for e in events}
    held = {r.event_id: r.reasons[0] for r in done.records if not r.applied}
    outside = [e for e in events if outside_only(e)]
    anchored = anchored_outside(conn, matter_id, outside, types) if outside else frozenset()
    ended = frozenset(
        i for i in held
        if i in by_id and answered(by_id[i]) and (not outside_only(by_id[i]) or i in anchored)
    )  # fmt: skip
    return ended, frozenset(e.event_id for e in outside if e.event_id not in anchored)


def absences(conn: psycopg.Connection, matter_id: UUID) -> list[expectation.Absence]:
    """The user's confirmed absences in the matter (migration 0018), for the expectation rebuild."""
    return [
        expectation.Absence(r[0], r[1], r[2], r[3])
        for r in conn.execute(
            "SELECT id, rule_ref, opened_by, said_at FROM perception.absence WHERE matter_id = %s "
            "ORDER BY id",
            (matter_id,),
        ).fetchall()
    ]


def expect_again(conn: psycopg.Connection, matter_id: UUID, types: GraphTypes) -> expectation.Rebuilt | None:
    """Rebuild the matter's expectations from its stored records, when only what they await changed (a user's
    confirmed absence written or erased) and the replay itself has nothing new to write."""
    m = matter_of(conn, types, matter_id)
    if m is None:
        return None
    events = load(conn, matter_id, types=types)
    done = replay(m, events)
    kinds = {e.event_id: e.kind for e in events}
    senses = {e.event_id: frozenset(s.sense for s in e.supports) for e in events}
    derived = expectation.derive(
        matter_id,
        m,
        done.records,
        kinds,
        senses,
        *waits(conn, matter_id, events, done, types),
        absences(conn, matter_id),
    )
    return expectation.rebuild(conn, matter_id, derived)


def run(
    conn: psycopg.Connection, matter_ids: Iterable[UUID], types: GraphTypes, *, ask: bool = True
) -> list[Written]:
    """Replay and store each matter, in id order, inside the caller's transaction (`ask`: see `write`)."""
    out = []
    for matter_id in sorted(set(matter_ids)):
        m = matter_of(conn, types, matter_id)
        if m is not None:
            out.append(write(conn, matter_id, m, m.matter.kind, types, ask=ask))
    return out


def matters_touched(conn: psycopg.Connection, edges: Sequence[UUID], nodes: Sequence[UUID]) -> list[UUID]:
    """The matters these edges point into or out of, and those these event nodes are part of."""
    rows = conn.execute(
        """
        SELECT n.id FROM perception.node n WHERE n.class = 'matter' AND (n.id = ANY(%(n)s) OR n.id IN (
            SELECT e.to_id FROM perception.edge e WHERE e.edge_id = ANY(%(e)s)
            UNION SELECT e.from_id FROM perception.edge e WHERE e.edge_id = ANY(%(e)s)
            UNION SELECT e.to_id FROM perception.edge e WHERE e.from_id = ANY(%(n)s) AND e.type = 'part_of'))
        ORDER BY n.id
        """,
        {"e": list(edges), "n": list(nodes)},
    ).fetchall()
    return [r[0] for r in rows]


def stale(conn: psycopg.Connection, types: GraphTypes) -> list[UUID]:
    """The matters with no head yet, or whose head was replayed under another playbook digest."""
    digests = {f"matter.{k}": playbook_digest(m) for k, m in types.matters.items()}
    rows = conn.execute(
        "SELECT n.id, n.type, h.playbook_digest FROM perception.node n "
        "LEFT JOIN perception.matter_head h ON h.matter_id = n.id WHERE n.class = 'matter' ORDER BY n.id"
    ).fetchall()
    return [r[0] for r in rows if r[1] in digests and (r[2] is None or bytes(r[2]) != digests[r[1]])]


__all__ = [
    "APPLIED",
    "BY_KEY_PROMOTION",
    "BY_YOUR_YES",
    "HELD",
    "KEY_ROUTE",
    "QUESTIONED",
    "QUESTION_KIND",
    "EventIn",
    "Record",
    "Replayed",
    "Written",
    "absences",
    "actor_of",
    "anchored_outside",
    "answered",
    "at",
    "blocked",
    "clean",
    "collision",
    "expect_again",
    "keyed",
    "load",
    "matters_touched",
    "outside_only",
    "playbook_digest",
    "promotable",
    "promotes",
    "records_sha",
    "replay",
    "run",
    "stale",
    "stated_at",
    "unanchored_keys",
    "undone",
    "waits",
    "write",
]
