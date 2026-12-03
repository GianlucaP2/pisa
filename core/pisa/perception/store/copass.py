"""Code's corroboration pass (spec 3.5, "up: the code's corroboration pass after every ingest and at night").

`corroborate(conn, matters, *, corroboration, records, agent)` adds code's own supports to every live
`part_of` edge into each of `matters`, where the store shows a structure fact, then regrades the edges it
added to. `after_plan(conn, edges, ...)` runs it on the matters an extraction plan's edges point into (the
executor calls it after the plan and before its regrade). `nightly(conn, ...)` runs it on every matter that
changed since the last night (the journal's rows after the last `copass_nightly` row), then writes one
`copass_nightly` row.

**What a span is.** Each side of a structure fact is a span: a resolved evidence support of a live `part_of`
edge into the matter, or (the soft-key route only) a support of a key facet of the matter's side. A span
counts only when it may be evidence and is no reading: its segment is not labelled `instruction`, its origin
is not `quoted`, `forwarded`, `signature` or `boilerplate`, its part's fidelity is `source`, `rendition` or
`decoded`, and its stored quote is not "as read". So a structure support never rests on an instruction
segment (the gate's `injected` taint sets `instruction`), a restated copy, or a reading, on either side.

**One item, one link.** A structure fact ties two observations, not two claims: it says an item belongs with
the matter, not which of its claims does. So an observation whose spans support more than one live
`part_of` edge into the matter (two events claimed by one item) is an end of no fact for that matter. This
is what keeps a line the describer did not label, planted in a reply beside the reply's own event, a
hypothesis: the thread vouches for the reply, never for a second claim inside it.

**The routes**, between a span of the edge's own (in observation O) and a span of the matter (in another
observation P, possibly of the same edge). Two observations of one item (the same sense and subject, such
as one mail through two channels) are copies, never a fact about each other, and tie only by `uid`.

- `parent`: one replies to the other (O's `parent_ref` is P's subject, or P's is O's).
- `thread`: one names the other as its thread (O's `thread_ref` is P's subject, or P's is O's): a reply and
  the message that opened its thread. Two items that only share a thread id (two replies, two chat turns of
  one conversation, a fields-only `google_api` thread id) tie by nothing here.
- `uid`: two revisions of one record: the same source, channel and subject, both with a revision. When the
  record's own chain opened the matter (its evidence supports the matter node: a courier record alone opens
  a purchase), only revisions the source chains (one names the other as the revision it `supersedes`: a
  calendar event's update) tie: unchained revisions of the record that is the matter's only witness are one
  source saying it again, which ties the record to itself, never to the matter (gold grades such a link a
  hypothesis; m1-lures, where a sale's courier records open a purchase of their own).
- `soft_key` (A1's M3 ruling 2): a key facet value of the matter's side (a `soft` or `key` facet of the
  matter's cluster, or of an entity a live `role` edge of the matter binds) is stated by a structured record
  read with no model (the field of a `record` part, of origin `structured`, that the record sense's field map
  reads as that key; `records` says which) and by another observation (a support of the facet, or an
  evidence span of a `part_of` edge into the matter whose quote holds the value whole), the two
  **independent** as `grade.independent` says. One end is the edge's own: its evidence span, or the field of
  the record the edge's event came from.

- `party_key` (A1's ruling b): a key value of the matter's side (as for `soft_key`, but never an `email` or
  `phone`: the key of an order, a parcel, an invoice) stands whole in the evidence spans of two mails, the
  two **independent** (`grade.independent`), each from the matter's own party or carrier: the sender's
  address is an **anchored** `email` facet, or its domain within an anchored `domain` facet, of an entity a
  live `role` edge of the matter binds, never the user's own node (`store.party`: an anchor rests on the
  user's own sent mail to that address, on two mails from it that the user's receiving server authenticated
  with an aligned pass, or on the user's word; a mail the server found `unaligned` is nobody's). A display
  name, a model's word or a facet a model wrote never makes a party; a mail from any other sender is an
  unknown author here and ends no fact. It corroborates, never confirms.

- `same_event` (event agreement): two live `part_of` edges into the matter whose events are of one kind
  (the same node type), each the only link its observation has into the matter, whose spans are
  **independent** as `grade.independent` says (two observations, another author or another sense, neither
  a quote or a forward of the other, not two readings of one blob) and share a structural tie: a key value
  of the matter's side (a `key` or `soft` facet, as for `soft_key`) stands whole in both spans' quotes, or
  the two observations are of one item seen through two senses (the same subject), or they name one thread
  (the same `thread_ref`). The two events are then one event, and each edge gets the fact with the other's
  span as its other end. Never between two observations that are both outside text (trust `outside` or
  `lookalike`: text anyone could send, A1's M5 rule), never with a bound record's chain (below), and, for
  an event of a kind the user does not author, never between two spans the user wrote (the user's words
  alone never vouch for what someone else did; `Records.owner_kinds` names the kinds the user authors, and
  without them no pair of the user's spans agrees). An event that restates another (`relation:
  restates`: a reminder, a forward, a lure's shape) agrees with nothing, on either side: it moves no state
  and is no second witness of the event it repeats. It never confirms.

**Supports.** Each fact gives the edge one `structure` support, `added_by = code`, with its route and its
two ends (migration 0008: the support dies with either). An edge holds at most one current support per
route: the pass adds a route the edge does not hold yet, from the first fact found in a fixed order (the
other end's observation, then its segment, then the edge's own segment), so a second pass adds nothing.
Each support is one `graph.add_support` call: one journal row each.

**Collisions** (A1's rule, `replay.collision`): when the pass is given the catalog's `types`, the `soft_key`
supports (`structure` and `key_match`) of an edge into a matter whose members state conflicting values for
one slot (two events of one kind no rule repeats, at times that do not meet: two matters that share a key),
or of an edge whose step the matter's state contradicts, are **held** (`support.state = 'held'`, migration
0019): kept, counted for no grade, and released when the collision no longer holds; the edge is regraded
(it stays `corroborated` at most, from what else it holds), and the replay names it with a `key_claim`
surprise (`store.keyclaim`). A key fact found once the matter collided is held at once, before any regrade.

**Unanchored keys** (A1's W9 ruling (b), W8-4's principle: keys count only from anchored senders or the
user): a `soft_key` fact with an end whose author is not anchored for the matter (`party.key_anchored`:
outside text from an unanchored or look-alike sender) is held the same way, at once: a key match on such mail
never raises the grade (neither its `structure` nor its `key_match`, under any key guard), and the replay
names the edge with a `key_claim` whether its step agrees with the state or not (`store.keyclaim`).

**Confirmation** (ruling 2), on the `soft_key` route only, as a code `key_match` support at the same two
ends: when the key facet is held as a `key` (it passed its validator, V7), or when the edge's own end is the
structured record and its issuer is the matter's own party. The issuer is the party a field map declares
as the record's source (an entity it finds with `same = "source"`: the courier of a courier feed;
`records.parties` holds these (sense, entity type) pairs), and it is the matter's own party when a live
`role` edge of the matter binds a node of that type that a code support from an observation of the
record's source supports.
The `parent`, `thread`, `uid`, `same_event` and `party_key` routes never confirm.

**The binder's association is no fact.** The binder (`store/binder.py`) joins a record that shares no key
with any matter to the open matter it scores best, as a code-made hypothesis (a `binding` row bound to the
matter), and a later revision of that record follows it (the same source and subject: the record's chain).
A field map's join through an expectation that asks nothing of the party (`joins`, `party = "any"`: the
courier record that joins the one purchase awaiting it, A1's ruling 2) is an association too (a `binding`
row `joined`, migration 0017). Such an edge's membership rests on the binder's word alone. A structure fact
whose other end lies in one of
these observations ties the edge's observation to the bound record, not to the matter: two revisions of one
record prove they belong to each other, not that they belong to the matter the binder chose. So an
observation of a bound record's chain is never the other end of a fact, on any route. Its own edge may
still be tied by a fact whose other end is not an association (a key the matter's side holds, a mail it
replies to); until then it stays a hypothesis. An edge of a `joined` record's chain is tied by one route
only: `soft_key`, when the key the record states (its tracking number) also stands in a mail of the matter's
own party (`party.from_party` against the party's anchors, `party.addresses` and `party.carriers`); the join
itself never confirms, corroborates or agrees with anything (`same_event`).

Nothing here reads words: values are compared as `run.normalize` makes them, and every route is a column
equality. Nothing here logs.
"""

