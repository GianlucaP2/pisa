"""The expiry job (spec 3.4, design 4.2): the retention decisions (`perception.retention.decide`) applied to
the store, under the profile (`full` by default: mail is `text_30d`, thirty days of text from its capture).

`run(conn, now, ...)` is the one function the worker's retention step calls, every night, **whether perception
is on or off**: it reads no setting of the live loop, only the store, the profile and the catalog's classes.
It is idempotent: a second run at the same moment changes nothing.

**Expiry is not erasure.** For an observation whose raw layer has run out, `part.body`, `part.name_shown`,
`observation.actor_name` are nulled and its blobs are destroyed (the part's `blob_digest` is cleared; its
`body_sha`, the blob's address, stays, so "why?" still says what the source was); `purged_at` is set. For its
derived layer, `description.value` and `support.quote` are nulled, the support's `state` becomes `expired`
(a key match still counts: keys are kept), and `model_output.output` becomes the JSON `null` (the column is
NOT NULL; a cached output that is JSON null is no output). Rows, selectors, ids and hashes stay.

**What the graph does.** An edge left with no support that counts is retracted (`expired_unconfirmed`, by
`graph.regrade`) and, with no resolved support left and no owner answer, its `reason` (and a free `related_to`
label; a role is a catalog code and stays) is emptied in every version. A facet with no resolved support left
and no owner answer loses its `value_shown` (the normal form, `value_norm`, stays); **except** a hard key
(`key` or `soft`) of an entity bound to a matter that is open, or closed less than 30 days ago (counted from
its last applied step), which keeps it shown. The touched matters are replayed. The versioned tables are
append-only; the nulling goes through the guard's own way in (`perception.expiring`, migration 0023).

**Purged is erasure.** A row the profile purges (a work account while they are disabled, a disconnected
channel, the addendum's cap on its channel) goes through `store.erase`: the same transaction rules, the same
reachability test, no orphan.

**Selectors** keep their positions and fragments but lose the text they quote (`exact`, `prefix`,
`suffix`): the segment's id is a hash and does not change.

**The live queue** (`perception.intake`, source ids and codes, no text): a done or skipped row is deleted 30
days after it finished (`purge_intake`, in batches); pending and failed rows are never purged by age.

**Not done here** (later rulings, under `knowledge` and `google-addendum`): the pointer layer (`proof_ref`,
`thread_ref`) is never nulled; a re-fetch is never made.

`disconnected` names channels (`google_api`) whose account is no longer connected. Nothing here logs; the
result is counts.
"""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from pisa.catalog.graph import GraphTypes
from pisa.catalog.models import MatterLife, Retention
from pisa.perception import retention as ret
from pisa.perception.store import erase, graph, replay
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.grade import Corroboration
from pisa.perception.store.graph import Op, Target

AGENT = "perception.expire"
BATCH = 25  # observations per transaction (and per hold of the lock)
KEY_AFTER_CLOSE = timedelta(days=30)  # a hard key of a matter stays shown this long after the matter closed
INTAKE_KEPT = timedelta(days=30)  # a done or skipped queue row stays this long after it finished
INTAKE_BATCH = 500


@dataclass(frozen=True)
class Expired:
    expired: int  # observations whose raw layer expired now
    purged: int  # observations erased now
    columns: dict[str, int] = field(default_factory=dict)  # per column nulled
    blobs: int = 0  # blobs destroyed
    retracted: int = 0  # edges closed `expired_unconfirmed`


@dataclass(frozen=True)
class _Observation:
    id: bytes
    channel: str
    account_class: str
    retention_class: str
    source_at: datetime
    until: datetime | None
    purged: bool


