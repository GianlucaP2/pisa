"""The eraser (spec 3.3, design 4.1): the one way an observation, and what rests on it alone, leaves the
store.

Every sense goes through it: a mail, a calendar row, a chat turn, and the user's own answers and corrections
(whose erasure also undoes their effect). Nothing else deletes an observation: retention's purge
(`store.expire`) and the erase families call it.

**One batch** (at most `BATCH` observations, one transaction, so a failure leaves the store as it was):

1. collect the targets: every node, facet and edge a support of these observations (or the partner end of one)
   rests on, the nodes at the ends of those edges, the matters they belong to or are bound in, the blobs of
   their parts, the questions their answers settled;
2. `SET LOCAL perception.erasing = on` and delete the observations: parts, segments, descriptions, supports,
   mentions, bindings, priming, cached model outputs, absences and surprises go with them (ON DELETE
   CASCADE; an overdue's expectation is rebuilt by step 5);
3. a blob no part names any more: its row and key are deleted in this transaction (the file and every copy of
   it become unreadable) and the file's removal is queued in `blob_unlink`; the caller drains the queue after
   the commit (`BlobStore.drain_pending`; `sweep` does);
4. regrade each target (a facet or edge with no support left is deleted, an edge left with none that counts is
   closed `expired_unconfirmed`, a node with no support and no live edge is deleted with its facets and edges;
   a node's status is read again from the owner's verdicts);
5. the touched matters are replayed (their state, expectations and overdue alarms are rebuilt), an erased
   answer's questions are reset, a question about what no longer exists is deleted (an answered one keeps its
   codes), an overdue alarm whose expectation is gone is deleted;
6. one `change_log` row: the count of rows per table, never an id of content or any text;
7. **the reachability test**, in the same transaction: no bytea column of any table holds an erased
   observation's id or one of its segments' ids, no support, question or cache names what was deleted, and the
   read tools (`why`, `card`) return nothing for it. Anything left aborts the erase (`Unreachable`) and the
   transaction takes it all back.

Counts are the rows each table lost in the batch, cascades and regrades included, read from the transaction's
own statistics (`pg_stat_xact_user_tables`); the replay's caches (matter state, head, expectations) are
rebuilt, not erased, and are not counted. The same code answers the preview: `count` runs the erase and
rolls it back.

**Idempotent and resumable.** An id that is not there is nothing. `sweep` selects what still qualifies
(`select`) and erases it batch by batch; the selection never returns what is gone, so a sweep that stopped
and runs again does the rest and counts each row once. `inside` runs inside each batch's transaction with its
counts (the erase job writes its progress there: both commit or neither).

**Everything up to now** (`erase_all`, the family `perception` without an age) also empties the journal,
which a by-age erase never touches (it holds ids, codes and hashes, no text), and whatever is left once no
observation is: the derived rows that rested on nothing else.

Nothing here logs; the journal holds counts.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, LiteralString
from uuid import UUID, uuid4

import psycopg
from psycopg import sql

from pisa.catalog.graph import GraphTypes
from pisa.perception.store import graph, replay
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.grade import Corroboration
from pisa.perception.store.graph import Op, Target

BATCH = 100
AGENT = "perception.erase"
# the replay's caches are rebuilt by an erase, not erased: their churn is not a count
UNCOUNTED = frozenset({"matter_state", "matter_head", "expectation", "change_log", "blob_unlink"})
# tables that exist only when a later migration of the live loop has been applied: their rows of an erased
# mail go with it, and a store without them has nothing to clear
OPTIONAL_INTAKE: LiteralString = "perception.intake"
OPTIONAL_LIVE: LiteralString = "perception.live"


class EraseError(RuntimeError):
    """An erase that cannot finish as asked; the message is a code."""


class Unreachable(EraseError):
    """The reachability test failed: something still reaches an erased observation (the transaction was
    rolled back)."""


@dataclass(frozen=True)
class Erased:
    observations: int
    rows: Mapping[str, int] = field(default_factory=dict)  # per table, children and regrades included
    matters: tuple[UUID, ...] = ()
    questions: tuple[UUID, ...] = ()  # the answered ones an erased answer reset

    def __add__(self, other: "Erased") -> "Erased":
        rows = dict(self.rows)
        for table, n in other.rows.items():
            rows[table] = rows.get(table, 0) + n
        return Erased(
            self.observations + other.observations,
            rows,
            tuple(dict.fromkeys((*self.matters, *other.matters))),
            tuple(dict.fromkeys((*self.questions, *other.questions))),
        )


NOTHING = Erased(0)


# -- what qualifies ------------------------------------------------------------------------------------------


def _where(
    senses: Sequence[str] | None, channel: str | None, before: datetime | None
) -> tuple[sql.Composable, list[Any]]:
    clauses: list[sql.Composable] = []
    params: list[Any] = []
    if senses is not None:
        clauses.append(sql.SQL("sense = ANY(%s)"))
        params.append(list(senses))
    if channel is not None:
        clauses.append(sql.SQL("channel = %s"))
        params.append(channel)
    if before is not None:
        clauses.append(sql.SQL("t_captured < %s"))
        params.append(before)
    where = sql.SQL(" WHERE ") + sql.SQL(" AND ").join(clauses) if clauses else sql.SQL("")
    return where, params


def select(
    conn: psycopg.Connection,
    *,
    senses: Sequence[str] | None,
    channel: str | None,
    before: datetime | None,
    limit: int,
) -> list[bytes]:
    """The ids of the observations that qualify (the sense is one of `senses`, none: any; the channel;
    captured before `before`), oldest first, at most `limit`. What is erased is not there to be selected
    again."""
    where, params = _where(senses, channel, before)
    rows = conn.execute(
        sql.SQL("SELECT id FROM perception.observation{} ORDER BY t_captured, id LIMIT %s").format(where),
        (*params, limit),
    ).fetchall()
    return [bytes(r[0]) for r in rows]


# -- one batch -----------------------------------------------------------------------------------------------


def _stats(conn: psycopg.Connection) -> dict[str, int]:
    rows = conn.execute(
        "SELECT relname, n_tup_del FROM pg_stat_xact_user_tables WHERE schemaname = 'perception'"
    ).fetchall()
    return {str(r[0]): int(r[1]) for r in rows}


def _tuples(rows: Sequence[Sequence[Any]]) -> list[Any]:
    return [r[0] for r in rows]


def _erase_batch(
    conn: psycopg.Connection,
    ids: Sequence[bytes],
    *,
    types: GraphTypes,
    rule: Corroboration,
    blobs: BlobStore,
    inside: Callable[[Erased], None] | None,
) -> Erased:
    with conn.transaction():
        found = sorted(
            bytes(r[0])
            for r in conn.execute(
                "SELECT id FROM perception.observation WHERE id = ANY(%s) ORDER BY id FOR UPDATE",
                (list(ids),),
            ).fetchall()
        )
        if not found:
            return NOTHING
        base = _stats(conn)
        targets = conn.execute(
            "SELECT DISTINCT target_kind, target_id FROM perception.support "
            "WHERE observation_id = ANY(%(o)s) OR partner_observation = ANY(%(o)s)",
            {"o": found},
        ).fetchall()
        edges = sorted(t[1] for t in targets if t[0] == "edge")
        facets = sorted(t[1] for t in targets if t[0] == "facet")
        nodes = {t[1] for t in targets if t[0] == "node"}
        nodes |= set(
            _tuples(
                conn.execute(
                    "SELECT DISTINCT node_id FROM perception.facet WHERE id = ANY(%s)", (facets,)
                ).fetchall()
            )
        )
        ends = conn.execute(
            "SELECT DISTINCT from_id, to_id FROM perception.edge WHERE edge_id = ANY(%s)", (edges,)
        ).fetchall()
        for a, b in ends:
            nodes |= {a, b}
        matters = set(replay.matters_touched(conn, edges, sorted(nodes)))
        matters |= set(
            _tuples(
                conn.execute(
                    "SELECT DISTINCT matter_id FROM perception.binding WHERE observation_id = ANY(%s) "
                    "AND matter_id IS NOT NULL",
                    (found,),
                ).fetchall()
            )
        )
        absent_in = set(
            _tuples(
                conn.execute(
                    "SELECT DISTINCT matter_id FROM perception.absence WHERE observation_id = ANY(%s)",
                    (found,),
                ).fetchall()
            )
        )
        reset = _tuples(
            conn.execute(
                "SELECT id FROM perception.question WHERE answer_observation = ANY(%s) ORDER BY id", (found,)
            ).fetchall()
        )
        addresses = [
            bytes(r[0])
            for r in conn.execute(
                "SELECT DISTINCT blob_digest FROM perception.part WHERE observation_id = ANY(%s) "
                "AND blob_digest IS NOT NULL",
                (found,),
            ).fetchall()
        ]
        segments = [
            bytes(r[0])
            for r in conn.execute(
                "SELECT id FROM perception.segment WHERE observation_id = ANY(%s)", (found,)
            ).fetchall()
        ]
        owner_nodes = sorted(
            t[1]
            for t in conn.execute(
                "SELECT DISTINCT target_kind, target_id FROM perception.support "
                "WHERE observation_id = ANY(%s) AND kind = 'owner'",
                (found,),
            ).fetchall()
            if t[0] == "node"
        )

        conn.execute("SELECT set_config('perception.erasing', 'on', true)")
        conn.execute("DELETE FROM perception.observation WHERE id = ANY(%s)", (found,))
        conn.execute("SELECT set_config('perception.erasing', '', true)")
        for address in addresses:
            named = conn.execute(
                "SELECT 1 FROM perception.part WHERE blob_digest = %s LIMIT 1", (address,)
            ).fetchone()
            if named is None:
                blobs.destroy(conn, address)

        op = Op("code", tool=AGENT)
        for e in edges:
            graph.regrade(conn, Target("edge", e), op, corroboration=rule)
        for f in facets:
            graph.regrade(conn, Target("facet", f), op, corroboration=rule)
        for node in sorted(nodes):
            graph.regrade(conn, Target("node", node), op, corroboration=rule)
        for node in owner_nodes:  # an erased answer's verdict on a node: its status is read again
            if conn.execute("SELECT 1 FROM perception.node WHERE id = %s", (node,)).fetchone() is not None:
                graph.settle_node(conn, op, node)
        alive = sorted(
            m for m in matters if conn.execute("SELECT 1 FROM perception.node WHERE id = %s", (m,)).fetchone()
        )
        replay.run(conn, alive, types, ask=False)  # state only: an erase derives no new question (A1)
        for m in sorted(absent_in):  # the line as it was before the no
            if conn.execute("SELECT 1 FROM perception.node WHERE id = %s", (m,)).fetchone() is not None:
                replay.expect_again(conn, m, types)
        if reset:
            conn.execute(
                "UPDATE perception.question SET state = CASE WHEN released_at IS NULL THEN 'candidate' "
                "ELSE 'expired' END, reply = NULL, choice = NULL, answered_at = NULL, ask_window = NULL "
                "WHERE id = ANY(%s)",
                (reset,),
            )
        _drop_gone(conn)

        counts = {t: n for t, n in _delta(base, _stats(conn)).items() if t not in UNCOUNTED and n}
        counts.setdefault("observation", len(found))
        journal = [f"observations:{len(found)}", *(f"{t}:{n}" for t, n in sorted(counts.items()))]
        conn.execute(
            "INSERT INTO perception.change_log (op_id, actor, agent, op, codes) "
            "VALUES (%s, 'code', %s, 'erase', %s)",
            (uuid4(), AGENT, journal),
        )
        _assert_unreachable(conn, found, segments, edges, facets, sorted(nodes))
        out = Erased(len(found), counts, tuple(alive), tuple(reset))
        if inside is not None:
            inside(out)
        return out


def _delta(before: Mapping[str, int], after: Mapping[str, int]) -> dict[str, int]:
    return {t: n - before.get(t, 0) for t, n in after.items()}


def _intake_clear(conn: psycopg.Connection, senses: Sequence[str] | None, before: datetime | None) -> None:
    """The live loop's queue rows (migration 0022, when it is applied) of the mails erased: a row names the
    mail's source id, which is user data, so it goes with the mail, by the same sense and age. Safe to delete:
    the queue is filled by a high-water mark over the synced mail, never by "not in the queue"."""
    if conn.execute("SELECT to_regclass(%s)", (OPTIONAL_INTAKE,)).fetchone() == (None,):
        return
    clauses: list[sql.Composable] = []
    params: list[Any] = []
    if senses is not None:
        clauses.append(sql.SQL("sense = ANY(%s)"))
        params.append(list(senses))
    if before is not None:
        clauses.append(sql.SQL("sent_at < %s"))
        params.append(before)
    where = sql.SQL(" WHERE ") + sql.SQL(" AND ").join(clauses) if clauses else sql.SQL("")
    conn.execute(sql.SQL("DELETE FROM perception.intake{}").format(where), params)


def _drop_gone(conn: psycopg.Connection) -> None:
    """Derived rows that point at what no longer exists: a question about it (an answered one keeps its
    codes), an overdue alarm whose expectation is gone."""
    conn.execute(
        """
        DELETE FROM perception.question q WHERE q.state <> 'answered' AND EXISTS (
            SELECT 1 FROM jsonb_array_elements(q.about) a WHERE
                (a ->> 'kind' IN ('matter', 'node', 'standing') AND NOT EXISTS (
                    SELECT 1 FROM perception.node n WHERE n.id = (a ->> 'id')::uuid))
                OR (a ->> 'kind' = 'edge' AND NOT EXISTS (
                    SELECT 1 FROM perception.edge e WHERE e.edge_id = (a ->> 'id')::uuid))
                OR (a ->> 'kind' = 'surprise' AND NOT EXISTS (
                    SELECT 1 FROM perception.surprise s WHERE s.id = (a ->> 'id')::uuid)))
        """
    )
    conn.execute(
        "DELETE FROM perception.surprise s WHERE s.kind = 'overdue' AND NOT EXISTS "
        "(SELECT 1 FROM perception.expectation e WHERE e.id = s.expectation_id)"
    )


# -- the reachability test -----------------------------------------------------------------------------------


def _bytea_columns(conn: psycopg.Connection) -> list[tuple[str, str]]:
    rows = conn.execute(
        "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = 'perception' "
        "AND data_type = 'bytea' AND table_name <> ALL(%s) ORDER BY 1, 2",
        (["blob", "blob_key", "blob_unlink", "schema_migrations"],),
    ).fetchall()
    return [(str(t), str(c)) for t, c in rows]


def _assert_unreachable(
    conn: psycopg.Connection,
    observations: Sequence[bytes],
    segments: Sequence[bytes],
    edges: Sequence[UUID],
    facets: Sequence[UUID],
    nodes: Sequence[UUID],
) -> None:
    from pisa.perception.tools import read

    ids = [*observations, *segments]
    for table, column in _bytea_columns(conn):
        row = conn.execute(
            sql.SQL("SELECT 1 FROM perception.{} WHERE {} = ANY(%s) LIMIT 1").format(
                sql.Identifier(table), sql.Identifier(column)
            ),
            (ids,),
        ).fetchone()
        if row is not None:
            raise Unreachable(f"reachable:{table}.{column}")
    for kind, group, table, key in (
        ("edge", edges, "edge", "edge_id"),
        ("facet", facets, "facet", "id"),
        ("node", nodes, "node", "id"),
    ):
        gone = [
            g
            for g in group
            if conn.execute(
                sql.SQL("SELECT 1 FROM perception.{} WHERE {} = %s LIMIT 1").format(
                    sql.Identifier(table), sql.Identifier(key)
                ),
                (g,),
            ).fetchone()
            is None
        ]
        for g in gone:
            if read.why(conn, kind, g):
                raise Unreachable(f"reachable:why.{kind}")
            if kind == "node" and read.card(conn, g) is not None:
                raise Unreachable("reachable:card")
            if conn.execute(
                "SELECT 1 FROM perception.support WHERE target_kind = %s AND target_id = %s LIMIT 1",
                (kind, g),
            ).fetchone():
                raise Unreachable(f"reachable:support.{kind}")
            if conn.execute(
                "SELECT 1 FROM perception.question WHERE state <> 'answered' AND about @> "
                "jsonb_build_array(jsonb_build_object('id', %s::text)) LIMIT 1",
                (str(g),),
            ).fetchone():
                raise Unreachable("reachable:question")
    # what was regraded and still stands must still rest on something (a write refuses a row with no support)
    for kind, group, table, key in (("edge", edges, "edge", "edge_id"), ("facet", facets, "facet", "id")):
        for g in group:
            standing = conn.execute(
                sql.SQL("SELECT 1 FROM perception.{} WHERE {} = %s LIMIT 1").format(
                    sql.Identifier(table), sql.Identifier(key)
                ),
                (g,),
            ).fetchone()
            if (
                standing
                and not conn.execute(
                    "SELECT 1 FROM perception.support WHERE target_kind = %s AND target_id = %s LIMIT 1",
                    (kind, g),
                ).fetchone()
            ):
                raise Unreachable(f"reachable:unsupported.{kind}")
    for g in nodes:
        if (
            conn.execute("SELECT 1 FROM perception.node WHERE id = %s", (g,)).fetchone()
            and not conn.execute(
                "SELECT 1 FROM perception.support WHERE target_kind = 'node' AND target_id = %s LIMIT 1", (g,)
            ).fetchone()
            and not conn.execute(
                "SELECT 1 FROM perception.edge WHERE (from_id = %s OR to_id = %s) AND upper_inf(sys) "
                "AND status = 'live' LIMIT 1",
                (g, g),
            ).fetchone()
        ):
            raise Unreachable("reachable:unsupported.node")
    # a support of a node, facet or edge that exists: its observation must exist too (the FK says so), and
    # every support must still point at something
    if conn.execute(
        "SELECT 1 FROM perception.support s WHERE (s.target_kind = 'node' AND NOT EXISTS (SELECT 1 FROM "
        "perception.node t WHERE t.id = s.target_id)) OR (s.target_kind = 'facet' AND NOT EXISTS "
        "(SELECT 1 FROM perception.facet t WHERE t.id = s.target_id)) OR (s.target_kind = 'edge' AND NOT "
        "EXISTS (SELECT 1 FROM perception.edge t WHERE t.edge_id = s.target_id)) LIMIT 1"
    ).fetchone():
        raise Unreachable("reachable:support_target")


# -- drivers -------------------------------------------------------------------------------------------------


def erase(
    conn: psycopg.Connection,
    observations: Sequence[bytes],
    *,
    types: GraphTypes,
    rule: Corroboration,
    blobs: BlobStore,
    inside: Callable[[Erased], None] | None = None,
) -> Erased:
    """Erase these observations (any sense), in batches of `BATCH`, one transaction each. Idempotent: an id
    that is not there is nothing. The files of destroyed blobs are removed after each committed batch, when
    `conn` is not itself inside a transaction; otherwise by the caller (`blobs.drain_pending`)."""
    done = NOTHING
    wanted = sorted(set(observations))
    for i in range(0, len(wanted), BATCH):
        done += _erase_batch(conn, wanted[i : i + BATCH], types=types, rule=rule, blobs=blobs, inside=inside)
    _drain(conn, blobs)
    return done


def _drain(conn: psycopg.Connection, blobs: BlobStore) -> None:
    if conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE:
        blobs.drain_pending(conn)


def sweep(
    conn: psycopg.Connection,
    *,
    senses: Sequence[str] | None,
    channel: str | None,
    before: datetime | None,
    types: GraphTypes,
    rule: Corroboration,
    blobs: BlobStore,
    batch: int = BATCH,
    inside: Callable[[Erased], None] | None = None,
) -> Erased:
    """Erase everything that qualifies, batch by batch, until `select` returns nothing."""
    done = NOTHING
    while ids := select(conn, senses=senses, channel=channel, before=before, limit=batch):
        done += _erase_batch(conn, ids, types=types, rule=rule, blobs=blobs, inside=inside)
        _drain(conn, blobs)
    with conn.transaction():
        _intake_clear(conn, senses, before)
    return done


def count(
    conn: psycopg.Connection,
    *,
    senses: Sequence[str] | None,
    channel: str | None,
    before: datetime | None,
    types: GraphTypes,
    rule: Corroboration,
    blobs: BlobStore,
) -> dict[str, int]:
    """The preview: the rows per table the erase would remove now, children and derived rows included. It runs
    the erase and rolls it back, so the answer is the erase's own."""

    class _DryRun(Exception):
        pass

    rows: dict[str, int] = {}
    try:
        with conn.transaction():
            done = sweep(
                conn, senses=senses, channel=channel, before=before, types=types, rule=rule, blobs=blobs
            )
            rows = {**done.rows, "observation": done.observations} if done.observations else {}
            raise _DryRun
    except _DryRun:
        pass
    return rows