import json
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

import psycopg
from psycopg.pq import TransactionStatus

from pisa.catalog.graph import GraphTypes
from pisa.perception.store import graph, overdue, party, replay
from pisa.perception.store.grade import Corroboration, SupportFacts, independent
from pisa.perception.store.graph import Op, Support, Target, Write
from pisa.perception.tools.run import contains_whole, key_match, normalize

ROUTES = graph.ROUTES
NIGHTLY = "copass_nightly"  # the journal's op for one night's pass (its watermark)
AGENT_INGEST = "copass.ingest"
AGENT_NIGHTLY = "copass.nightly"
RFC6901 = "https://www.rfc-editor.org/rfc/rfc6901"
OWNER = "owner"  # the segment author, and the event kinds' author, that is the user
OUTSIDE = ("outside", "lookalike")  # the trust levels of text anyone could send (spec 2.2 rule 3)
IDENTITY = ("email", "phone")  # keys of who someone is, never the key of a matter's order or parcel

# A span that may be evidence and is no reading (the module docstring), with what the routes and the
# independence of two spans need of its segment, part and observation.
_SPAN = """
    SELECT s.target_id, s.observation_id, s.segment_id, s.quote, s.added_by, s.turn_id, s.state,
           o.source, o.channel, o.subject, o.revision, o.thread_ref, o.parent_ref, o.sense, o.trust,
           g.author, g.origin, g.quote_of, g.content_sha, p.fidelity, p.role,
           coalesce(p.blob_digest, d.blob_digest)
    FROM perception.support s
    JOIN perception.observation o ON o.id = s.observation_id
    JOIN perception.segment g ON g.id = s.segment_id
    JOIN perception.part p ON p.observation_id = g.observation_id AND p.part_id = g.part_id
    LEFT JOIN perception.part d ON d.observation_id = p.observation_id AND d.part_id = p.derived_from
    WHERE s.state = 'resolved' AND NOT s.as_read AND NOT g.instruction
      AND p.fidelity IN ('source', 'rendition', 'decoded')
      AND g.origin NOT IN ('quoted', 'forwarded', 'signature', 'boilerplate')
"""
_EDGE_SPANS = (
    _SPAN  # noqa: S608 (constants only)
    + " AND s.kind = 'evidence' AND s.target_kind = 'edge' AND s.target_id IN (SELECT edge_id FROM "
    "perception.edge WHERE to_id = %s AND type = 'part_of' AND status = 'live' AND upper_inf(sys)) "
    "ORDER BY s.observation_id, s.segment_id, s.target_id"
)
# the live key facets of the matter's side: its own cluster, and the clusters its live role edges bind
_SIDE = """
    WITH side AS (
        SELECT id FROM perception.node
        WHERE canonical_id = (SELECT canonical_id FROM perception.node WHERE id = %s)
        UNION
        SELECT n.id FROM perception.edge e
        JOIN perception.node b ON b.id = e.to_id
        JOIN perception.node n ON n.canonical_id = b.canonical_id
        WHERE e.from_id = %s AND e.type = 'role' AND e.status = 'live' AND upper_inf(e.sys)
    )
    SELECT f.id, f.name, f.value_norm, f.strength, f.node_id FROM perception.facet f
    JOIN side ON side.id = f.node_id
    WHERE f.strength IN ('key', 'soft') AND upper_inf(f.sys) ORDER BY f.id
"""
# the fields of record observations, with the record's text: the same columns as `_SPAN` (no support yet)
_RECORD_FIELDS = """
    SELECT NULL::uuid, g.observation_id, g.id, NULL::text, 'code', NULL::uuid, 'resolved',
           o.source, o.channel, o.subject, o.revision, o.thread_ref, o.parent_ref, o.sense, o.trust,
           g.author, g.origin, g.quote_of, g.content_sha, p.fidelity, p.role, p.blob_digest,
           g.selector, p.body
    FROM perception.segment g
    JOIN perception.observation o ON o.id = g.observation_id
    JOIN perception.part p ON p.observation_id = g.observation_id AND p.part_id = g.part_id
    WHERE g.observation_id = ANY(%s) AND p.role = 'record' AND g.origin = 'structured' AND NOT g.instruction
      AND p.fidelity IN ('source', 'rendition', 'decoded') AND p.body IS NOT NULL
    ORDER BY g.observation_id, g.id
"""
# the observations of the chains the binder joined to the matter: a record it bound there, and every
# observation of the same source and subject (its other revisions)
_ASSOCIATED = """
    SELECT o.id, bool_or(x.outcome = 'joined') FROM perception.binding x
    JOIN perception.observation b ON b.id = x.observation_id
    JOIN perception.observation o ON o.source = b.source AND o.subject = b.subject
    WHERE x.outcome IN ('bound', 'joined') AND x.matter_id = %s
    GROUP BY o.id
"""
# the revision chain the sources state: each observation that names an earlier one it supersedes
_SUPERSEDES = """
    SELECT id, supersedes FROM perception.observation WHERE id = ANY(%s) AND supersedes IS NOT NULL
"""
# the observations of the record chains that opened the matter: a record (with a revision) whose own evidence
# supports the matter node, and every observation of the same source and subject (its other revisions)
_OPENED = """
    SELECT DISTINCT o.id FROM perception.support s
    JOIN perception.observation b ON b.id = s.observation_id
    JOIN perception.observation o ON o.source = b.source AND o.subject = b.subject
    WHERE s.target_kind = 'node' AND s.target_id = %s AND s.kind = 'evidence'
      AND coalesce(b.revision, '') <> ''
"""
# the event kind (node type) of each live part_of edge into the matter, but a restatement's
_EVENT_KINDS = """
    SELECT e.edge_id, n.type FROM perception.edge e JOIN perception.node n ON n.id = e.from_id
    WHERE e.to_id = %s AND e.type = 'part_of' AND e.status = 'live' AND upper_inf(e.sys) AND n.class = 'event'
      AND coalesce(n.attrs->>'relation', '') <> 'restates'
"""
_FACET_SPANS = (
    _SPAN + " AND s.target_kind = 'facet' AND s.target_id = ANY(%s) ORDER BY s.observation_id, s.segment_id"
)


