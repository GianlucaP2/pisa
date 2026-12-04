"""Contradiction across senses: where the store's own rows disagree on a single-valued slot (spec 4.3, ideal
A9; spec 7's M5 row, T5.5).

`detect(conn, seeds, types=...)` runs after a plan (`tools.executor`, after the regrade) for the scopes the
plan's nodes and edges reach; `nightly(conn, types=...)` runs it over every scope of the store. Both run
inside the caller's transaction, read the store and write `perception.surprise` rows (migration 0012) and
their journal rows, and nothing else.

**A contradiction** is two live facets with the same name and issuer and different normalized values
(`facet.value_norm`, as `tools.run.normalize` stored them; never a word, never a list of words), whose
valid times overlap, in one **scope**, where the catalog says the slot holds one value (`single` in
`types/nodes.toml`, `GraphTypes.single_of`: a key that names a thing, an attribute that describes it):

- `entity`: the nodes of one entity cluster (one canonical id); the slot is single for the node's type;
- `role`: the entities one matter binds in one role (live `role` edges with one label), taken cluster by
  cluster, **attributes only**, and only between two different clusters (a pair inside one cluster is the
  `entity` scope's): the matter's item is one thing to the matter, so a brass lamp in the shop's mail and a
  black one in the user's photo, both bound as the purchase's item, disagree. A second *key* in a role is a
  second thing (a second parcel), which is identity's business, never a contradiction;
- `event`: one event node, or the events of one matter that code holds to be one event: a `same_event`
  structure support (`store.copass`), or the replay's records (`matter_state`): an event held as `again`
  (the same step seen again, from another source) is one with the latest event of its kind before it that
  states the step (applied or held, never a restatement): the matter's last word on that step, a move the
  replay held included; and an event held as a `proposal` (an unanchored sender's word at `@new`) is one with
  the next event of its kind, which took the step it proposed.
  The slot is single for the event's type, and an event's time (the `when` facet, `perception.when`) is
  single for any event: one step happens, or is booked, at one time.

**Values.** Stored values are compared as stored (`facet.value_norm`), except a time: two `when` values
disagree only when the periods code resolved them to do not meet (`perception.when.disjoint`: "yesterday"
and an instant inside it agree); a `when` kept as words is compared as words.

**Who must say it.** Each side needs a support that *states* its value: a resolved `evidence` support on a
segment that is not labelled `instruction` (the gate's `injected` taint: text addressed to a program states
nothing), or an `owner` support. The two supports must be **independent** (`grade.independent`, spec 3.5:
two observations, another author or another sense, neither a quote or forward of the other, not two
readings of one blob), so one item, one call or one author's copy never contradicts itself. Two revisions
of one record (one observation `supersedes` the other) are a change, not a contradiction. Readings may
contradict: the row is then marked `as_read`.

**One row per disagreement.** `surprise.idem` is a digest of the scope, the slot, the issuer and the two
values, so "brass against black" is one row however many supports state either colour (the sides cited are
the first independent pair, in a fixed order of observation, segment and support). A row whose
disagreement no longer holds in a scope a run looks at (a facet gone, a support expired, a split) is
`cleared`, and opens again if the disagreement comes back. A row goes with either support, observation or
node (erasure by provenance).

**What a surprise does.** Nothing to the graph: no grade, no state, no candidate route and no binder reads
`surprise`, and this module writes no node, facet, edge or support. It is the input of the question
manager (M6: a question for the user) and of pred-1.1's `surprises`.

Each new, reopened or cleared row writes one `change_log` row (op `surprise`, the row's random id, the codes
`contradiction`, the scope, the slot and `as_read` or `cleared`). Nothing here logs.
"""

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import combinations
from typing import Any
from uuid import UUID, uuid4

import psycopg
from psycopg.types.range import Range

from pisa.catalog.graph import GraphTypes
from pisa.perception import when as whenmod
from pisa.perception.observation import canonical
from pisa.perception.store.grade import READING, SupportFacts, independent
from pisa.perception.store.graph import Op