def _candidates(
    conn: psycopg.Connection, profile: ret.Profile, disconnected: frozenset[str]
) -> list[_Observation]:
    """Observations a decision may change: raw not yet expired, derived content still there, or a channel or
    class the profile purges."""
    addendum = profile.addendum.channel if profile.addendum else None
    rows = conn.execute(
        """
        SELECT o.id, o.channel, o.account_class, o.retention_class, o.t_captured, o.retain_until, o.purged_at
        FROM perception.observation o
        WHERE o.purged_at IS NULL
           OR o.channel = ANY(%(gone)s) OR o.account_class = 'work' OR o.channel = %(addendum)s
           OR EXISTS (SELECT 1 FROM perception.support s WHERE s.observation_id = o.id
                      AND s.state <> 'expired' AND s.kind <> 'owner')
           OR EXISTS (SELECT 1 FROM perception.segment g JOIN perception.description d ON d.segment_id = g.id
                      WHERE g.observation_id = o.id AND d.value IS NOT NULL)
           OR EXISTS (SELECT 1 FROM perception.model_output m WHERE m.observation_id = o.id
                      AND m.output <> 'null'::jsonb)
        ORDER BY o.t_captured, o.id
        """,
        {"gone": sorted(disconnected), "addendum": addendum},
    ).fetchall()
    return [_Observation(bytes(r[0]), r[1], r[2], r[3], r[4], r[5], r[6] is not None) for r in rows]


def _targets(conn: psycopg.Connection, observation: bytes) -> tuple[list[UUID], list[UUID], list[UUID]]:
    rows = conn.execute(
        "SELECT DISTINCT target_kind, target_id FROM perception.support WHERE observation_id = %s",
        (observation,),
    ).fetchall()
    pick = lambda kind: sorted(r[1] for r in rows if r[0] == kind)  # noqa: E731
    return pick("edge"), pick("facet"), pick("node")


def _matter_facts(
    conn: psycopg.Connection, observation: bytes, edges: Sequence[UUID], nodes: Sequence[UUID]
) -> tuple[bool, datetime | None]:
    """Whether a matter this observation supports is open, and when the last of the closed ones closed."""
    matters = replay.matters_touched(conn, edges, nodes)
    if not matters:
        return False, None
    open_ = conn.execute(
        "SELECT 1 FROM perception.matter_head WHERE matter_id = ANY(%s) AND status = 'open' LIMIT 1",
        (matters,),
    ).fetchone()
    closed = conn.execute(
        "SELECT max(coalesce((SELECT max(t_event) FROM perception.matter_state s "
        "WHERE s.matter_id = h.matter_id AND s.applied), h.replayed_at)) FROM perception.matter_head h "
        "WHERE h.matter_id = ANY(%s) AND h.status <> 'open'",
        (matters,),
    ).fetchone()
    return open_ is not None, closed[0] if closed else None


def _owner_confirmed(conn: psycopg.Connection, edges: Sequence[UUID]) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM perception.edge WHERE edge_id = ANY(%s) AND upper_inf(sys) "
            "AND confirmed_by = 'owner' LIMIT 1",
            (list(edges),),
        ).fetchone()
        is not None
    )


def _uses_matter_life(retention: Retention, retention_class: str) -> bool:
    decl = retention.classes.get(retention_class)
    return decl is not None and any(isinstance(span, MatterLife) for span in (decl.raw, decl.derived))


def _decisions(
    conn: psycopg.Connection,
    o: _Observation,
    now: datetime,
    *,
    profile: ret.Profile,
    retention: Retention,
    disconnected: frozenset[str],
) -> dict[str, ret.Decision]:
    edges, _, nodes = _targets(conn, o.id)
    matter_open, closed_at = (
        _matter_facts(conn, o.id, edges, nodes)
        if _uses_matter_life(retention, o.retention_class)
        else (False, None)
    )
    confirmed = _owner_confirmed(conn, edges) if (profile.addendum or disconnected) and edges else False
    layers: tuple[ret.Layer, ...] = ("raw", "derived", "graph")
    connected = o.channel not in disconnected
    return {
        layer: ret.decide(
            ret.Row(
                layer, o.channel, o.account_class, o.retention_class, o.source_at, o.until,
                matter_open, closed_at, confirmed, connected,
            ),
            now,
            profile=profile,
            retention=retention,
        )
        for layer in layers
    }  # fmt: skip


# -- applying one observation's decisions --------------------------------------------------------------------


QUOTED = ("exact", "prefix", "suffix")  # the text a TextQuoteSelector holds


def _emptied(selector: Any) -> Any:
    """The selector with every quoted text emptied, at any depth (a refinement, a list of alternatives)."""
    if isinstance(selector, list):
        return [_emptied(x) for x in selector]
    if isinstance(selector, dict):
        return {k: ("" if k in QUOTED and isinstance(v, str) else _emptied(v)) for k, v in selector.items()}
    return selector