@dataclass(frozen=True)
class Span:
    """One side of a structure fact: a support's span and what the routes read of it."""

    target: UUID  # the edge (or facet) the support is of
    observation_id: bytes
    segment_id: bytes
    quote: str | None
    source: str
    channel: str
    subject: str
    revision: str
    thread_ref: str | None
    parent_ref: str | None
    sense: str
    structured: bool  # a field of a record, read by code (a field map)
    facts: SupportFacts

    def order(self) -> tuple[bytes, bytes]:
        return self.observation_id, self.segment_id


def _span(r: Sequence[Any], structured: bool = False) -> Span:
    def raw(v: Any) -> bytes | None:
        return bytes(v) if v is not None else None

    facts = SupportFacts(
        kind="evidence", added_by=r[4], observation_id=bytes(r[1]), sense=r[13], trust=r[14], state=r[6],
        turn_id=r[5], segment_id=bytes(r[2]), author=r[15], origin=r[16], quote_of=raw(r[17]),
        content_sha=raw(r[18]), fidelity=r[19], blob=raw(r[21]),
    )  # fmt: skip
    return Span(
        r[0], bytes(r[1]), bytes(r[2]), r[3], r[7], r[8], r[9], r[10], r[11], r[12], r[13], structured, facts
    )


def _copies(a: Span, b: Span) -> bool:
    """Two observations of one item (one mail through two channels): a fact about nothing."""
    return a.sense == b.sense and a.subject == b.subject