KIND = "contradiction"
SCOPES = ("entity", "role", "event")
AGENT = "contradiction.detect"
AGENT_NIGHTLY = "contradiction.nightly"
OP = "surprise"
ROLE_STRENGTHS = ("attribute",)  # the facets a role scope compares
STATING = ("evidence", "owner")  # the support kinds that state a value


@dataclass(frozen=True)
class Side:
    """One live facet of a pair, with the support that states it."""

    node: UUID
    facet: UUID
    cluster: UUID
    value: str
    support: UUID
    observation: bytes
    as_read: bool


@dataclass(frozen=True)
class Contradiction:
    scope: str  # entity | role | event
    scope_key: bytes
    matter: UUID | None
    slot: str  # the facet's name
    a: Side
    b: Side
    idem: bytes

    @property
    def as_read(self) -> bool:
        return self.a.as_read or self.b.as_read


@dataclass(frozen=True)
class Detected:
    found: tuple[Contradiction, ...] = ()
    opened: tuple[UUID, ...] = ()  # new or reopened rows
    cleared: tuple[UUID, ...] = ()


@dataclass
class _Scope:
    kind: str
    key: bytes
    matter: UUID | None
    nodes: list[UUID] = field(default_factory=list)


@dataclass(frozen=True)
class _Facet:
    id: UUID
    node: UUID
    cluster: UUID
    type: str
    strength: str
    name: str
    issuer: str
    value: str
    valid: Any


@dataclass(frozen=True)
class _Stated:
    id: UUID
    facts: SupportFacts
    supersedes: bytes | None
    order: tuple[bytes, bytes, str]


def _digest(*parts: Any) -> bytes:
    return hashlib.sha256(canonical([str(p) if isinstance(p, UUID) else p for p in parts]).encode()).digest()


# -- the scopes --------------------------------------------------------------------------------------------


def _ids(rows: Iterable[Sequence[Any]]) -> list[UUID]:
    return sorted({r[0] for r in rows}, key=str)


def _entity_scopes(conn: psycopg.Connection, clusters: Iterable[UUID]) -> list[_Scope]:
    out = []
    for c in sorted(set(clusters), key=str):
        nodes = _ids(
            conn.execute(
                "SELECT id FROM perception.node WHERE canonical_id = %s AND class = 'entity'", (c,)
            ).fetchall()
        )
        if nodes:
            row = conn.execute(
                "SELECT e.from_id FROM perception.edge e JOIN perception.node n ON n.id = e.to_id "
                "WHERE e.type = 'role' AND e.status = 'live' AND upper_inf(e.sys) AND n.canonical_id = %s "
                "ORDER BY e.from_id LIMIT 1",
                (c,),
            ).fetchone()
            out.append(_Scope("entity", _digest("entity", c), row[0] if row else None, nodes))
    return out


def _role_scopes(conn: psycopg.Connection, matter: UUID) -> list[_Scope]:
    by_label: dict[str, set[UUID]] = {}
    for label, node in conn.execute(
        "SELECT coalesce(e.label, ''), n.id FROM perception.edge e JOIN perception.node t ON t.id = e.to_id "
        "JOIN perception.node n ON n.canonical_id = t.canonical_id AND n.class = 'entity' "
        "WHERE e.from_id = %s AND e.type = 'role' AND e.status = 'live' AND upper_inf(e.sys)",
        (matter,),
    ).fetchall():
        by_label.setdefault(label, set()).add(node)
    return [
        _Scope("role", _digest("role", matter, label), matter, sorted(nodes, key=str))
        for label, nodes in sorted(by_label.items())
    ]


def _same_steps(conn: psycopg.Connection, matter: UUID) -> list[tuple[UUID, UUID]]:
    """The replay's pairs (the latest event of a kind that states the step, an event of that kind held as
    `again` after it; a `proposal`, and the next event of its kind), from the matter's stored records."""
    last: dict[str, tuple[UUID, str]] = {}
    out = []
    for event, type_, outcome in conn.execute(
        "SELECT r.event_id, n.type, r.reasons[1] FROM perception.matter_state r "
        "JOIN perception.node n ON n.id = r.event_id WHERE r.matter_id = %s ORDER BY r.seq",
        (matter,),
    ).fetchall():
        before = last.get(type_)
        if before is not None and before[0] != event and (outcome == "again" or before[1] == "proposal"):
            out.append((before[0], event))
        if outcome != "restates":
            last[type_] = (event, outcome)
    return out