def _empty_quotes(conn: psycopg.Connection, observation: bytes) -> None:
    """A selector may quote the text it points at (`exact`, `prefix`, `suffix`): that is the mail's words, so
    it goes with them. Positions and fragments stay, and the segment's id (a hash) does not change."""
    for seg, selector in conn.execute(
        "SELECT id, selector FROM perception.segment WHERE observation_id = %s", (observation,)
    ).fetchall():
        emptied = _emptied(selector)
        if emptied != selector:
            conn.execute("UPDATE perception.segment SET selector = %s WHERE id = %s", (Jsonb(emptied), seg))


def _expire_raw(
    conn: psycopg.Connection, o: _Observation, now: datetime, blobs: BlobStore, tally: Counter[str]
) -> None:
    held = conn.execute(
        "SELECT DISTINCT blob_digest FROM perception.part "
        "WHERE observation_id = %s AND blob_digest IS NOT NULL",
        (o.id,),
    ).fetchall()
    for column in ("body", "name_shown", "blob_digest"):
        cur = conn.execute(
            sql.SQL(
                "UPDATE perception.part SET {c} = NULL WHERE observation_id = %s AND {c} IS NOT NULL"
            ).format(c=sql.Identifier(column)),
            (o.id,),
        )
        tally[f"part.{column}"] += max(cur.rowcount, 0)
    _empty_quotes(conn, o.id)
    cur = conn.execute(
        "UPDATE perception.observation SET actor_name = NULL, purged_at = %s "
        "WHERE id = %s AND purged_at IS NULL",
        (now, o.id),
    )
    tally["observation.purged_at"] += max(cur.rowcount, 0)
    cur = conn.execute(
        "UPDATE perception.observation SET actor_name = NULL WHERE id = %s AND actor_name IS NOT NULL",
        (o.id,),
    )
    tally["observation.actor_name"] += max(cur.rowcount, 0)
    for (address,) in held:
        if conn.execute(
            "SELECT 1 FROM perception.part WHERE blob_digest = %s LIMIT 1", (address,)
        ).fetchone() is None and blobs.destroy(conn, bytes(address)):
            tally["blob"] += 1


def _expire_derived(conn: psycopg.Connection, o: _Observation, tally: Counter[str]) -> bool:
    """Returns whether anything of the derived layer was still there."""
    cur = conn.execute(
        "UPDATE perception.description SET value = NULL WHERE value IS NOT NULL AND segment_id IN "
        "(SELECT id FROM perception.segment WHERE observation_id = %s)",
        (o.id,),
    )
    values = max(cur.rowcount, 0)
    cur = conn.execute(
        "UPDATE perception.support SET quote = NULL, state = 'expired' WHERE observation_id = %s "
        "AND kind <> 'owner' AND (state <> 'expired' OR quote IS NOT NULL)",
        (o.id,),
    )
    quotes = max(cur.rowcount, 0)
    cur = conn.execute(
        "UPDATE perception.model_output SET output = 'null'::jsonb WHERE observation_id = %s "
        "AND output <> 'null'::jsonb",
        (o.id,),
    )
    outputs = max(cur.rowcount, 0)
    tally["description.value"] += values
    tally["support.quote"] += quotes
    tally["model_output.output"] += outputs
    return bool(values or quotes or outputs)


def _counts(conn: psycopg.Connection, kind: str, target: UUID) -> bool:
    """Whether a resolved or held support, or an owner's word, still rests on the target."""
    return (
        conn.execute(
            "SELECT 1 FROM perception.support WHERE target_kind = %s AND target_id = %s "
            "AND (state IN ('resolved', 'held') OR kind = 'owner') LIMIT 1",
            (kind, target),
        ).fetchone()
        is not None
    )


def _key_held(conn: psycopg.Connection, node: UUID, now: datetime) -> bool:
    """A hard key's entity is bound to a matter that is open, or closed less than 30 days ago."""
    rows = conn.execute(
        """
        SELECT h.status, coalesce((SELECT max(t_event) FROM perception.matter_state s
                                   WHERE s.matter_id = h.matter_id AND s.applied), h.replayed_at)
        FROM perception.matter_head h WHERE h.matter_id IN (
            SELECT %(n)s::uuid
            WHERE EXISTS (SELECT 1 FROM perception.node WHERE id = %(n)s AND class = 'matter')
            UNION SELECT e.from_id FROM perception.edge e WHERE e.to_id = %(n)s AND e.type = 'role')
        """,
        {"n": node},
    ).fetchall()
    return any(status == "open" or closed + KEY_AFTER_CLOSE > now for status, closed in rows)