def tie(a: Span, b: Span) -> str | None:
    """The route that ties two spans' observations by structure (`parent`, `thread`, `uid`), or None."""
    if a.observation_id == b.observation_id:
        return None
    if _copies(a, b):
        same_record = a.source == b.source and a.channel == b.channel
        return "uid" if same_record and a.revision and b.revision else None
    if a.parent_ref == b.subject or b.parent_ref == a.subject:
        return "parent"
    if a.thread_ref == b.subject or b.thread_ref == a.subject:
        return "thread"
    return None


@dataclass(frozen=True)
class Fact:
    """A structure support to add: the edge, its route, its own end and the other end, and whether the
    route also confirms (a `key_match` at the same ends)."""

    edge: UUID
    route: str
    own: Span
    other: Span
    confirms: bool = False

    def support(self, kind: str) -> Support:
        return Support(
            kind, "code", self.own.observation_id, self.own.segment_id,
            slot="key" if kind == "key_match" else None, route=self.route,
            partner_observation=self.other.observation_id, partner_segment=self.other.segment_id,
        )  # fmt: skip


@dataclass(frozen=True)
class Records:
    """What the field maps say about the records they read (ruling 2), as data the pass needs:

    - `keys`: sense -> the (key facet name, JSON Pointer) pairs its field map reads as a key, so a record's
      own statement of a key is that field's value;
    - `parties`: the (sense, entity type) pairs a field map declares as its record's source
      (`same = "source"`): the party that issues the record."""

    keys: Mapping[str, tuple[tuple[str, str], ...]]
    parties: frozenset[tuple[str, str]]
    owner_kinds: frozenset[str] = frozenset()  # the event node types the user authors (`event.<kind>`)


NO_RECORDS = Records({}, frozenset())


def records_of(maps: Any, facets_of: Any, events: Mapping[str, Any] | None = None) -> Records:
    """`Records` from the field maps (`tools.fieldmap.FieldMaps`), the catalog's facet strengths
    (`GraphTypes.facets_of`) and its event kinds (`GraphTypes.events`, for `owner_kinds`); typed loosely so
    the store depends on none of them."""
    keys: dict[str, list[tuple[str, str]]] = defaultdict(list)
    parties = set()
    for sense, fm in maps.maps.items():
        for e in fm.entities:
            if e.same == "source":
                parties.add((sense, e.type))
            strengths = facets_of(e.type)
            keys[sense] += [(f.name, f.pointer) for f in e.facets if strengths.get(f.name) == "key"]
    owner = frozenset(f"event.{k}" for k, v in (events or {}).items() if getattr(v, "author", None) == OWNER)
    return Records({k: tuple(sorted(v)) for k, v in sorted(keys.items()) if v}, frozenset(parties), owner)


def _walk(doc: Any, pointer: str) -> Any:
    """RFC 6901 over a parsed JSON document; None when the pointer names nothing."""
    node = doc
    for raw in pointer.split("/")[1:]:
        token = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, Mapping) and token in node:
            node = node[token]
        elif isinstance(node, list) and token.isdigit() and int(token) < len(node):
            node = node[int(token)]
        else:
            return None
    return node


def _record_statements(
    conn: psycopg.Connection, spans: Sequence[Span], records: Records
) -> dict[tuple[str, str], list[Span]]:
    """(key facet name, value as compared) -> the record fields that state it: in each observation of a
    record sense that supports an edge here, the field its field map reads as that key. The span's target is
    the edge the record supports."""
    edge_of = {s.observation_id: s.target for s in spans if s.sense in records.keys}
    out: dict[tuple[str, str], list[Span]] = defaultdict(list)
    if not edge_of:
        return out
    for r in conn.execute(_RECORD_FIELDS, (list(edge_of),)).fetchall():
        selector = r[22][0] if isinstance(r[22], list) else r[22]
        if not (isinstance(selector, Mapping) and selector.get("conformsTo") == RFC6901):
            continue
        for name, pointer in records.keys.get(r[13], ()):
            if selector.get("value") != pointer:
                continue
            value = _walk(json.loads(r[23]), pointer)
            if isinstance(value, str) and value:
                span = _span([edge_of[bytes(r[1])], *r[1:22]], structured=True)
                out[name, normalize(value)].append(span)
    return out


def _issuer_is_party(
    conn: psycopg.Connection, matter: UUID, record: Span, holder: UUID, records: Records
) -> bool:
    """A live `role` edge of the matter binds a node (outside the key holder's cluster) of a type the
    record's field map declares as its source, supported by code from an observation of that source."""
    types = sorted(t for s, t in records.parties if s == record.sense)
    if not types:
        return False
    row = conn.execute(
        "SELECT 1 FROM perception.edge e JOIN perception.node n ON n.id = e.to_id "
        "JOIN perception.support s ON s.target_kind = 'node' AND s.target_id = n.id AND s.added_by = 'code' "
        "JOIN perception.observation o ON o.id = s.observation_id "
        "WHERE e.from_id = %s AND e.type = 'role' AND e.status = 'live' AND upper_inf(e.sys) "
        "AND n.type = ANY(%s) AND o.source = %s AND n.canonical_id <> "
        "(SELECT canonical_id FROM perception.node WHERE id = %s) LIMIT 1",
        (matter, types, record.source, holder),
    ).fetchone()
    return row is not None