def erase_all(
    conn: psycopg.Connection,
    *,
    types: GraphTypes,
    rule: Corroboration,
    blobs: BlobStore,
    batch: int = BATCH,
    inside: Callable[[Erased], None] | None = None,
) -> Erased:
    """Everything perception holds, up to now: every observation (and what rests on it), then the journal and
    whatever was left standing on nothing; and the opt-in row (`perception.live`), so reading is off."""
    done = sweep(
        conn, senses=None, channel=None, before=None, types=types, rule=rule, blobs=blobs, batch=batch,
        inside=inside,
    )  # fmt: skip
    with conn.transaction():
        conn.execute("SELECT set_config('perception.erasing', 'on', true)")
        for statement in (
            "DELETE FROM perception.question",
            "DELETE FROM perception.surprise",
            "DELETE FROM perception.node",
            "DELETE FROM perception.turn",
            "DELETE FROM perception.model_output",
        ):
            conn.execute(statement)  # type: ignore[call-overload]
        for (address,) in conn.execute("SELECT digest FROM perception.blob").fetchall():
            blobs.destroy(conn, bytes(address))
        if conn.execute("SELECT to_regclass(%s)", (OPTIONAL_INTAKE,)).fetchone() != (None,):
            conn.execute("DELETE FROM perception.intake")
        if conn.execute("SELECT to_regclass(%s)", (OPTIONAL_LIVE,)).fetchone() != (None,):
            conn.execute("DELETE FROM perception.live")  # reading is off: no opt-in row stands (A1)
        conn.execute("DELETE FROM perception.change_log")
        conn.execute("SELECT set_config('perception.erasing', '', true)")
    _drain(conn, blobs)
    return done


__all__ = [
    "BATCH",
    "NOTHING",
    "EraseError",
    "Erased",
    "Unreachable",
    "count",
    "erase",
    "erase_all",
    "select",
    "sweep",
]
