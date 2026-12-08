"""The binder (spec 3.5 "the binder's association", T4.3): for a structured record that shares no key, uid or
thread with any matter, a proposal of the open matter it belongs to. Proposals only.

A field map (`tools/fieldmap.py`) asks the binder only when its own search found no matter for the record, so
it would open a new one. The binder looks at the candidates the store's search found by the time-and-party
route (`store/candidates.py`: an open matter of a type whose playbook expects this sense, seen within that
type's window), keeps those whose playbook has a rule for the event the record makes, scores each, and
proposes the best when it passes the bar and leads the next by the margin. The field map then joins the
record's event to that matter instead of opening one: a `part_of` edge made by code on the record's own
evidence, so a **hypothesis** (spec 3.5's "at creation" row). The binder writes nothing above that, and never
opens a second matter when a candidate passes the bar; below it, the field map opens one as before.

**The score** is a sum of per-feature weights, Fellegi-Sunter style: each weight is log2 of how much more
often the feature's level is seen on the true matter than on another candidate, measured on synthetic
lives and stored as catalog data (`catalog/binder.toml`: a train set only, never a held-out one).
The features are structure, time and stored names only (no word list):

- `dt`: how far the record's time is from the candidate's nearest observation: within an hour, a day, three
  days, or only within the route's window;
- `party`: `node` when the matter binds by a role the very entity the record's source names (the carrier a
  courier feed is), `name` when a name facet one of its role entities holds stands whole in a string field the
  field map cites, else `none`;
- `held`: `other` when the matter already holds another record of this source (another subject), or holds
  another entity in a role through which the record identifies its matter (another parcel), else `free`;
- `kind`: `own` when the matter is of the field map's own kind, `other` for another kind whose playbook
  expects this sense (a sale for a courier record).

**Kind alone never decides between two kinds.** When a matter of another type is in sight that could take
the record too (`held:free`), the leader is proposed only if something ties the record to it: it names the
record's party (`party` is `node` or `name`), or it awaits the record's event, at the record's time
(`Found.expected`) or since before it (`Found.late`: a wait for that event whose window ended by the record's
time, still open or missed, so the record is the late step it was awaiting). With neither, the outcome is
`ambiguous`: a sale's parcel is not a purchase's because the map's own kind is `purchase` (long-202: such a
record, before the purchase's wait for its shipment had begun, was bound to it, and the matter then mixed
two). A late shipment is the purchase's that awaited it (robust-heavy-112 and -118: it waited instead, and
the purchase's overdue alarm stood for a step that came).

`decide` is pure. `record_decision` stores what it decided (ids, codes and scores only) in
`perception.binding`, one row per observation (migration 0009). `record_join` stores, in the same table, a
record that a field map joined to a matter through an expectation with no demand on the party (`joins`,
`party = "any"`; outcome `joined`, migration 0017): an association too, which the corroboration pass never
takes for a structure fact by itself (`store.copass`).

**One key of one anchored issuer is one thing** (D17; `same_identity`). A key with no validator is `soft`
and unique nowhere (`tools.run`, V7), so a plan can make a second entity, and open a second matter, for a
key the store already holds from the same party. After a plan's steps, `same_identity` reads what the plan
made, by structure only:

- an **entity** the plan made that holds a `soft` key another live entity of its type holds (`key` or
  `soft`, the same name, issuer and normalized value) is that entity (`key_same_issuer`);
- a **matter** the plan made, one of whose key statements a live matter of its type states too, is that
  matter (`matter_same_identity`). A matter's key statements are the spans its own events cite as their key
  (a support of slot `key` on a span that may be evidence: no reading, no quote, no instruction), by event
  type, and the key facets of the entities its playbook's `required_roles` bind;

each only when **one issuer made both statements**, as the stored matter knows its parties (the stored
entity's matters, for an entity): on each side a statement counts for that matter (`store.party.key_anchored`,
W8-4's principle: the user's own, or a mail of one of its anchored parties, read after `store.party.anchor`
took in the plan's own item), and one of the two is such a party's mail (two statements of the user's alone
name no issuer). The same value from two issuers, from a sender nothing anchors, or from a look-alike is
two things, as before. Several stored holders that qualify: none is chosen (fail closed).
The executor then runs the plan again with each such step answered by the stored node (`graph.join_node`:
`created: false`, the step's evidence and facets added to it), so the item's events join the one matter
and no second one is written. Nothing here writes; the caller's savepoint undoes the anchors read.
"""