def _party_mails(
    conn: psycopg.Connection, matter: UUID, observations: Iterable[bytes], types: GraphTypes | None
) -> frozenset[bytes]:
    """Of these observations, the mails from the matter's own party (`party.from_party` against
    `party.addresses`)."""
    emails, domains = party.addresses(conn, matter, types)
    carried = party.carriers(conn, matter, types)
    if not emails and not domains and not carried:
        return frozenset()
    return frozenset(
        bytes(r[0])
        for r in conn.execute(
            "SELECT id, actor_ids, proof_ref FROM perception.observation "
            "WHERE id = ANY(%s) AND sense = 'mail'",
            (sorted(set(observations)),),
        ).fetchall()
        if party.from_party(r[1] or [], r[2], emails, domains, carried)
    )


def _soft_key_facts(
    conn: psycopg.Connection,
    matter: UUID,
    spans: Sequence[Span],
    records: Records,
    associated: frozenset[bytes] = frozenset(),
    joined: frozenset[bytes] = frozenset(),
    types: GraphTypes | None = None,
) -> list[Fact]:
    """Ruling 2's facts (the module docstring): per key value of the matter's side, a record field that
    states it and an independent statement of it, one end in the edge's own observation. When the edge's
    own end lies in a `joined` record's chain, the other end must be a mail of the matter's own party."""
    facets = conn.execute(_SIDE, (matter, matter)).fetchall()
    fields = _record_statements(conn, spans, records)
    if not facets or not fields:
        return []
    groups: dict[tuple[str, str], list[tuple[UUID, str, UUID]]] = defaultdict(list)
    for facet_id, name, value, strength, node in facets:
        groups[name, value].append((facet_id, strength, node))
    facet_spans: dict[UUID, list[Span]] = defaultdict(list)
    for r in conn.execute(_FACET_SPANS, ([f[0] for f in facets],)).fetchall():
        facet_spans[r[0]].append(_span(r))
    edge_obs: dict[UUID, set[bytes]] = defaultdict(set)
    for s in spans:
        edge_obs[s.target].add(s.observation_id)
    out: list[Fact] = []
    for (name, value), held in sorted(groups.items()):
        if not fields.get((name, value)):
            continue
        validated = any(strength == "key" for _, strength, _ in held)
        holder = held[0][2]
        stated = [*fields[name, value], *(x for f, _, _ in held for x in facet_spans[f])]
        stated += [s for s in spans if s.quote is not None and contains_whole(normalize(s.quote), value)]
        stated.sort(key=lambda x: (x.order(), not x.structured))
        party_mails = (
            _party_mails(conn, matter, (x.observation_id for x in stated), types)
            if joined & {x.observation_id for x in stated}
            else frozenset()
        )
        for edge, observations in sorted(edge_obs.items()):
            own = [x for x in stated if x.target == edge and x.observation_id in observations]
            for a in own:
                b = next(
                    (
                        b
                        for b in stated
                        if b.observation_id not in observations
                        and b.observation_id not in associated
                        and (a.structured or b.structured)
                        and (a.observation_id not in joined or b.observation_id in party_mails)
                        and independent(a.facts, b.facts)
                    ),
                    None,
                )
                if b is None:
                    continue
                confirms = validated or (a.structured and _issuer_is_party(conn, matter, a, holder, records))
                out.append(Fact(edge, "soft_key", a, b, confirms))
                break
    return out


def _route_facts(
    spans: Sequence[Span],
    associated: frozenset[bytes] = frozenset(),
    chained: frozenset[frozenset[bytes]] = frozenset(),
    opened: frozenset[bytes] = frozenset(),
) -> list[Fact]:
    """The `parent`, `thread` and `uid` facts: per edge and route, the first in the fixed order. The other
    end is never in an `associated` observation (the binder's); a `uid` fact's other end is never in an
    `opened` chain unless the pair is `chained` (see the module docstring)."""
    by: dict[str, dict[Any, list[Span]]] = {k: defaultdict(list) for k in ("subject", "parent", "thread")}
    for s in spans:
        by["subject"][s.subject].append(s)
        if s.parent_ref is not None:
            by["parent"][s.parent_ref].append(s)
        if s.thread_ref is not None:
            by["thread"][s.thread_ref].append(s)
    best: dict[tuple[UUID, str], tuple[tuple[bytes, bytes, bytes], Fact]] = {}
    for a in spans:
        near = [*by["subject"][a.subject], *by["parent"][a.subject], *by["thread"][a.subject]]
        for ref in (a.parent_ref, a.thread_ref):
            if ref is not None:
                near += by["subject"][ref]
        for b in near:
            if b.observation_id in associated:
                continue
            route = tie(a, b)
            if route is None or (
                route == "uid"
                and b.observation_id in opened
                and frozenset((a.observation_id, b.observation_id)) not in chained
            ):
                continue
            rank = (b.observation_id, b.segment_id, a.segment_id)
            key = (a.target, route)
            if key not in best or rank < best[key][0]:
                best[key] = (rank, Fact(a.target, route, a, b))
    return [best[k][1] for k in sorted(best, key=lambda k: (k[0], ROUTES.index(k[1])))]


def _agree(a: Span, b: Span, kind: str, values: Sequence[str], records: Records) -> bool:
    """Whether two spans of two edges whose events are of `kind` are one event (`same_event`, the module
    docstring): independent, not both outside text, not both the user's for a kind the user does not author,
    and tied by a key value both state, one item's subject, or one thread."""
    if a.target == b.target or _copies(a, b) or not independent(a.facts, b.facts):
        return False
    if a.facts.trust in OUTSIDE and b.facts.trust in OUTSIDE:
        return False
    if kind not in records.owner_kinds and a.facts.author == OWNER and b.facts.author == OWNER:
        return False
    if a.subject == b.subject or (a.thread_ref is not None and a.thread_ref == b.thread_ref):
        return True
    if a.quote is None or b.quote is None:
        return False
    qa, qb = normalize(a.quote), normalize(b.quote)
    return any(contains_whole(qa, v) and contains_whole(qb, v) for v in values)


