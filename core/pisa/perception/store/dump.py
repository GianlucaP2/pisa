"""A canonical dump of the perception store: the rows of every table and view, in a form two stores can be
compared by.

`dump(conn)` maps each relation of the schema `perception` (tables and views, but not `schema_migrations`) to
the sorted list of its rows, each the canonical JSON of the row with its volatile columns removed, in UTC.
**Volatile** columns are the ones whose value says when or by which random draw a row was written, never what
the store holds: the server's clocks (`t_ingested`, `stored_at`, `created_at`, `added_at`, `replayed_at`, a
version's `sys`), when the store first knew of an expectation (`known_at`: like `t_ingested`, it says when a
row came, never what it holds), the transaction that wrote a version (`tx`), sequence values
(`change_log.seq`), random operation ids (`op_id`), a tool turn's random id and what names it, and the
per-blob keys and their ids (random by design: a key that could be derived again would make erasure
pointless).
`change_log` rows of refusals (`ingest_refused`) are counted once each: a refused observation writes a row per
arrival and has no id to tell its arrivals apart, so their number says how often it came, not what is stored.

`digest(d)` is the sha-256 of the whole dump. Two stores that hold the same observations, however they
arrived, have the same digest.

`world(conn)` is the same dump of what the store believes now, without its history: the current version of
each facet, the current version of each live edge, and only the supports of a node, a current facet or a
live edge; version numbers are left out, and so are the records of how the store got there (the journal,
the tool turns, the question candidates, the surprises). Two stores whose beliefs are equal have equal
worlds, whatever proposals, merges and splits came between: a split after a merge restores the earlier world
byte for byte (stage 0's identity bar).
"""

import hashlib
from typing import Any, LiteralString

import psycopg
from psycopg import sql

from pisa.perception.observation import canonical

VOLATILE: dict[str, tuple[str, ...]] = {
    "observation": ("t_ingested",),
    "blob": ("stored_at", "key_id"),
    "blob_key": ("id", "wrapped_key"),
    "description": ("created_at",),
    "node": ("created_at", "op_id"),
    "facet": ("sys", "op_id", "tx"),
    "edge": ("sys", "op_id", "tx"),
    "support": ("added_at", "op_id"),
    "matter_head": ("replayed_at",),
    "question": ("created_at",),
    "change_log": ("seq", "at", "op_id"),
    "turn": ("id", "started_at"),
    "turn_segment": ("turn_id",),
    "turn_ref": ("turn_id", "ref"),
    "binding": ("decided_at",),
    "mention": ("added_at", "op_id"),
    "surprise": ("id", "detected_at", "cleared_at", "op_id"),
    "expectation": ("known_at",),
}
COLLAPSED_OPS = ("ingest_refused",)

Dump = dict[str, list[str]]


def _relations(conn: psycopg.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'perception' AND c.relkind IN ('r', 'v') AND c.relname <> 'schema_migrations' "
        "ORDER BY c.relname"
    ).fetchall()
    return [str(r[0]) for r in rows]


def dump(conn: psycopg.Connection) -> Dump:
    out: Dump = {}
    with conn.transaction():
        conn.execute("SET LOCAL TimeZone = 'UTC'")
        for name in _relations(conn):
            query = sql.SQL("SELECT to_jsonb(t) - {}::text[] FROM perception.{} t").format(
                sql.Literal(list(VOLATILE.get(name, ()))), sql.Identifier(name)
            )
            rows: list[Any] = [r[0] for r in conn.execute(query).fetchall()]
            lines = [canonical(r) for r in rows]
            if name == "change_log":
                collapsed = {line for r, line in zip(rows, lines, strict=True) if r["op"] in COLLAPSED_OPS}
                lines = [line for r, line in zip(rows, lines, strict=True) if r["op"] not in COLLAPSED_OPS]
                lines += collapsed
            out[name] = sorted(lines)
    return out


# The relations that record how the store got where it is, not what it believes.
PROCESS = ("change_log", "turn", "turn_segment", "turn_ref", "question", "surprise")
WORLD_ROWS: dict[str, LiteralString] = {
    "facet": "upper_inf(t.sys)",
    "edge": "upper_inf(t.sys) AND t.status = 'live'",
    "support": (
        "t.target_kind = 'node' OR (t.target_kind = 'facet' AND EXISTS (SELECT 1 FROM perception.facet f "
        "WHERE f.id = t.target_id AND upper_inf(f.sys))) OR (t.target_kind = 'edge' AND EXISTS (SELECT 1 "
        "FROM perception.edge e WHERE e.edge_id = t.target_id AND upper_inf(e.sys) AND e.status = 'live'))"
    ),
}
WORLD_VOLATILE: dict[str, tuple[str, ...]] = {"facet": ("ver",), "edge": ("ver",)}


def world(conn: psycopg.Connection) -> Dump:
    out: Dump = {}
    with conn.transaction():
        conn.execute("SET LOCAL TimeZone = 'UTC'")
        for name in _relations(conn):
            if name in PROCESS:
                continue
            drop = [*VOLATILE.get(name, ()), *WORLD_VOLATILE.get(name, ())]
            query = sql.SQL("SELECT to_jsonb(t) - {}::text[] FROM perception.{} t").format(
                sql.Literal(drop), sql.Identifier(name)
            )
            if name in WORLD_ROWS:
                query = query + sql.SQL(" WHERE ") + sql.SQL(WORLD_ROWS[name])
            out[name] = sorted(canonical(r[0]) for r in conn.execute(query).fetchall())
    return out


def digest(d: Dump) -> str:
    return hashlib.sha256(canonical(d).encode("utf-8")).hexdigest()
