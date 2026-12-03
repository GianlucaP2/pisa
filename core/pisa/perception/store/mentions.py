"""Mention linking: which segments name a known entity (stage 0's mention bar, spec 2.2 rule 6).

`link(conn, observation, ...)` runs after an extraction plan (or a field map's plan) has run on the
observation, in the same transaction, and ties segments of the observation to the known entities they
mention, as `perception.mention` rows (migration 0010), by two routes, both structure only:

- `stated`: the segment states a known entity's live `key`, `soft` or `name` facet value **whole** (both as
  `tools.run.normalize` makes them, `contains_whole`; no word list). Every node of class `entity` with such
  a facet is known (attributes and appearances never identify). A segment that states the values of two
  entities mentions both. `facet` is the facet's name.
- `author`: the segment is the actor's own words: its author is the observation's actor role and its origin
  is not `quoted` or `forwarded`, and the store knows who the actor is, by structure: the user's own
  capture (trust `owner_proven`, actor `owner`) is the user (`identity.user_nodes`); a structured record of a
  source whose field map declares the source's party (`parties`: (sense, entity type), as the
  corroboration pass reads them) is that party's node, supported by code from an observation of the same
  source; any other capture whose trust is not `lookalike` is the one entity cluster whose live `name`
  facet equals the actor's display name (none when two clusters hold it). `facet` is `""`.

**What a mention is.** Evidence that the span names the entity, and nothing more. It is not a support: the
grade function, the key match, a merge, the candidate routes, the binder and the evidence locality of V5 read
the `support` table only, so a mention never grades an edge, never confirms a key, never accepts a merge and
never makes an observation local to an entity. It exists so that "which items talk about this order?" has
an answer beyond the spans a plan happened to cite (the export's entity mentions, pred-1.1).

**Which spans.** Every segment of the observation except one the gate labelled `instruction` (its `injected`
taint): text addressed to a program names nobody. For `stated`, quoted, forwarded, signature and boilerplate
spans name what they state, and are kept (a mention is no evidence, so spec 4.2 V4 does not apply). A
segment's words are what the resolver copies (`store.resolve`): its text, a field's string value, or a
decoded code's value when its check is valid; for a media segment, each of its descriptions. A mention found
only in a reading (a transcript, scene text, a recogniser's output, a `partial` description) is kept with
`as_read` set; a reading can never become a key (spec 2.2 rule 7), and a mention is no key.

Idempotent: one row per (entity node, segment), the first route found (`stated`, then `author`), so a second
run adds nothing. Each new row writes one `change_log` row (op `mention`, the node's id, the route and, for
`stated`, the facet's strength as codes). Nothing here logs.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID

import psycopg

from pisa.perception.observation import segment_id
from pisa.perception.store.graph import Op
from pisa.perception.store.identity import user_nodes
from pisa.perception.store.resolve import BlobLoader, ImageSize, Refusal, Resolved, resolve
from pisa.perception.tools.run import contains_whole, normalize

STRENGTHS = ("key", "soft", "name")  # the facets whose stated value names an entity
ROUTES = ("stated", "author")
AGENT = "mentions.link"
OP = "mention"
READING = "reading"
OWNER = "owner"
RESTATED = ("quoted", "forwarded")  # a copy of someone else's words: never the actor's own

_FACETS = """
    SELECT f.node_id, f.name, f.strength, f.value_norm FROM perception.facet f
    JOIN perception.node n ON n.id = f.node_id
    WHERE n.class = 'entity' AND f.strength = ANY(%s) AND upper_inf(f.sys) AND f.value_norm <> ''
    ORDER BY f.node_id, f.name, f.value_norm
"""
_NAMED = """
    SELECT DISTINCT n.canonical_id FROM perception.facet f JOIN perception.node n ON n.id = f.node_id
    WHERE n.class = 'entity' AND f.strength = 'name' AND upper_inf(f.sys) AND f.value_norm = %s
"""
_PARTY = """
    SELECT DISTINCT n.canonical_id FROM perception.node n
    JOIN perception.support s ON s.target_kind = 'node' AND s.target_id = n.id AND s.added_by = 'code'
    JOIN perception.observation o ON o.id = s.observation_id
    WHERE n.class = 'entity' AND n.type = ANY(%s) AND o.source = %s