def _same_event_facts(
    conn: psycopg.Connection,
    matter: UUID,
    spans: Sequence[Span],
    records: Records,
    associated: frozenset[bytes] = frozenset(),
    joined: frozenset[bytes] = frozenset(),
) -> list[Fact]:
    """The `same_event` facts: per edge, the first agreeing span of another edge of the same event kind, in
    the fixed order (the other end's observation, its segment, the edge's own segment)."""
    kinds = dict(conn.execute(_EVENT_KINDS, (matter,)).fetchall())
    values = sorted({r[2] for r in conn.execute(_SIDE, (matter, matter)).fetchall()})
    by_kind: dict[str, list[Span]] = defaultdict(list)
    for s in spans:
        if s.target in kinds:
            by_kind[kinds[s.target]].append(s)
    best: dict[UUID, tuple[tuple[bytes, bytes, bytes], Fact]] = {}
    for kind, group in sorted(by_kind.items()):
        for a in group:
            if a.observation_id in joined:
                continue  # a join that asks nothing of the party agrees with nothing (the module docstring)
            for b in group:
                if b.observation_id in associated or not _agree(a, b, kind, values, records):
                    continue
                rank = (b.observation_id, b.segment_id, a.segment_id)
                if a.target not in best or rank < best[a.target][0]:
                    best[a.target] = (rank, Fact(a.target, "same_event", a, b))
    return [best[k][1] for k in sorted(best)]


def _party_key_facts(
    conn: psycopg.Connection,
    matter: UUID,
    spans: Sequence[Span],
    associated: frozenset[bytes] = frozenset(),
    types: GraphTypes | None = None,
) -> list[Fact]:
    """A1's ruling (b): the same soft key of the matter's side stated whole in two independent mails, both
    from the matter's own party or carrier (`party.from_party` against the parties' anchored addresses,
    `party.addresses`). A `structure` support on the route `party_key`
    that corroborates and never confirms. An observation whose sender matches no party is an unknown author
    here and ends no fact."""
    emails, domains = party.addresses(conn, matter, types)
    carried = party.carriers(conn, matter, types)
    if not emails and not domains and not carried:
        return []
    values = sorted({r[2] for r in conn.execute(_SIDE, (matter, matter)).fetchall() if r[1] not in IDENTITY})
    mails = [
        s for s in spans if s.sense == "mail" and s.quote is not None and s.observation_id not in associated
    ]
    if not values or len(mails) < 2:
        return []
    senders = {
        bytes(r[0]): party.from_party(r[1] or [], r[2], emails, domains, carried)
        for r in conn.execute(
            "SELECT id, actor_ids, proof_ref FROM perception.observation WHERE id = ANY(%s)",
            (sorted({s.observation_id for s in mails}),),
        ).fetchall()
    }
    ends = sorted((s for s in mails if senders.get(s.observation_id)), key=lambda x: (x.order(), x.target))
    out: dict[UUID, Fact] = {}
    for a in ends:
        if a.target in out:
            continue
        qa = normalize(a.quote or "")
        stated = [v for v in values if contains_whole(qa, v)]
        for b in ends:
            if b.observation_id == a.observation_id or _copies(a, b) or not independent(a.facts, b.facts):
                continue
            qb = normalize(b.quote or "")
            if any(contains_whole(qb, v) for v in stated):
                out[a.target] = Fact(a.target, "party_key", a, b)
                break
    return [out[k] for k in sorted(out)]


def facts_for(
    conn: psycopg.Connection, matter: UUID, records: Records = NO_RECORDS, types: GraphTypes | None = None
) -> list[Fact]:
    """Every structure fact the store shows for the live `part_of` edges into `matter` (reads only). With
    `types`, the catalog's carrier domains are anchors of the matter's party too, of an authenticated mail
    only (`party.carriers`)."""
    spans = [_span(r) for r in conn.execute(_EDGE_SPANS, (matter,)).fetchall()]
    links: dict[bytes, set[UUID]] = defaultdict(set)
    for s in spans:
        links[s.observation_id].add(s.target)
    one = [s for s in spans if len(links[s.observation_id]) == 1]  # one item, one link (the docstring)
    rows = conn.execute(_ASSOCIATED, (matter,)).fetchall()
    associated = frozenset(bytes(r[0]) for r in rows)
    joined = frozenset(bytes(r[0]) for r in rows if r[1])
    seen = sorted({s.observation_id for s in one})
    chained = frozenset(
        frozenset((bytes(r[0]), bytes(r[1]))) for r in conn.execute(_SUPERSEDES, (seen,)).fetchall()
    )
    opened = frozenset(bytes(r[0]) for r in conn.execute(_OPENED, (matter,)).fetchall())
    return (
        _route_facts(one, associated, chained, opened)
        + _soft_key_facts(conn, matter, one, records, associated, joined, types)
        + _same_event_facts(conn, matter, one, records, associated, joined)
        + _party_key_facts(conn, matter, one, associated, types)
    )


