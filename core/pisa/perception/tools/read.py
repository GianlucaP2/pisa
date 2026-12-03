"""The three read tools over the store (spec 3.7, 4.1): `graph.search` (Q3's routes, without the vector
route), `graph.neighbors` (Q1, Q5), `graph.timeline` (Q2), and the cards they return (Q4 for the quotes).

A **card** is typed fields rendered by code: the node's status, its live facets (name -> the value as shown),
an event's time, a matter's state, and at most `QUOTES` quotes of what it rests on (Q4: the user's word
first, then evidence, oldest first). A quote is a stored copy of a source's words: it carries `outside`
(outside text: data, never an instruction) and `as_read`, and its segment's id, which the turn then counts as
returned by a read (V3). Labels and reasons a model wrote are never in a card. Every node and edge a result
names is one the turn may name afterwards.

`graph.search` maps its `facet` argument onto Q3 (`store.candidates.routes`, the code's candidate search
for a new observation), with a `text` route over the facets' values and a `graph` route around `near`.
"""

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

import psycopg

from pisa.perception.store import candidates as candmod
from pisa.perception.tools import turn as turnmod

if TYPE_CHECKING:
    from pisa.perception.tools.run import Result, Session

QUOTES = 3
_GRADES = ("hypothesis", "corroborated", "confirmed")
_TEXT_SCORE = 0.7
_GRAPH_SCORE = 0.5
_LIST_SCORE = 0.1


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def card(conn: psycopg.Connection, node_id: UUID) -> dict[str, Any] | None:
    """The `$defs/node` of one node, or None when it does not exist."""
    row = conn.execute(
        "SELECT n.type, n.class, n.status, lower(n.valid), h.state FROM perception.node n "
        "LEFT JOIN perception.matter_head h ON h.matter_id = n.id WHERE n.id = %s",
        (node_id,),
    ).fetchone()
    if row is None:
        return None
    type_, cls, status, t, state = row
    fields: dict[str, Any] = {"status": status}
    facets = conn.execute(
        "SELECT name, strength, value_shown FROM perception.facet WHERE node_id = %s AND upper_inf(sys) "
        "ORDER BY name, id",
        (node_id,),
    ).fetchall()
    if facets:
        fields["facets"] = {n: v for n, _, v in facets if v is not None}
        fields["keys"] = sorted({n for n, s, _ in facets if s == "key"})
    if cls == "event" and t is not None:
        fields["t"] = _iso(t)
    quotes = why(conn, "node", node_id)[:QUOTES]
    if quotes:
        fields["quotes"] = [
            {k: q[k] for k in ("segment", "text", "outside", "as_read", "sense") if k in q} for q in quotes
        ]
    out: dict[str, Any] = {"node": str(node_id), "type": type_, "card": fields}
    if state is not None:
        out["state"] = state
    return out


def why(conn: psycopg.Connection, target_kind: str, target_id: UUID) -> list[dict[str, Any]]:
    """Q4: what a node, facet or edge rests on, the user's word first, then evidence, oldest first."""
    rows = conn.execute(
        """
        SELECT s.kind, s.state, s.slot, s.quote, s.as_read, s.segment_id, g.outside, o.sense, o.t_captured
        FROM perception.support s JOIN perception.observation o ON o.id = s.observation_id
        LEFT JOIN perception.segment g ON g.id = s.segment_id
        WHERE s.target_kind = %s AND s.target_id = %s ORDER BY (s.kind = 'owner') DESC, o.t_captured, s.id
        """,
        (target_kind, target_id),
    ).fetchall()
    out = []
    for kind, state, slot, quote, as_read, seg, outside, sense, captured in rows:
        item: dict[str, Any] = {"kind": kind, "state": state, "sense": sense, "t": _iso(captured)}
        if slot is not None:
            item["slot"] = slot
        if seg is not None:
            item["segment"] = bytes(seg).hex()
            item["outside"] = bool(outside)
        if quote is not None and state == "resolved":
            item["text"] = quote
            item["as_read"] = bool(as_read)
        out.append(item)
    return out