def _event_scopes(conn: psycopg.Connection, matter: UUID) -> list[_Scope]:
    """The matter's events, grouped by the `same_event` ties code gave their `part_of` edges."""
    edges = {
        e: n
        for e, n in conn.execute(
            "SELECT e.edge_id, e.from_id FROM perception.edge e JOIN perception.node n ON n.id = e.from_id "
            "WHERE e.to_id = %s AND e.type = 'part_of' AND e.status = 'live' AND upper_inf(e.sys) "
            "AND n.class = 'event'",
            (matter,),
        ).fetchall()
    }
    parent = {n: n for n in edges.values()}

    def root(n: UUID) -> UUID:
        while parent[n] != n:
            n = parent[n]
        return n

    for a, b in conn.execute(
        "SELECT s.target_id, o.target_id FROM perception.support s JOIN perception.support o "
        "ON o.target_kind = 'edge' AND o.segment_id = s.partner_segment AND o.target_id <> s.target_id "
        "WHERE s.target_kind = 'edge' AND s.route = 'same_event' AND s.state = 'resolved' "
        "AND s.target_id = ANY(%s) AND o.target_id = ANY(%s)",
        (list(edges), list(edges)),
    ).fetchall():
        ra, rb = root(edges[a]), root(edges[b])
        if ra != rb:
            lo, hi = sorted((ra, rb), key=str)
            parent[hi] = lo
    for a, b in _same_steps(conn, matter):
        if a in parent and b in parent and (ra := root(a)) != (rb := root(b)):
            lo, hi = sorted((ra, rb), key=str)
            parent[hi] = lo
    groups: dict[UUID, list[UUID]] = {}
    for n in parent:
        groups.setdefault(root(n), []).append(n)
    out = []
    for nodes in groups.values():
        ordered = sorted(nodes, key=str)
        out.append(_Scope("event", _digest("event", matter, *ordered), matter, ordered))
    return sorted(out, key=lambda s: s.key)


def _matters_of(conn: psycopg.Connection, seeds: Sequence[UUID]) -> tuple[set[UUID], set[UUID]]:
    """The matters and entity clusters the seed nodes reach: a matter itself; a matter binding an entity's
    cluster in a role, and the cluster; a matter an event is part of."""
    rows = conn.execute(
        "SELECT id, class, canonical_id FROM perception.node WHERE id = ANY(%s)", (list(seeds),)
    ).fetchall()
    matters = {r[0] for r in rows if r[1] == "matter"}
    clusters = {r[2] for r in rows if r[1] == "entity"}
    events = [r[0] for r in rows if r[1] == "event"]
    if clusters:
        matters |= {
            r[0]
            for r in conn.execute(
                "SELECT e.from_id FROM perception.edge e JOIN perception.node n ON n.id = e.to_id "
                "WHERE e.type = 'role' AND e.status = 'live' AND upper_inf(e.sys) "
                "AND n.canonical_id = ANY(%s)",
                (list(clusters),),
            ).fetchall()
        }
    if events:
        matters |= {
            r[0]
            for r in conn.execute(
                "SELECT to_id FROM perception.edge WHERE type = 'part_of' AND status = 'live' "
                "AND upper_inf(sys) AND from_id = ANY(%s)",
                (events,),
            ).fetchall()
        }
    if matters:
        clusters |= {
            r[0]
            for r in conn.execute(
                "SELECT n.canonical_id FROM perception.edge e JOIN perception.node n ON n.id = e.to_id "
                "WHERE e.type = 'role' AND e.status = 'live' AND upper_inf(e.sys) AND e.from_id = ANY(%s)",
                (list(matters),),
            ).fetchall()
        }
    return matters, clusters


@dataclass(frozen=True)
class Reach:
    """The scopes one run looks at, and the matters whose every role and event scope it looks at."""

    scopes: tuple[_Scope, ...] = ()
    matters: frozenset[UUID] = frozenset()