"""


@dataclass(frozen=True)
class Mention:
    node: UUID
    segment: bytes
    route: str  # stated | author
    facet: str  # the facet name a `stated` mention states; "" for `author`
    as_read: bool


def _words(r: Resolved) -> str | None:
    """The characters a resolved span states (as `tools.run` copies them), or None."""
    if r.text is not None:
        return r.text
    if isinstance(r.value, str):
        return r.value
    if isinstance(r.value, Mapping) and r.fidelity == "decoded":
        decoded = cast(Mapping[str, Any], r.value)
        if isinstance(decoded.get("value"), str) and decoded.get("check") == "ok":
            return decoded["value"]
    return None


def readings(
    observation: Mapping[str, Any],
    local: str,
    *,
    load_blob: BlobLoader | None = None,
    image_size: ImageSize | None = None,
) -> list[tuple[str, bool]]:
    """(the words, whether they are a reading) of one segment: the segment itself, and each of its
    descriptions. Spans that resolve to no words (a region, a time span with no description) give none."""
    names = [d["id"] for d in observation["data"].get("descriptions", ()) if d.get("segment") == local]
    pointers: list[dict[str, Any]] = [{"segment": local}] + [
        {"segment": local, "description": d} for d in names
    ]
    out: list[tuple[str, bool]] = []
    for pointer in pointers:
        found = resolve(observation, pointer, load_blob=load_blob, image_size=image_size)
        if isinstance(found, Refusal):
            continue
        words = _words(found)
        if words:
            read = found.as_read or found.partial or found.fidelity == READING
            out.append((words, read))
    return out


def found_in(
    texts: Sequence[tuple[str, bool]], facets: Sequence[tuple[UUID, str, str, str]]
) -> dict[UUID, tuple[str, str, bool]]:
    """Pure: node -> (facet name, strength, as_read) for each entity whose value stands whole in one of the
    texts; a mention in source text wins over one in a reading, then the first facet in order."""
    normalized = [(normalize(t), read) for t, read in texts]
    out: dict[UUID, tuple[str, str, bool]] = {}
    for node, name, strength, value in facets:
        for text, read in normalized:
            if not contains_whole(text, value):
                continue
            held = out.get(node)
            if held is None or (held[2] and not read):
                out[node] = (name, strength, read)
    return out


def _one(rows: Iterable[Sequence[Any]]) -> UUID | None:
    clusters = [r[0] for r in rows]
    return clusters[0] if len(clusters) == 1 else None


def actor_of(conn: psycopg.Connection, obs_id: bytes, parties: Iterable[tuple[str, str]] = ()) -> UUID | None:
    """The canonical node of the observation's actor, when the store knows it by structure (the module
    docstring's `author` route), else None."""
    row = conn.execute(
        "SELECT sense, source, actor_role, actor_name, trust FROM perception.observation WHERE id = %s",
        (obs_id,),
    ).fetchone()
    if row is None:
        return None
    sense, source, role, name, trust = row
    if role == OWNER:
        if trust != "owner_proven":
            return None
        users = user_nodes(conn)
        if not users:
            return None
        canon = conn.execute(
            "SELECT DISTINCT canonical_id FROM perception.node WHERE id = ANY(%s)", (users,)
        ).fetchall()
        return _one(canon)
    if trust == "lookalike":
        return None
    types = sorted(t for s, t in parties if s == sense)
    if types:
        return _one(conn.execute(_PARTY, (types, source)).fetchall())
    if not name or not normalize(name):
        return None
    return _one(conn.execute(_NAMED, (normalize(name),)).fetchall())


def link(
    conn: psycopg.Connection,
    observation: Mapping[str, Any],
    *,
    parties: Iterable[tuple[str, str]] = (),
    load_blob: BlobLoader | None = None,
    image_size: ImageSize | None = None,
    op: Op | None = None,
) -> list[Mention]:
    """Tie the observation's segments to the known entities they mention (see the module docstring);
    returns the rows written. Runs inside the caller's transaction."""
    op = op or Op("code", agent=AGENT)
    obs_id = bytes.fromhex(observation["id"].removeprefix("sha256:"))
    stored = {
        bytes(r[0]): (bool(r[1]), r[2], r[3])
        for r in conn.execute(
            "SELECT g.id, g.instruction, g.author, g.origin FROM perception.segment g "
            "WHERE g.observation_id = %s",
            (obs_id,),
        ).fetchall()
    }
    if not stored:
        return []
    facets = [(r[0], r[1], r[2], r[3]) for r in conn.execute(_FACETS, (list(STRENGTHS),)).fetchall()]
    role = conn.execute("SELECT actor_role FROM perception.observation WHERE id = %s", (obs_id,)).fetchone()
    actor = actor_of(conn, obs_id, parties)
    out: list[Mention] = []
    for seg in observation["data"]["segments"]:
        sid = bytes.fromhex(segment_id(observation["id"], seg["part"], seg["selector"]))
        if sid not in stored or stored[sid][0]:  # not stored (a dropped part), or an instruction
            continue
        found: dict[UUID, tuple[str, str, str, bool]] = {}
        if facets:
            texts = readings(observation, seg["id"], load_blob=load_blob, image_size=image_size)
            found = {n: ("stated", f, s, r) for n, (f, s, r) in found_in(texts, facets).items()}
        _, author, origin = stored[sid]
        if actor is not None and role is not None and author == role[0] and origin not in RESTATED:
            found.setdefault(actor, ("author", "", "", False))
        for node, (route, name, strength, read) in sorted(found.items(), key=lambda x: str(x[0])):
            row = conn.execute(
                "INSERT INTO perception.mention (node_id, segment_id, observation_id, route, facet, as_read, "
                "op_id) VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING 1",
                (node, sid, obs_id, route, name, read, op.op_id),
            ).fetchone()
            if row is None:
                continue
            codes = [route, *([strength] if strength else []), *(["as_read"] if read else [])]
            conn.execute(
                "INSERT INTO perception.change_log (op_id, actor, agent, op, target_kind, target_id, codes) "
                "VALUES (%s, 'code', %s, %s, 'node', %s, %s)",
                (op.op_id, op.agent, OP, node, codes),
            )
            out.append(Mention(node, sid, route, name, read))
    return out


__all__ = ["AGENT", "OP", "ROUTES", "STRENGTHS", "Mention", "actor_of", "found_in", "link", "readings"]
