"""The perception export (contract 2.10; GDPR Art. 20): what the second reading worked out, as data the owner
can keep. `read(conn)` is `PerceptionExport` as a plain document, for the signed `POST /v1/data/export`
(contract 2.15) and `pisa data export perception`.

What it holds: the matters with their steps, who plays what, and the entities with their facets: ids, kinds,
states, dates and facet values (`value_norm`). What it never holds: a word of a mail, a snippet, a quote, an
attachment, a reading, a model output, `value_shown`, an edge's reason or label (a role code is the only label
read). A step's sources are the observations it rests on: their id, their capture time and their `sense`.

**Only the current state** (the live version of every facet and edge, `upper_inf(sys)`): the store keeps older
versions for its own audit, and they are not what the graph says now. Merged entities are folded into their
canonical one, and retired nodes are left out. An item the eraser removed has no row left, so it is not here.

**Order is fixed**: matters by `opened_at`, then id; a matter's steps in the replay's order
(`matter_state.seq`), then by time and id; sources oldest capture first, then id; parties by role, then
entity; entities by type, then id; facets by name, value, strength. Two reads of one store are the same
document (apart from `generated_at`).
"""

from datetime import datetime
from typing import Any
from uuid import UUID

import psycopg

# a step whose `relation` attribute says it only repeats or replaces another is that edge; any other is a
# step of the matter (`part_of`, the one edge the replay reads)
TIED = ("restates", "replaces")

_MATTERS = """
    SELECT n.id, n.type, n.created_at, h.state, h.status
    FROM perception.node n JOIN perception.matter_head h ON h.matter_id = n.id
    WHERE n.class = 'matter' AND n.canonical_id = n.id AND n.status <> 'retired'
    ORDER BY n.created_at, n.id
"""
_EVENTS = """
    SELECT e.to_id, e.edge_id, n.id, n.type, n.attrs->>'relation', n.made_by,
           coalesce(lower(n.valid), min(s.t_event), n.created_at), min(s.seq),
           coalesce(bool_or(s.applied), false)
    FROM perception.edge e
    JOIN perception.node n ON n.id = e.from_id AND n.class = 'event' AND n.status <> 'retired'
    LEFT JOIN perception.matter_state s ON s.matter_id = e.to_id AND s.event_id = n.id
    WHERE e.type = 'part_of' AND e.status = 'live' AND upper_inf(e.sys)
    GROUP BY e.to_id, e.edge_id, n.id
"""
_SOURCES = """
    SELECT DISTINCT e.edge_id, o.id, o.t_captured, o.sense
    FROM perception.edge e
    JOIN perception.support s ON (s.target_kind = 'edge' AND s.target_id = e.edge_id)
                              OR (s.target_kind = 'node' AND s.target_id = e.from_id)
    JOIN perception.observation o ON o.id = s.observation_id
    WHERE e.type = 'part_of' AND e.status = 'live' AND upper_inf(e.sys)
"""
_PARTIES = """
    SELECT DISTINCT r.from_id, r.label, b.canonical_id
    FROM perception.edge r JOIN perception.node b ON b.id = r.to_id
    WHERE r.type = 'role' AND r.status = 'live' AND upper_inf(r.sys) AND b.status <> 'retired'
"""
_ENTITIES = """
    SELECT n.id, n.type FROM perception.node n
    WHERE n.class = 'entity' AND n.canonical_id = n.id AND n.status <> 'retired'
    ORDER BY n.type, n.id
"""
_FACETS = """
    SELECT DISTINCT m.canonical_id, f.name, f.value_norm, f.strength
    FROM perception.facet f JOIN perception.node m ON m.id = f.node_id
    WHERE upper_inf(f.sys) AND m.status <> 'retired'
"""


def _kind(type_: str) -> str:
    """The catalog's kind of a typed node: `matter.purchase` is `purchase`, `event.shipped` is `shipped`."""
    return type_.split(".", 1)[1] if "." in type_ else type_


def _iso(at: datetime) -> str:
    return at.isoformat()


async def read(conn: psycopg.AsyncConnection[Any]) -> dict[str, Any]:
    """The export's matters and entities from the store's current state; empty when the store is not there."""
    probe = await (await conn.execute("SELECT to_regclass('perception.node')")).fetchone()
    if probe is None or probe[0] is None:
        return {"matters": [], "entities": []}
    async with conn.transaction():
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")  # one moment
        matters = await (await conn.execute(_MATTERS)).fetchall()  # type: ignore[arg-type]
        events = await (await conn.execute(_EVENTS)).fetchall()  # type: ignore[arg-type]
        sources = await (await conn.execute(_SOURCES)).fetchall()  # type: ignore[arg-type]
        parties = await (await conn.execute(_PARTIES)).fetchall()  # type: ignore[arg-type]
        entities = await (await conn.execute(_ENTITIES)).fetchall()  # type: ignore[arg-type]
        facets = await (await conn.execute(_FACETS)).fetchall()  # type: ignore[arg-type]
    seen: dict[UUID, list[tuple[datetime, bytes, str]]] = {}
    for edge, obs, captured, sense in sources:
        seen.setdefault(edge, []).append((captured, bytes(obs), sense))
    steps: dict[UUID, list[tuple[Any, ...]]] = {}
    for matter, edge, node, type_, relation, by, at, seq, applied in events:
        steps.setdefault(matter, []).append(
            (seq is None, seq or 0, at, str(node), edge, type_, relation, by, applied)
        )
    roles: dict[UUID, set[tuple[str, UUID]]] = {}
    for matter, label, entity in parties:
        roles.setdefault(matter, set()).add((label or "", entity))
    out_matters = []
    for mid, mtype, created, state, status in matters:
        mine = sorted(steps.get(mid, []), key=lambda s: s[:4])
        out_events = [
            {
                "id": s[3],
                "kind": _kind(s[5]),
                "relation": s[6] if s[6] in TIED else "part_of",
                "at": _iso(s[2]),
                "by": s[7],
                "sources": [
                    {"observation_id": o.hex(), "captured_at": _iso(c), "source": sense}
                    for c, o, sense in sorted(seen.get(s[4], []), key=lambda x: (x[0], x[1]))
                ],
            }
            for s in mine
        ]
        closing = [s[2] for s in mine if s[8]] or [s[2] for s in mine]
        out_matters.append(
            {
                "id": str(mid),
                "kind": _kind(mtype),
                "state": state,
                "opened_at": _iso(created),
                "closed_at": _iso(max(closing)) if status in ("closed", "archived") and closing else None,
                "events": out_events,
                "parties": [
                    {"role": role, "entity_id": str(entity)}
                    for role, entity in sorted(roles.get(mid, ()), key=lambda r: (r[0], str(r[1])))
                ],
            }
        )
    held: dict[UUID, set[tuple[str, str, str]]] = {}
    for entity, name, value, strength in facets:
        held.setdefault(entity, set()).add((name, value, strength))
    out_entities = [
        {
            "id": str(eid),
            "type": etype,
            "facets": [{"name": n, "value": v, "strength": s} for n, v, s in sorted(held.get(eid, ()))],
        }
        for eid, etype in entities
    ]
    return {"matters": out_matters, "entities": out_entities}