def scopes_of(conn: psycopg.Connection, seeds: Iterable[UUID]) -> Reach:
    """The scopes the seed nodes reach (see `_matters_of`)."""
    seeds = list(dict.fromkeys(seeds))
    if not seeds:
        return Reach()
    matters, clusters = _matters_of(conn, seeds)
    out = _entity_scopes(conn, clusters)
    for m in sorted(matters, key=str):
        out += _role_scopes(conn, m) + _event_scopes(conn, m)
    return Reach(tuple(out), frozenset(matters))


def all_scopes(conn: psycopg.Connection) -> list[_Scope]:
    clusters = _ids(
        conn.execute(
            "SELECT DISTINCT n.canonical_id FROM perception.node n "
            "JOIN perception.facet f ON f.node_id = n.id "
            "WHERE n.class = 'entity' AND upper_inf(f.sys)"
        ).fetchall()
    )
    matters = _ids(conn.execute("SELECT id FROM perception.node WHERE class = 'matter'").fetchall())
    out = _entity_scopes(conn, clusters)
    for m in matters:
        out += _role_scopes(conn, m) + _event_scopes(conn, m)
    return out


# -- the facets and who states them ------------------------------------------------------------------------


def _facets(conn: psycopg.Connection, nodes: Sequence[UUID]) -> list[_Facet]:
    rows = conn.execute(
        "SELECT f.id, f.node_id, n.canonical_id, n.type, f.strength, f.name, f.issuer, f.value_norm, f.valid "
        "FROM perception.facet f JOIN perception.node n ON n.id = f.node_id "
        "WHERE f.node_id = ANY(%s) AND upper_inf(f.sys) "
        "ORDER BY f.name, f.issuer, f.value_norm, lower(f.sys), f.id",
        (list(nodes),),
    ).fetchall()
    return [_Facet(*r) for r in rows]


def _stated(conn: psycopg.Connection, facet: UUID) -> list[_Stated]:
    """The supports of the facet that state its value, in a fixed order."""
    rows = conn.execute(
        """
        SELECT s.id, s.kind, s.added_by, s.observation_id, o.sense, o.trust, s.state, s.turn_id, s.segment_id,
               g.author, g.origin, g.instruction, g.outside, g.quote_of, g.content_sha, p.fidelity, s.as_read,
               coalesce(p.blob_digest, d.blob_digest), o.supersedes, s.verdict
        FROM perception.support s
        JOIN perception.observation o ON o.id = s.observation_id
        LEFT JOIN perception.segment g ON g.id = s.segment_id
        LEFT JOIN perception.part p ON p.observation_id = g.observation_id AND p.part_id = g.part_id
        LEFT JOIN perception.part d ON d.observation_id = p.observation_id AND d.part_id = p.derived_from
        WHERE s.target_kind = 'facet' AND s.target_id = %s AND s.kind = ANY(%s)
        """,
        (facet, list(STATING)),
    ).fetchall()

    def raw(v: Any) -> bytes | None:
        return bytes(v) if v is not None else None

    out = []
    for r in rows:
        facts = SupportFacts(
            kind=r[1], added_by=r[2], observation_id=bytes(r[3]), sense=r[4], trust=r[5], state=r[6],
            turn_id=r[7], segment_id=raw(r[8]), author=r[9], origin=r[10], instruction=bool(r[11]),
            outside=bool(r[12]) if r[12] is not None else True, quote_of=raw(r[13]), content_sha=raw(r[14]),
            fidelity=r[15], as_read=bool(r[16]), blob=raw(r[17]), verdict=r[19],
        )  # fmt: skip
        if facts.kind == "owner":  # the user's no states no value
            if facts.added_by != "owner" or facts.trust != "owner_proven" or facts.verdict == "no":
                continue
        elif facts.state != "resolved" or facts.segment_id is None or facts.instruction:
            continue
        out.append(
            _Stated(r[0], facts, raw(r[18]), (facts.observation_id, facts.segment_id or b"", str(r[0])))
        )
    return sorted(out, key=lambda s: s.order)