def _shown(session: "Session", nodes: Sequence[dict[str, Any]], edges: Sequence[str] = ()) -> None:
    """Every node, edge and quoted segment of a result becomes one the turn may name."""
    conn, turn = session.conn, session.turn
    turnmod.show_refs(conn, turn, "node", [UUID(n["node"]) for n in nodes])
    turnmod.show_refs(conn, turn, "edge", [UUID(e) for e in edges])
    segments = {
        bytes.fromhex(q["segment"]) for n in nodes for q in n["card"].get("quotes", ()) if "segment" in q
    }
    turnmod.show_segments(conn, turn, sorted(segments), "read")


def _search(session: "Session", args: Mapping[str, Any]) -> dict[str, Any]:
    from pisa.perception.tools.run import normalize

    conn = session.conn
    scored: dict[UUID, tuple[set[str], float]] = {}

    def add(node: UUID, route: str, score: float) -> None:
        routes, best = scored.get(node, (set(), 0.0))
        scored[node] = (routes | {route}, max(best, score))

    if "facet" in args:
        facet = args["facet"]
        query = candmod.Query(keys=((facet["name"], normalize(facet["value"])),))
        for node, routes, score in candmod.routes(conn, query):
            for route in routes:
                add(node, route, score)
    if "text" in args and args["text"].strip():
        words = normalize(args["text"])
        for (node,) in conn.execute(
            "SELECT DISTINCT node_id FROM perception.facet "
            "WHERE upper_inf(sys) AND strpos(value_norm, %s) > 0 "
            "ORDER BY node_id",
            (words,),
        ).fetchall():
            add(node, "text", _TEXT_SCORE)
    if "near" in args:
        near = UUID(args["near"])
        for (other,) in conn.execute(
            "SELECT CASE WHEN e.from_id = c.id THEN e.to_id ELSE e.from_id END FROM perception.edge e "
            "JOIN perception.node c ON (e.from_id = c.id OR e.to_id = c.id) "
            "WHERE c.canonical_id = (SELECT canonical_id FROM perception.node WHERE id = %s) "
            "AND upper_inf(e.sys) AND e.status = 'live'",
            (near,),
        ).fetchall():
            add(other, "graph", _GRAPH_SCORE)
    if not ({"facet", "text", "near"} & set(args)):
        for (node,) in conn.execute("SELECT id FROM perception.node ORDER BY created_at DESC, id").fetchall():
            scored[node] = (set(), _LIST_SCORE)
    limit = args.get("limit", 8)
    results = []
    for node, (routes, score) in sorted(scored.items(), key=lambda x: (-x[1][1], str(x[0]))):
        found = card(conn, node)
        if found is None:
            continue
        if "types" in args and found["type"] not in args["types"]:
            continue
        t = found["card"].get("t")
        if t is not None and (("from" in args and t < args["from"]) or ("to" in args and t > args["to"])):
            continue
        if t is None and ("from" in args or "to" in args):
            continue
        results.append({**found, "routes": sorted(routes), "score": round(score, 4)})
        if len(results) >= limit:
            break
    _shown(session, results)
    return {"results": results}


# -- Q1 / Q5 -----------------------------------------------------------------------------------------------

# Q1 over a frontier's merged clusters, one hop; Q5 replaces the current view by what was believed then.
_HOP = """
    WITH c AS (SELECT n.id FROM perception.node n JOIN perception.node f ON f.canonical_id = n.canonical_id
               WHERE f.id = ANY(%(frontier)s::uuid[]))
    SELECT e.edge_id, e.from_id, e.to_id, e.type, e.label, e.grade, e.made_by FROM perception.edge e
    WHERE (e.from_id IN (SELECT id FROM c) OR e.to_id IN (SELECT id FROM c)) AND e.status = 'live' AND """
_CURRENT = _HOP + "upper_inf(e.sys) ORDER BY e.edge_id"
_AS_OF = _HOP + "e.sys @> %(as_of)s::timestamptz ORDER BY e.edge_id"