# the matter's live part_of edges' code key facts (`soft_key`) to hold, or to release, with the edges they
# changed: a collided edge's resolved ones become held, any other edge's held ones resolved again
_HOLD = """
    UPDATE perception.support s SET state = CASE WHEN s.target_id = ANY(%(c)s) THEN 'held' ELSE 'resolved' END
    FROM perception.edge e
    WHERE s.target_kind = 'edge' AND s.target_id = e.edge_id AND e.to_id = %(m)s AND e.type = 'part_of'
      AND upper_inf(e.sys) AND s.added_by = 'code' AND s.route = 'soft_key'
      AND s.state = CASE WHEN s.target_id = ANY(%(c)s) THEN 'resolved' ELSE 'held' END
    RETURNING s.target_id
"""


# the code key facts the matter's live part_of edges hold: (edge, own end's observation, other end's)
_KEY_ENDS = """
    SELECT s.target_id, s.observation_id, s.partner_observation FROM perception.support s
    JOIN perception.edge e ON e.edge_id = s.target_id AND upper_inf(e.sys)
    WHERE s.target_kind = 'edge' AND e.to_id = %s AND e.type = 'part_of' AND s.added_by = 'code'
      AND s.route = 'soft_key' AND s.kind IN ('structure', 'key_match')
"""


def _unanchored(
    conn: psycopg.Connection, matter: UUID, found: Sequence[Fact], types: GraphTypes
) -> frozenset[UUID]:
    """The edges whose key fact, found now or held from before, has an end no anchored author wrote
    (`replay.unanchored_keys`, `party.key_anchored`): its supports are held like a collision's, so a key
    match on unanchored or look-alike mail never raises a grade, the all-validated key included, and the
    replay names the edge with a key claim (A1's W9 ruling (b))."""
    ends = [(f.edge, f.own.observation_id, f.other.observation_id) for f in found if f.route == "soft_key"]
    ends += [(r[0], bytes(r[1]), bytes(r[2]) if r[2] else None) for r in conn.execute(_KEY_ENDS, (matter,))]
    return replay.unanchored_keys(conn, matter, ends, types)


# the live part_of edges into the matter whose V9 key match (`tools.run.code_supports`) is held: a statement
# of it no anchored author made when the edge was written
_HELD_V9 = """
    SELECT DISTINCT s.target_id FROM perception.support s
    JOIN perception.edge e ON e.edge_id = s.target_id AND upper_inf(e.sys) AND e.status = 'live'
    WHERE s.target_kind = 'edge' AND e.to_id = %s AND e.type = 'part_of' AND s.kind = 'key_match'
      AND s.added_by = 'code' AND s.route IS NULL AND s.state = 'held'
    ORDER BY 1
"""


def _anchored_since(
    conn: psycopg.Connection, op: Op, matter: UUID, types: GraphTypes, corroboration: Corroboration
) -> list[UUID]:
    """V9's key matches held for an unanchored statement, looked for again: once both statements of one are
    an anchored author's (the party anchored since), code adds that key match, which counts (A1's W9 ruling
    (b)); the held one stays history. The edges it was added to."""
    out = []
    for (edge,) in conn.execute(_HELD_V9, (matter,)).fetchall():
        found = key_match(conn, edge, matter, types)
        if found is not None and found[1]:
            w = graph.add_support(conn, op, Target("edge", edge), found[0], corroboration=corroboration)
            if w.accepted and "supported" in w.codes:
                out.append(edge)
    return out


def _hold(conn: psycopg.Connection, matter: UUID, collided: frozenset[UUID]) -> list[UUID]:
    """Hold the code key facts of the matter's `collided` edges and release the others' (A1's collision
    rule; the module docstring); the edges whose supports changed, to regrade."""
    rows = conn.execute(_HOLD, {"m": matter, "c": sorted(collided)}).fetchall()
    return sorted({r[0] for r in rows})


def _held(conn: psycopg.Connection, edges: Sequence[UUID]) -> set[tuple[UUID, str, str]]:
    rows = conn.execute(
        "SELECT target_id, kind, route FROM perception.support WHERE target_kind = 'edge' "
        "AND target_id = ANY(%s) AND route IS NOT NULL AND state IN ('resolved', 'held')",
        (list(edges),),
    ).fetchall()
    return {(r[0], r[1], r[2]) for r in rows}


@dataclass(frozen=True)
class Pass:
    """What one pass did: the supports it added (edge, kind, route), and the edges whose grade moved."""

    added: tuple[tuple[UUID, str, str], ...] = ()
    regraded: tuple[Write, ...] = ()


def corroborate(
    conn: psycopg.Connection,
    matters: Iterable[UUID],
    *,
    corroboration: Corroboration,
    records: Records = NO_RECORDS,
    agent: str = AGENT_INGEST,
    types: GraphTypes | None = None,
) -> Pass:
    """Add the structure supports the store shows for each matter's live `part_of` edges, then regrade
    the edges added to (see the module docstring). With `types`, the matters' party addresses are written
    first (`party.anchor`), so `party_key` reads them. Runs inside the caller's transaction."""
    op = Op("code", agent=agent)
    added: list[tuple[UUID, str, str]] = []
    moved: set[UUID] = set()  # edges whose key facts were held or released
    matters = sorted(set(matters))
    if types is not None:
        party.anchor(conn, matters, types)
    for matter in matters:
        found = facts_for(conn, matter, records, types)
        held = _held(conn, [f.edge for f in found])
        # A1's collision rule: no key match confirms into a matter whose members state conflicting values
        # for one slot, nor an edge whose step its state contradicts (`replay.collision`); and no key fact
        # with an end no anchored author wrote raises a grade (A1's W9 ruling (b), `_unanchored`)
        collided = replay.blocked(conn, types, matter) if types is not None and found else frozenset()
        if types is not None:
            collided |= _unanchored(conn, matter, found, types)
            moved.update(_anchored_since(conn, op, matter, types, corroboration))
        for fact in found:
            kinds = ["structure", *(["key_match"] if fact.confirms else [])]
            for kind in kinds:
                if (fact.edge, kind, fact.route) in held:
                    continue
                w = graph.add_support(
                    conn, op, Target("edge", fact.edge), fact.support(kind), corroboration=corroboration
                )
                if w.accepted:
                    held.add((fact.edge, kind, fact.route))
                    added.append((fact.edge, kind, fact.route))
        if types is not None:
            moved.update(_hold(conn, matter, collided))
    regraded = tuple(
        graph.regrade(conn, Target("edge", e), op, corroboration=corroboration)
        for e in sorted({e for e, _, _ in added} | moved)
    )
    return Pass(tuple(added), regraded)