def _overlap(a: Any, b: Any) -> bool:
    """Whether two valid times overlap (an unbounded end overlaps everything on its side)."""
    if not isinstance(a, Range) or not isinstance(b, Range):
        return True
    if a.isempty or b.isempty:
        return False

    def before(x: Range[Any], y: Range[Any]) -> bool:  # x ends before y starts
        if x.upper is None or y.lower is None:
            return False
        return x.upper < y.lower or (x.upper == y.lower and not (x.upper_inc and y.lower_inc))

    return not before(a, b) and not before(b, a)


def _revision(a: _Stated, b: _Stated) -> bool:
    """One observation is a later revision of the other: a change of the record, not a contradiction."""
    ida, idb = a.facts.observation_id, b.facts.observation_id
    return a.supersedes == idb or b.supersedes == ida


def _pair(sa: Sequence[_Stated], sb: Sequence[_Stated]) -> tuple[_Stated, _Stated] | None:
    for x in sa:
        for y in sb:
            if not _revision(x, y) and independent(x.facts, y.facts):
                return x, y
    return None


def _read(s: _Stated) -> bool:
    return s.facts.as_read or s.facts.fidelity == READING


def _slots(scope: _Scope, f: _Facet, types: GraphTypes) -> bool:
    if scope.kind == "event" and f.name == whenmod.TIME_FACET:
        return True
    if f.name not in types.single_of(f.type):
        return False
    return scope.kind != "role" or f.strength in ROLE_STRENGTHS


def find(conn: psycopg.Connection, scopes: Sequence[_Scope], *, types: GraphTypes) -> list[Contradiction]:
    """The contradictions in these scopes (see the module docstring). Reads only."""
    out: dict[bytes, Contradiction] = {}
    stated: dict[UUID, list[_Stated]] = {}

    def of(facet: UUID) -> list[_Stated]:
        if facet not in stated:
            stated[facet] = _stated(conn, facet)
        return stated[facet]

    for scope in scopes:
        slots: dict[tuple[str, str], list[_Facet]] = {}
        for f in _facets(conn, scope.nodes):
            if _slots(scope, f, types):
                slots.setdefault((f.name, f.issuer), []).append(f)
        for (name, issuer), facets in sorted(slots.items()):
            for fa, fb in combinations(facets, 2):
                if fa.value == fb.value or not _overlap(fa.valid, fb.valid):
                    continue
                if name == whenmod.TIME_FACET and whenmod.disjoint(fa.value, fb.value) is False:
                    continue  # two times that meet: no disagreement
                if scope.kind == "role" and fa.cluster == fb.cluster:
                    continue  # one thing: the entity scope's pair
                if fb.value < fa.value:
                    fa, fb = fb, fa
                idem = _digest(KIND, scope.kind, scope.key.hex(), name, issuer, fa.value, fb.value)
                if idem in out:
                    continue
                pair = _pair(of(fa.id), of(fb.id))
                if pair is None:
                    continue
                x, y = pair
                out[idem] = Contradiction(
                    scope.kind,
                    scope.key,
                    scope.matter,
                    name,
                    Side(fa.node, fa.id, fa.cluster, fa.value, x.id, x.facts.observation_id, _read(x)),
                    Side(fb.node, fb.id, fb.cluster, fb.value, y.id, y.facts.observation_id, _read(y)),
                    idem,
                )
    return list(out.values())


# -- the writes --------------------------------------------------------------------------------------------


def _journal(conn: psycopg.Connection, op: Op, surprise: UUID, codes: Sequence[str]) -> None:
    conn.execute(
        "INSERT INTO perception.change_log (op_id, actor, agent, op, target_kind, target_id, codes) "
        "VALUES (%s, 'code', %s, %s, 'surprise', %s, %s)",
        (op.op_id, op.agent, OP, surprise, list(codes)),
    )