def _expire_graph_text(
    conn: psycopg.Connection,
    edges: Sequence[UUID],
    facets: Sequence[UUID],
    now: datetime,
    tally: Counter[str],
) -> None:
    conn.execute("SELECT set_config('perception.expiring', 'on', true)")
    for edge in edges:
        if _counts(conn, "edge", edge):
            continue
        cur = conn.execute(
            "UPDATE perception.edge SET reason = NULL, "
            "label = CASE WHEN type = 'related_to' THEN NULL ELSE label END WHERE edge_id = %s "
            "AND (reason IS NOT NULL OR (type = 'related_to' AND label IS NOT NULL))",
            (edge,),
        )
        tally["edge.text"] += max(cur.rowcount, 0)
    for facet in facets:
        if _counts(conn, "facet", facet):
            continue
        row = conn.execute(
            "SELECT node_id, strength FROM perception.facet "
            "WHERE id = %s AND value_shown IS NOT NULL LIMIT 1",
            (facet,),
        ).fetchone()
        if row is None or (row[1] in ("key", "soft") and _key_held(conn, row[0], now)):
            continue
        cur = conn.execute("UPDATE perception.facet SET value_shown = NULL WHERE id = %s", (facet,))
        tally["facet.value_shown"] += max(cur.rowcount, 0)
    conn.execute("SELECT set_config('perception.expiring', '', true)")


def _apply(
    conn: psycopg.Connection,
    o: _Observation,
    now: datetime,
    decided: dict[str, ret.Decision],
    *,
    types: GraphTypes,
    rule: Corroboration,
    blobs: BlobStore,
    tally: Counter[str],
) -> bool:
    """Apply one observation's expiries in a transaction. Returns whether its raw layer expired now."""
    raw_now = decided["raw"].fate == "expired" and not o.purged
    derived_now = decided["derived"].fate == "expired"
    if not (raw_now or derived_now):
        return False
    edges, facets, nodes = _targets(conn, o.id)
    matters = replay.matters_touched(conn, edges, nodes)
    key_held = {f: _facet_held(conn, f, now) for f in facets}
    if raw_now:
        _expire_raw(conn, o, now, blobs, tally)
    touched = derived_now and _expire_derived(conn, o, tally)
    if touched:
        op = Op("code", tool=AGENT)
        for e in edges:
            w = graph.regrade(conn, Target("edge", e), op, corroboration=rule)
            tally["edge.retracted"] += int("expired_unconfirmed" in w.codes)
        _expire_graph_text(conn, edges, [f for f in facets if not key_held[f]], now, tally)
        alive = [
            m for m in matters if conn.execute("SELECT 1 FROM perception.node WHERE id = %s", (m,)).fetchone()
        ]
        replay.run(conn, alive, types)
    return raw_now


def _facet_held(conn: psycopg.Connection, facet: UUID, now: datetime) -> bool:
    """A hard key held while its matter is open is read before the replay that follows an expiry changes the
    matter: the decision belongs to the moment the evidence expired."""
    row = conn.execute(
        "SELECT node_id, strength FROM perception.facet WHERE id = %s LIMIT 1", (facet,)
    ).fetchone()
    return bool(row and row[1] in ("key", "soft") and _key_held(conn, row[0], now))


def _lapsed_keys(conn: psycopg.Connection, now: datetime, tally: Counter[str]) -> None:
    """A hard key kept shown while its matter was open: once the matter has been closed for 30 days (or its
    steps are gone), no observation is left to expire it, so every night looks again at the keys still shown
    whose evidence has expired."""
    rows = conn.execute(
        "SELECT DISTINCT f.id FROM perception.facet f WHERE f.value_shown IS NOT NULL AND NOT EXISTS ("
        "SELECT 1 FROM perception.support s WHERE s.target_kind = 'facet' AND s.target_id = f.id "
        "AND (s.state IN ('resolved', 'held') OR s.kind = 'owner')) AND EXISTS ("
        "SELECT 1 FROM perception.support s WHERE s.target_kind = 'facet' AND s.target_id = f.id)"
    ).fetchall()
    _expire_graph_text(conn, [], [r[0] for r in rows], now, tally)