def matters_of(conn: psycopg.Connection, edges: Sequence[UUID]) -> list[UUID]:
    """The matters these edges' current `part_of` versions point into."""
    rows = conn.execute(
        "SELECT DISTINCT to_id FROM perception.edge WHERE edge_id = ANY(%s) AND type = 'part_of' "
        "AND upper_inf(sys) ORDER BY to_id",
        (list(edges),),
    ).fetchall()
    return [r[0] for r in rows]


def after_plan(
    conn: psycopg.Connection,
    edges: Sequence[UUID],
    *,
    corroboration: Corroboration,
    records: Records = NO_RECORDS,
    types: GraphTypes | None = None,
) -> Pass:
    """The pass after an extraction plan: every matter one of its edges points into."""
    return corroborate(
        conn, matters_of(conn, edges), corroboration=corroboration, records=records, agent=AGENT_INGEST,
        types=types,
    )  # fmt: skip


_CHANGED = """
    WITH mark AS (SELECT coalesce(max(seq), 0) AS seq FROM perception.change_log WHERE op = %s),
    t AS (
        SELECT DISTINCT c.target_kind, c.target_id FROM perception.change_log c, mark
        WHERE c.seq > mark.seq AND c.target_id IS NOT NULL
    ),
    touched AS (
        SELECT target_id AS id FROM t WHERE target_kind = 'node'
        UNION SELECT f.node_id FROM t JOIN perception.facet f
            ON t.target_kind = 'facet' AND f.id = t.target_id
        UNION SELECT e.from_id FROM t JOIN perception.edge e
            ON t.target_kind = 'edge' AND e.edge_id = t.target_id
        UNION SELECT e.to_id FROM t JOIN perception.edge e
            ON t.target_kind = 'edge' AND e.edge_id = t.target_id
    )
    SELECT m.id FROM perception.node m WHERE m.class = 'matter' AND (
        m.id IN (SELECT id FROM touched)
        OR m.id IN (SELECT e.to_id FROM perception.edge e JOIN touched ON e.from_id = touched.id
                    WHERE e.type = 'part_of' AND e.status = 'live' AND upper_inf(e.sys))
        OR m.id IN (SELECT e.from_id FROM perception.edge e JOIN touched ON e.to_id = touched.id
                    WHERE e.type = 'role' AND e.status = 'live' AND upper_inf(e.sys)))
    ORDER BY m.id
"""


def changed_matters(conn: psycopg.Connection) -> list[UUID]:
    """The matters a journal row after the last night's pass touched: the matter, an edge into or out of
    it, one of its events, an entity it binds, or one of their facets."""
    return [r[0] for r in conn.execute(_CHANGED, (NIGHTLY,)).fetchall()]


def nightly(
    conn: psycopg.Connection,
    *,
    corroboration: Corroboration,
    records: Records = NO_RECORDS,
    types: GraphTypes | None = None,
    known: datetime | None = None,
) -> Pass:
    """The night's pass: every edge of every matter changed since the last night, then the watermark.
    With `types`, the replay then runs for those matters and for every matter whose playbook moved
    (`store.replay`). `known` is the night's instant on the user's time line: the expectations the pass
    derived (and any not stamped yet) are first known then (`overdue.know`); with none, nothing is stamped."""
    if conn.info.transaction_status != TransactionStatus.INTRANS:
        raise graph.NotInTransaction("the nightly pass runs inside the caller's transaction")
    changed = changed_matters(conn)
    done = corroborate(
        conn, changed, corroboration=corroboration, records=records, agent=AGENT_NIGHTLY, types=types
    )
    if types is not None:
        replay.run(conn, [*changed, *replay.stale(conn, types)], types)
    if known is not None:
        overdue.know(conn, known)
    conn.execute(
        "INSERT INTO perception.change_log (op_id, actor, agent, op, codes) VALUES (%s, 'code', %s, %s, %s)",
        (Op("code").op_id, AGENT_NIGHTLY, NIGHTLY, [f"supports_{len(done.added)}"]),
    )
    return done


__all__ = [
    "AGENT_INGEST",
    "AGENT_NIGHTLY",
    "NIGHTLY",
    "NO_RECORDS",
    "ROUTES",
    "Fact",
    "Pass",
    "Records",
    "Span",
    "after_plan",
    "changed_matters",
    "corroborate",
    "facts_for",
    "matters_of",
    "nightly",
    "records_of",
    "tie",
]