def _record(
    conn: psycopg.Connection,
    reach: Reach | None,
    scopes: Sequence[_Scope],
    found: Sequence[Contradiction],
    op: Op,
) -> Detected:
    """Insert or reopen the rows found; clear the open rows the run looked at and did not find: with no
    `reach` (the nightly pass), every one; else those of a scope it looked at, an entity row on a node of a
    cluster it looked at (the cluster may have been split), and a role or event row of a matter whose
    scopes it looked at (the grouping may have changed)."""
    opened: list[UUID] = []
    for c in found:
        row = conn.execute(
            "INSERT INTO perception.surprise (id, kind, scope, scope_key, matter_id, slot, node_a, node_b, "
            "facet_a, facet_b, support_a, support_b, observation_a, observation_b, as_read, idem, op_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (idem) DO UPDATE SET state = 'open', cleared_at = NULL "
            "WHERE perception.surprise.state = 'cleared' RETURNING id",
            (
                uuid4(), KIND, c.scope, c.scope_key, c.matter, c.slot, c.a.node, c.b.node,
                c.a.facet, c.b.facet,
                c.a.support, c.b.support, c.a.observation, c.b.observation, c.as_read, c.idem, op.op_id,
            ),
        ).fetchone()  # fmt: skip
        if row is not None:
            opened.append(row[0])
            _journal(conn, op, row[0], [KIND, c.scope, c.slot, *(["as_read"] if c.as_read else [])])
    keys = sorted({s.key for s in scopes})
    nodes = sorted({n for s in scopes if s.kind == "entity" for n in s.nodes}, key=str)
    matters = sorted(reach.matters, key=str) if reach is not None else []
    cleared = [
        (r[0], r[1], r[2])
        for r in conn.execute(
            "UPDATE perception.surprise SET state = 'cleared', cleared_at = clock_timestamp() "
            "WHERE kind = %s AND state = 'open' AND NOT (idem = ANY(%s)) AND (%s OR scope_key = ANY(%s) "
            "OR (scope = 'entity' AND (node_a = ANY(%s) OR node_b = ANY(%s))) "
            "OR (scope <> 'entity' AND matter_id = ANY(%s))) "
            "RETURNING id, scope, slot",
            (KIND, [c.idem for c in found], reach is None, keys, nodes, nodes, matters),
        ).fetchall()
    ]
    for sid, scope, slot in sorted(cleared, key=lambda r: str(r[0])):
        _journal(conn, op, sid, [KIND, scope, slot, "cleared"])
    return Detected(tuple(found), tuple(opened), tuple(r[0] for r in cleared))


def detect(
    conn: psycopg.Connection, seeds: Iterable[UUID], *, types: GraphTypes, op: Op | None = None
) -> Detected:
    """Find and record the contradictions in the scopes the seed nodes reach. Inside the caller's
    transaction; writes only `surprise` and `change_log` rows."""
    reach = scopes_of(conn, seeds)
    if not reach.scopes and not reach.matters:
        return Detected()
    found = find(conn, reach.scopes, types=types)
    return _record(conn, reach, reach.scopes, found, op or Op("code", agent=AGENT))


def nightly(conn: psycopg.Connection, *, types: GraphTypes, op: Op | None = None) -> Detected:
    """The same over every scope of the store."""
    scopes = all_scopes(conn)
    return _record(conn, None, scopes, find(conn, scopes, types=types), op or Op("code", agent=AGENT_NIGHTLY))


def open_surprises(conn: psycopg.Connection) -> list[Mapping[str, Any]]:
    """The open contradictions, for readers (the export, the question manager), in a fixed order."""
    rows = conn.execute(
        "SELECT id, scope, matter_id, slot, node_a, node_b, support_a, support_b, observation_a, "
        "observation_b, "
        "as_read, detected_at FROM perception.surprise WHERE kind = %s AND state = 'open' "
        "ORDER BY detected_at, id",
        (KIND,),
    ).fetchall()
    keys = (
        "id", "scope", "matter", "slot", "node_a", "node_b", "support_a", "support_b", "observation_a",
        "observation_b", "as_read", "detected_at",
    )  # fmt: skip
    return [dict(zip(keys, r, strict=True)) for r in rows]


__all__ = [
    "AGENT",
    "AGENT_NIGHTLY",
    "KIND",
    "OP",
    "SCOPES",
    "Contradiction",
    "Detected",
    "Reach",
    "Side",
    "all_scopes",
    "detect",
    "find",
    "nightly",
    "open_surprises",
    "scopes_of",
]