import hashlib
import json
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Literal
from uuid import UUID

import psycopg
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from pisa.catalog.graph import GraphTypes
from pisa.catalog.loader import BUILTIN_ROOT
from pisa.perception.store import party
from pisa.perception.store.candidates import Found
from pisa.perception.tools.run import normalize

BINDER_FILE = BUILTIN_ROOT / "binder.toml"
FORMAT = "binder-1"
ROUTE = "time_party"
FEATURES: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "dt": ("le_1h", "le_1d", "le_3d", "le_window"),
        "party": ("node", "name", "none"),
        "held": ("free", "other"),
        "kind": ("own", "other"),
    }
)
OUTCOMES = ("bound", "below_bar", "ambiguous", "no_candidate")
_FREE = "held:free"
Outcome = Literal["bound", "below_bar", "ambiguous", "no_candidate"]
_DT = ((timedelta(hours=1), "le_1h"), (timedelta(days=1), "le_1d"), (timedelta(days=3), "le_3d"))


class BinderFileError(ValueError):
    def __init__(self, problems: Sequence[str]) -> None:
        super().__init__(f"{len(problems)} binder file problem(s)")
        self.problems = tuple(problems)


class _File(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    format: Literal["binder-1"]
    bar: float
    margin: float = Field(ge=0)
    weights: dict[str, dict[str, float]]


@dataclass(frozen=True)
class Weights:
    weights: Mapping[str, Mapping[str, float]]
    bar: float
    margin: float
    digest: str  # sha-256 over the canonical JSON of the file's content: which weights a decision used

    def of(self, name: str, level: str) -> float:
        return self.weights.get(name, {}).get(level, 0.0)


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def weights_from(doc: Mapping[str, object]) -> Weights:
    """Weights from a parsed binder file; `BinderFileError` names every problem (path and code only)."""
    try:
        parsed = _File.model_validate(doc)
    except ValidationError as error:
        raise BinderFileError(
            [".".join(str(x) for x in e["loc"]) + ": " + e["type"] for e in error.errors()]
        ) from None
    problems = []
    for name, levels in parsed.weights.items():
        if name not in FEATURES:
            problems.append(f"weights.{name}: unknown_feature")
            continue
        problems += [f"weights.{name}.{lv}: unknown_level" for lv in levels if lv not in FEATURES[name]]
    if problems:
        raise BinderFileError(problems)
    body = parsed.model_dump(mode="json")
    digest = hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()
    frozen = MappingProxyType({k: MappingProxyType(dict(v)) for k, v in sorted(parsed.weights.items())})
    return Weights(frozen, parsed.bar, parsed.margin, digest)


def load(path: Path = BINDER_FILE) -> Weights:
    try:
        doc = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError:
        raise BinderFileError(["toml_syntax"]) from None
    return weights_from(doc)


@dataclass(frozen=True)
class Record:
    """What the binder needs of the record (the field map fills it, by pointer and code only)."""

    at: datetime
    source: str
    subject: str
    sense: str
    event: str  # the event kind the field map's rule makes
    kind: str  # the field map's own matter kind
    through: Mapping[str, str | None]  # identifying role -> the existing node found for it, None if new
    parties: Mapping[str, str | None]  # other role -> the existing node found for it, None if new
    texts: tuple[str, ...] = ()  # normalized string values of the fields the field map cites


@dataclass(frozen=True)
class Scored:
    node: UUID
    type: str
    features: tuple[str, ...]  # "name:level", in FEATURES order
    score: float


@dataclass(frozen=True)
class Decision:
    outcome: Outcome
    matter: UUID | None = None  # the proposed matter when bound
    kind: str | None = None  # its kind
    score: float | None = None  # the best candidate's
    runner_up: float | None = None  # the next one's
    features: tuple[str, ...] = ()  # the best candidate's
    scored: tuple[Scored, ...] = ()  # every eligible candidate, best first


def _stands_whole(text: str, value: str) -> bool:
    at = text.find(value)
    while value and at >= 0:
        before = text[at - 1] if at > 0 else ""
        end = at + len(value)
        after = text[end] if end < len(text) else ""
        if not (before.isalnum() or after.isalnum()):
            return True
        at = text.find(value, at + 1)
    return False


def eligible(found: Found, record: Record, types: GraphTypes) -> bool:
    """A matter found by the time-and-party route whose playbook has a rule for the record's event."""
    if found.node_class != "matter" or ROUTE not in found.routes or found.status not in (None, "open"):
        return False
    matter = types.matters.get(found.type.removeprefix("matter."))
    return matter is not None and any(r.event == record.event for r in matter.rules)


def features(found: Found, record: Record) -> dict[str, str]:
    """The feature levels of one eligible candidate (see the module docstring)."""
    out: dict[str, str] = {}
    gap = abs(record.at - found.nearest) if found.nearest is not None else None
    out["dt"] = next((level for span, level in _DT if gap is not None and gap <= span), "le_window")
    roles = set(found.roles)
    if any(node is not None and (role, node) in roles for role, node in record.parties.items()):
        out["party"] = "node"
    elif any(
        role in record.parties and _stands_whole(text, name)
        for role, name in found.role_names
        for text in record.texts
    ):
        out["party"] = "name"
    else:
        out["party"] = "none"
    other_subject = any(
        src == record.source and subj != record.subject for src, subj in found.seen | found.chain
    )
    other_entity = any(role in record.through and node != record.through[role] for role, node in found.roles)
    out["held"] = "other" if other_subject or other_entity else "free"
    out["kind"] = "own" if found.type == f"matter.{record.kind}" else "other"
    return out


def decide(record: Record, found: Sequence[Found], types: GraphTypes, weights: Weights) -> Decision:
    """The binder's proposal for one record (pure)."""
    scored = []
    tied: set[UUID] = set()  # the candidates the record names the party of, or that await(ed) its event
    for f in found:
        if not eligible(f, record, types):
            continue
        levels = features(f, record)
        score = round(sum(weights.of(name, level) for name, level in levels.items()), 6)
        scored.append(Scored(f.node, f.type, tuple(f"{n}:{levels[n]}" for n in FEATURES), score))
        if levels["party"] != "none" or record.event in f.expected or record.event in f.late:
            tied.add(f.node)
    # equal scores keep the search's order (`candidates.find`: by content, never by the random node id)
    scored.sort(key=lambda s: -s.score)
    if not scored:
        return Decision("no_candidate")
    best = scored[0]
    second = scored[1].score if len(scored) > 1 else None
    common = {"score": best.score, "runner_up": second, "features": best.features, "scored": tuple(scored)}
    if best.score < weights.bar:
        return Decision("below_bar", **common)
    if second is not None and best.score - second < weights.margin:
        return Decision("ambiguous", **common)
    if best.node not in tied and any(s.type != best.type and _FREE in s.features for s in scored[1:]):
        return Decision("ambiguous", **common)  # kind alone does not decide between two kinds
    return Decision("bound", best.node, best.type.removeprefix("matter."), **common)


def record_decision(
    conn: psycopg.Connection, observation_id: bytes, decision: Decision, weights: Weights
) -> None:
    """Store the decision for one observation (codes and scores only); a repeat delivery keeps the first."""
    conn.execute(
        "INSERT INTO perception.binding (observation_id, matter_id, outcome, score, runner_up, features, "
        "candidates, weights_digest) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
        (
            observation_id,
            decision.matter,
            decision.outcome,
            decision.score,
            decision.runner_up,
            list(decision.features),
            len(decision.scored),
            bytes.fromhex(weights.digest),
        ),
    )


def record_join(conn: psycopg.Connection, observation_id: bytes, matter: UUID, declaration: bytes) -> None:
    """Store a record's join through an expectation (`declaration`: the digest of the join that made it); a
    repeat delivery keeps the first row."""
    conn.execute(
        "INSERT INTO perception.binding (observation_id, matter_id, outcome, candidates, weights_digest) "
        "VALUES (%s, %s, 'joined', 1, %s) ON CONFLICT DO NOTHING",
        (observation_id, matter, declaration),
    )


# -- one key of one anchored issuer (D17) ------------------------------------------------------------------

KEY_SAME_ISSUER = "key_same_issuer"
MATTER_SAME_IDENTITY = "matter_same_identity"

# a matter's key statements: (what states it, the normalized value's source, the observation). First the
# spans its events cite as their key, by event type; then the key facets of the entities it binds by role
_EVENT_KEYS = """
    SELECT e.to_id, n.type, s.quote, s.observation_id FROM perception.edge e
    JOIN perception.node n ON n.id = e.from_id AND n.class = 'event'
    JOIN perception.support s ON (s.target_kind = 'node' AND s.target_id = n.id)
                              OR (s.target_kind = 'edge' AND s.target_id = e.edge_id)
    JOIN perception.segment g ON g.id = s.segment_id
    JOIN perception.part p ON p.observation_id = g.observation_id AND p.part_id = g.part_id
    WHERE e.to_id = ANY(%s) AND e.type = 'part_of' AND e.status = 'live' AND upper_inf(e.sys)
      AND s.kind = 'evidence' AND s.slot = 'key' AND s.state = 'resolved' AND s.quote IS NOT NULL
      AND NOT s.as_read AND p.fidelity IN ('source', 'rendition', 'decoded') AND NOT g.instruction
      AND g.origin NOT IN ('quoted', 'forwarded', 'signature', 'boilerplate')
"""
_ROLE_KEYS = """
    SELECT e.from_id, e.label, f.name, f.issuer, f.value_norm, s.observation_id FROM perception.edge e
    JOIN perception.node b ON b.id = e.to_id
    JOIN perception.node n ON n.canonical_id = b.canonical_id AND n.class = 'entity'
    JOIN perception.facet f ON f.node_id = n.id AND upper_inf(f.sys) AND f.strength IN ('key', 'soft')
    JOIN perception.support s ON s.target_kind = 'facet' AND s.target_id = f.id AND s.state = 'resolved'
    WHERE e.from_id = ANY(%s) AND e.type = 'role' AND e.status = 'live' AND upper_inf(e.sys)
      AND s.kind = 'evidence' AND NOT s.as_read
"""
_SAME_TYPE = """
    SELECT id FROM perception.node WHERE type = %s AND class = 'matter' AND status <> 'retired'
      AND id = canonical_id AND id <> ALL(%s) ORDER BY id
"""
_SOFT = """
    SELECT f.name, f.issuer, f.value_norm, s.observation_id FROM perception.facet f
    JOIN perception.support s ON s.target_kind = 'facet' AND s.target_id = f.id AND s.state = 'resolved'
    WHERE f.node_id = %s AND upper_inf(f.sys) AND f.strength = 'soft' AND s.kind = 'evidence'
      AND NOT s.as_read
"""
_HOLDERS = """
    SELECT n.canonical_id, s.observation_id FROM perception.facet f
    JOIN perception.node n ON n.id = f.node_id AND n.type = %s AND n.status <> 'retired'
    JOIN perception.support s ON s.target_kind = 'facet' AND s.target_id = f.id AND s.state = 'resolved'
    WHERE f.name = %s AND f.issuer = %s AND f.value_norm = %s AND upper_inf(f.sys)
      AND f.strength IN ('key', 'soft') AND s.kind = 'evidence' AND NOT s.as_read
      AND n.canonical_id <> (SELECT canonical_id FROM perception.node WHERE id = %s)
"""
_BINDERS = """
    SELECT DISTINCT e.from_id FROM perception.edge e
    JOIN perception.node b ON b.id = e.to_id
    JOIN perception.node m ON m.id = e.from_id AND m.class = 'matter' AND m.status <> 'retired'
    WHERE e.type = 'role' AND e.status = 'live' AND upper_inf(e.sys)
      AND b.canonical_id = (SELECT canonical_id FROM perception.node WHERE id = %s)
    ORDER BY e.from_id
"""

Statement = tuple[str, str, str, str]  # (what states it, the facet's name, its issuer, the normalized value)


def _statements(
    conn: psycopg.Connection, matters: Sequence[UUID], types: GraphTypes
) -> dict[UUID, dict[Statement, set[bytes]]]:
    """Each matter's key statements, with the observations that state each (the module docstring)."""
    out: dict[UUID, dict[Statement, set[bytes]]] = {m: {} for m in matters}
    if not matters:
        return out
    ids = list(matters)
    for matter, event_type, quote, obs in conn.execute(_EVENT_KEYS, (ids,)).fetchall():
        value = normalize(quote)
        if value:
            out[matter].setdefault(("event", event_type, "", value), set()).add(bytes(obs))
    kinds = dict(conn.execute("SELECT id, type FROM perception.node WHERE id = ANY(%s)", (ids,)).fetchall())
    for matter, role, name, issuer, value, obs in conn.execute(_ROLE_KEYS, (ids,)).fetchall():
        decl = types.matters.get(str(kinds.get(matter, "")).removeprefix("matter."))
        if decl is not None and role in decl.matter.required_roles:
            out[matter].setdefault(("role", name, issuer, value), set()).add(bytes(obs))
    return out


def _one_issuer(
    conn: psycopg.Connection, stored: UUID, old_obs: set[bytes], new_obs: set[bytes], types: GraphTypes
) -> bool:
    """Whether one issuer made a statement on each side, as the matter `stored` knows its parties: each side
    holds a statement that counts for it (`party.key_anchored`: the user's own, or a mail of one of its
    anchored parties, never a look-alike's), and one of the two is such a party's mail (two statements of
    the user's alone name no issuer)."""
    both = old_obs | new_obs
    counted = party.key_anchored(conn, stored, both, types)
    if not (old_obs & counted and new_obs & counted):
        return False
    return bool(party.anchored_observations(conn, stored, both, types))


def same_identity(
    conn: psycopg.Connection, created: Sequence[UUID], types: GraphTypes
) -> dict[UUID, tuple[UUID, str]]:
    """Of the nodes a plan made (`created`), those the store already holds under one key of one anchored
    issuer: the node made -> (the stored node, the code). See the module docstring. It writes the party
    addresses of the matters it compares (`party.anchor`), which its caller undoes: call it in a savepoint."""
    if not created:
        return {}
    rows = conn.execute(
        "SELECT id, type, class FROM perception.node WHERE id = ANY(%s) ORDER BY id", (list(created),)
    ).fetchall()
    made_matters = [r[0] for r in rows if r[2] == "matter"]
    out: dict[UUID, tuple[UUID, str]] = {}
    # entities: a soft key another entity of the type holds, both stated by one issuer
    for node, type_, cls in rows:
        if cls != "entity":
            continue
        mine: dict[tuple[str, str, str], set[bytes]] = {}
        for name, issuer, value, obs in conn.execute(_SOFT, (node,)).fetchall():
            mine.setdefault((name, issuer, value), set()).add(bytes(obs))
        holders: dict[UUID, tuple[set[bytes], set[bytes]]] = {}
        for (name, issuer, value), new_obs in sorted(mine.items()):
            for holder, obs in conn.execute(_HOLDERS, (type_, name, issuer, value, node)).fetchall():
                if holder in created:
                    continue
                theirs = holders.setdefault(holder, (set(), set()))
                theirs[0].add(bytes(obs))
                theirs[1].update(new_obs)
        found = []
        for holder, (old_obs, new_obs) in sorted(holders.items(), key=lambda kv: str(kv[0])):
            olds = [r[0] for r in conn.execute(_BINDERS, (holder,)).fetchall()]
            news = [r[0] for r in conn.execute(_BINDERS, (node,)).fetchall()]
            party.anchor(conn, [*olds, *news], types)
            if any(_one_issuer(conn, m, old_obs, new_obs, types) for m in olds):
                found.append(holder)
        if len(found) == 1:
            out[node] = (found[0], KEY_SAME_ISSUER)
    # matters: a key statement a stored matter of the type makes too, both by one issuer
    for node, type_, cls in rows:
        if cls != "matter":
            continue
        others = [r[0] for r in conn.execute(_SAME_TYPE, (type_, made_matters)).fetchall()]
        if not others:
            continue
        stated = _statements(conn, [node, *others], types)
        mine_m = stated[node]
        found = []
        for other in others:
            both = sorted(set(mine_m) & set(stated[other]))
            if not both:
                continue
            party.anchor(conn, [other, node], types)
            if any(_one_issuer(conn, other, stated[other][k], mine_m[k], types) for k in both):
                found.append(other)
        if len(found) == 1:
            out[node] = (found[0], MATTER_SAME_IDENTITY)
    return out


__all__ = [
    "BINDER_FILE",
    "FEATURES",
    "KEY_SAME_ISSUER",
    "MATTER_SAME_IDENTITY",
    "OUTCOMES",
    "BinderFileError",
    "Decision",
    "Record",
    "Scored",
    "Weights",
    "decide",
    "eligible",
    "features",
    "load",
    "record_decision",
    "record_join",
    "same_identity",
    "weights_from",
]