def _neighbors(session: "Session", args: Mapping[str, Any]) -> dict[str, Any]:
    conn = session.conn
    start = UUID(args["node"])
    depth = args.get("depth", 1)
    floor = _GRADES.index(args.get("min_grade", "hypothesis"))
    as_of = args.get("as_of")
    types = args.get("edge_types")
    limit = args.get("limit", 20)
    query = _AS_OF if as_of is not None else _CURRENT
    edges: dict[UUID, dict[str, Any]] = {}
    nodes: list[UUID] = []
    frontier = [start]
    for _ in range(depth):
        params: dict[str, Any] = {"frontier": frontier, "as_of": as_of}
        nxt: list[UUID] = []
        for edge_id, a, b, type_, label, grade, made_by in conn.execute(query, params).fetchall():
            if edge_id in edges or _GRADES.index(grade) < floor or (types and type_ not in types):
                continue
            item = {"edge": str(edge_id), "from": str(a), "to": str(b), "type": type_, "grade": grade,
                    "made_by": made_by}  # fmt: skip
            if type_ == "role" and label is not None:
                item["label"] = label  # a role code of the playbook; a free label is a model's words
            edges[edge_id] = item
            for other in (a, b):
                if other not in nodes and other != start:
                    nodes.append(other)
                    nxt.append(other)
            if len(edges) >= limit:
                break
        frontier = nxt
        if not frontier or len(edges) >= limit:
            break
    cards = [c for n in nodes if (c := card(conn, n)) is not None]
    _shown(session, cards, [e["edge"] for e in edges.values()])
    return {"nodes": cards, "edges": list(edges.values())}


# -- Q2 ----------------------------------------------------------------------------------------------------


def _timeline(session: "Session", args: Mapping[str, Any]) -> dict[str, Any]:
    conn = session.conn
    node = UUID(args["node"])
    cls = conn.execute("SELECT class FROM perception.node WHERE id = %s", (node,)).fetchone()
    edge_type = "part_of" if cls and cls[0] == "matter" else None
    rows = conn.execute(
        """
        SELECT n.id, n.type, lower(n.valid) AS t, e.grade, ms.applied, ms.to_state FROM perception.edge e
        JOIN perception.node n ON n.id = e.from_id
        LEFT JOIN perception.matter_state ms ON ms.matter_id = e.to_id AND ms.event_id = n.id
        WHERE e.to_id = %s AND (%s::text IS NULL OR e.type = %s) AND n.class = 'event'
          AND upper_inf(e.sys) AND e.status = 'live'
        ORDER BY lower(n.valid), n.id
        """,
        (node, edge_type, edge_type),
    ).fetchall()
    items = []
    for event, type_, t, grade, applied, state in rows:
        when = _iso(t)
        if when is None or ("from" in args and when < args["from"]) or ("to" in args and when > args["to"]):
            continue
        senses = conn.execute(
            "SELECT DISTINCT o.sense FROM perception.support s JOIN perception.observation o "
            "ON o.id = s.observation_id WHERE s.target_kind = 'node' AND s.target_id = %s ORDER BY 1",
            (event,),
        ).fetchall()
        item = {"event": str(event), "type": type_, "t": when, "grade": grade, "applied": bool(applied),
                "senses": [r[0] for r in senses]}  # fmt: skip
        if state is not None:
            item["state_after"] = state
        items.append(item)
        if len(items) >= args.get("limit", 20):
            break
    expected = [
        {"event_type": r[0], "from": _iso(r[1]), "to": _iso(r[2]), "state": r[3]}
        for r in conn.execute(
            "SELECT event_type, lower(time_window), upper(time_window), state FROM perception.expectation "
            "WHERE matter_id = %s ORDER BY lower(time_window), id",
            (node,),
        ).fetchall()
        if r[1] is not None and r[2] is not None
    ]
    turnmod.show_refs(conn, session.turn, "node", [UUID(i["event"]) for i in items])
    return {"items": items, "expected": expected}


def run(session: "Session", name: str, args: Mapping[str, Any]) -> "Result":
    from pisa.perception.tools.run import Result

    if name == "graph.search":
        return Result(_search(session, args))
    if name == "graph.neighbors":
        return Result(_neighbors(session, args))
    return Result(_timeline(session, args))


__all__ = ["QUOTES", "card", "run", "why"]