def purge_intake(conn: psycopg.Connection, now: datetime) -> int:
    """The live queue's rows (`perception.intake`) that are done or skipped and finished more than 30 days
    ago: they hold a source id and a code, no text, and go with their mail. Pending and failed rows stay at
    any age. One transaction per batch; returns the count, never a ref."""
    total = 0
    while True:
        with conn.transaction():
            cur = conn.execute(
                "DELETE FROM perception.intake WHERE (sense, source_ref) IN ("
                "SELECT sense, source_ref FROM perception.intake WHERE state IN ('done', 'skipped') "
                "AND coalesce(done_at, enqueued_at) < %s ORDER BY coalesce(done_at, enqueued_at) LIMIT %s)",
                (now - INTAKE_KEPT, INTAKE_BATCH),
            )
            n = max(cur.rowcount, 0)
        total += n
        if n < INTAKE_BATCH:
            return total


# -- the job -------------------------------------------------------------------------------------------------


def _take(conn: psycopg.Connection, lock: int | None, wait_s: float) -> None:
    """Inside a transaction: the lock for this batch, released at its commit or rollback."""
    if lock is None:
        return
    conn.execute("SELECT set_config('lock_timeout', %s, true)", (f"{int(wait_s * 1000)}ms",))
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (lock,))


def _still_there(conn: psycopg.Connection, o: _Observation) -> bool:
    return conn.execute("SELECT 1 FROM perception.observation WHERE id = %s", (o.id,)).fetchone() is not None


def run(
    conn: psycopg.Connection,
    now: datetime,
    *,
    profile: ret.Profile,
    retention: Retention,
    types: GraphTypes,
    rule: Corroboration,
    blobs: BlobStore,
    disconnected: frozenset[str],
    lock: int | None = None,
    lock_wait_s: float = 120.0,
) -> Expired:
    """Apply the retention decisions at `now`: expire what has run out, erase what the profile purges.

    One transaction per batch of at most `BATCH` observations. With `lock` (the PERCEPTION advisory lock) each
    batch takes it as its transaction's first step and releases it at the commit, so a long run does not hold
    ingest and erase off for its whole length; a batch waits at most `lock_wait_s` for it
    (`psycopg.errors.LockNotAvailable` after that). An observation is decided inside the batch's lock, so an
    erase that ran between two batches is seen: a row that is gone is skipped. The files of destroyed blobs
    are removed after each commit."""
    tally: Counter[str] = Counter()
    purge: list[bytes] = []
    expired = 0
    todo = _candidates(conn, profile, disconnected)
    for i in range(0, len(todo), BATCH):
        with conn.transaction():
            _take(conn, lock, lock_wait_s)
            for o in todo[i : i + BATCH]:
                if not _still_there(conn, o):
                    continue
                decided = _decisions(
                    conn, o, now, profile=profile, retention=retention, disconnected=disconnected
                )
                if any(d.fate == "purged" for d in decided.values()):
                    purge.append(o.id)
                    continue
                expired += _apply(conn, o, now, decided, types=types, rule=rule, blobs=blobs, tally=tally)
        if conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE:
            blobs.drain_pending(conn)
    with conn.transaction():
        _take(conn, lock, lock_wait_s)
        _lapsed_keys(conn, now, tally)
    tally["intake.purged"] += purge_intake(conn, now)
    gone = erase.NOTHING
    for i in range(0, len(purge), erase.BATCH):
        with conn.transaction():  # the eraser's own transaction nests as a savepoint inside this one
            _take(conn, lock, lock_wait_s)
            gone += erase.erase(conn, purge[i : i + erase.BATCH], types=types, rule=rule, blobs=blobs)
        if conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE:
            blobs.drain_pending(conn)
    return Expired(expired, gone.observations, dict(tally), tally["blob"], tally["edge.retracted"])


__all__ = [
    "AGENT",
    "BATCH",
    "INTAKE_BATCH",
    "INTAKE_KEPT",
    "KEY_AFTER_CLOSE",
    "Expired",
    "purge_intake",
    "run",
]
