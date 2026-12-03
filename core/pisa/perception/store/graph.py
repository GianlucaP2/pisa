"""The graph's write primitives: every tool and field map writes nodes, facets, edges and supports through
these, inside the caller's transaction.

Each primitive takes an open connection **in a transaction** (`with conn.transaction():`, at READ COMMITTED,
Postgres's default) and an `Op` (who writes, through which tool, in which turn), and never commits. It
returns a `Write`: accepted or refused, the target's id, whether it was created, codes, and for an edge its
grade and basis. A refusal writes nothing but its journal row. Every accepted and refused write appends
one `change_log` row: the tool, the op, the target's id, codes and state hashes; never text.

**The primitives**

- `create_node`: an entity, event or matter with at least one support, and its facets. Idempotent (spec
  4.2 V11): the same type, key facets and evidence set find the same node (`created = False`). The id is
  random; the digest of those inputs is `node.idem` (migration 0004 says why).
- `join_node`: a `create_node` answered by a node the store already holds (one key of one anchored issuer,
  `store.binder.same_identity`): its supports and facets are added to that node; nothing is made.
- `add_facet`: a facet of a node, with its supports. One live facet per (node, name, issuer, value); a hard
  key (`strength = key`) another node holds live is refused, `key_conflict`, with the holder's id
  (`Write.holder`) so the caller can propose a merge (V7).
- `create_edge`: an edge between two nodes. An edge is one relation (both ends, the type, the label): a
  second write of the same relation adds its supports to the same edge (`created = False`) and regrades it,
  so evidence from several calls and observations meets on one row. The grade is never an argument: it is
  `grade.grade` of the edge's supports (V9). An edge the owner has rejected is not written again
  (`edge_rejected`). `same_as` goes through `propose_same_as` only.
- `add_support`: one more support of a node, facet or edge; an edge is regraded. A support of code's
  corroboration pass (`store.copass`) carries its `route` and the other end of its structure fact
  (`partner_observation`, `partner_segment`, migration 0008): only code's `structure` or `key_match`, with
  both ends, each end's segment in its own observation (else `support_not_allowed`, `segment_missing`,
  `segment_mismatch`). A facet route (`FACET_ROUTES`, migration 0015: the source of a party's address,
  `store.party`) is only code's `structure` support of a facet, with no partner end.
- `raise_key`: a `soft` key (V7: a key whose type has no validator) raised to `key` once corroborated: a
  new version of the facet; refused (`key_conflict`, with the holder) when another node holds it live.
- **A reading never becomes a key** (spec 2.2, 4.2 V7): a `key` or `soft` facet must rest on a span that is
  no reading (a support not taken "as read", on a segment whose part is not a `reading`), or on the owner's
  word. `add_facet` and `create_node` refuse one that does not (`key_from_reading`); `raise_key` refuses to
  raise one (the tools demote such a facet to `attribute` before it gets here).

Every write that grades (`create_edge`, `add_support`, `propose_same_as`, `regrade`) takes `corroboration`,
the grade's rule (`strict` or `two_reads`), as a required keyword: no write picks a rule by itself.
- `retract`: V12. Only an edge made by a model, live, still a hypothesis; in a turn whose context holds
  outside text, only one whose every support lies in the observation under read. A new version with
  `status = retracted`; the history is kept.
- `split_same_as`: the owner's no to a merge. The `same_as` edge's next version is `rejected` (kept, so the
  same proposal is not asked again: `edge_rejected`), and `node.canonical_id` is recomputed for every
  cluster it joined, so the world before the merge comes back (stage 0's bar: byte-identical, `dump.world`).
  Only the owner splits, citing an `owner_proven` observation (the answer or the correction); that answer
  becomes the edge's owner support with the verdict no, which counts for no grade (the grade stays what the
  remaining supports say) and holds the rejection: erasing the answer restores the merge.
- `owner_verdict`: the owner's yes or no on any edge (M6's answers and corrections), as an `owner` support
  with its verdict (migration 0018). A no holds the edge `rejected`; a yes confirms it and accepts a
  proposed `same_as`. `settle_node`: a node's status from the owner's verdicts on it.
- `propose_same_as`: V13. A `same_as` edge between two entity nodes, `status = proposed`, a hypothesis.
  Accepted at once (`status = live`, code's own `key_match` support, so `confirmed` by key) only when one
  side's cluster holds a live hard key that the other side's cluster holds live too, on a span that is not a
  reading. Refused (`conflicting_keys`) when the clusters hold different hard keys of one name and issuer and
  share none of that name and issuer. An accepted merge recomputes `node.canonical_id`.
- `regrade(conn, target)`: recompute from the remaining supports (spec 3.3 step 4, 3.4). An edge: no
  support left, every version is deleted; no support that counts left (only expired evidence or structure),
  a live or proposed edge is closed (`status = retracted`, `expired_unconfirmed`); otherwise a new version
  when the grade or its confirmer moves, down included. A facet with no support is deleted. A node with no
  support and no live edge is deleted, with its facets, its edges and their supports.

**Versions** (spec 3.2). A change closes the current version and inserts `ver + 1`; at most one version per
edge per transaction: a second change in the same transaction rewrites the version this transaction wrote,
which nobody else has seen (migration 0004's guard allows exactly that). A version's system time starts at
the clock when it is written, after the edge's lock is held, so it always starts after the version it
closes, whatever order the transactions began in.

**Concurrency.** Every write of an edge first takes a transaction-scoped advisory lock on its relation; a
facet's on (node, name, issuer, value); a node's on its id; a change of `canonical_id` one lock for all
clusters. Two transactions writing one edge therefore run one after the other: the second reads the
supports and the version the first committed (READ COMMITTED reads afresh at each statement), so there are
never two current versions and no update is lost. Two transactions that write several edges in opposite
orders can deadlock; Postgres aborts one, and the caller retries it.

Supports carry `op.turn_id`: the model call that added them, for the grade's "one model call never
corroborates itself". Nothing here logs.
"""

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, LiteralString, cast
from uuid import UUID, uuid4

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb
from psycopg.types.range import Range

from pisa.perception.observation import canonical
from pisa.perception.store.grade import KINDS, MAKERS, Corroboration, Grade, SupportFacts, confirmed_by, grade

CODES = (
    "not_in_transaction",
    "bad_actor",
    "bad_class",
    "bad_strength",
    "no_support",
    "support_not_allowed",
    "owner_not_proven",
    "observation_missing",
    "segment_missing",
    "segment_mismatch",
    "unknown_node",
    "unknown_target",
    "self_edge",
    "same_as_by_proposal",
    "owner_support_missing",
    "no_support_counts",
    "edge_rejected",
    "edge_closed",
    "key_conflict",
    "not_entity",
    "already_same",
    "conflicting_keys",
    "unknown_edge",
    "not_yours",
    "not_in_scope",
    "same_transaction",
    "key_from_reading",
    "not_same_as",
    "not_live",
)
CLASSES = ("entity", "event", "matter")
VERDICTS = ("yes", "no")  # an owner support's verdict (migration 0018)
STRENGTHS = ("key", "soft", "structure", "name", "attribute", "appearance")
IDENTITY = ("key", "soft")  # the strengths V11's identity digest counts
# the structure facts of code's corroboration pass
ROUTES = ("thread", "parent", "uid", "soft_key", "same_event", "party_key")
# the sources of a party's address facet (store/party.py, migration 0015): no partner, no segment needed
FACET_ROUTES = ("recipient", "authenticated")
SAME_AS = "same_as"
TargetKind = Literal["node", "facet", "edge"]


class NotInTransaction(RuntimeError):
    """A primitive was called outside a transaction, or at an isolation level other than READ COMMITTED."""


@dataclass(frozen=True)
class Op:
    """Who writes, through which tool, in which turn. `actor` is also the maker of what is created."""

    actor: str  # model | code | owner
    tool: str | None = None  # e.g. graph.create_edge
    agent: str | None = None  # a component or configuration slot, never a model name
    turn_id: UUID | None = None  # the model call
    op_id: UUID = field(default_factory=uuid4)


@dataclass(frozen=True)
class Support:
    """A support to write. The pointer is resolved and its quote copied by the caller (V3), never here."""

    kind: str  # evidence | structure | key_match | owner
    added_by: str  # model | code | owner
    observation_id: bytes
    segment_id: bytes | None = None
    sub_selector: Any = None
    slot: str | None = None
    quote: str | None = None
    quote_sha: bytes | None = None
    as_read: bool = False
    # a support of code's corroboration pass (store/copass.py): the structure fact it rests on, and the
    # other end of that fact (migration 0008); None for every other support
    route: str | None = None
    partner_observation: bytes | None = None
    partner_segment: bytes | None = None
    # a `when` support: the period code resolved its words or field to (perception/when.py, migration 0014),
    # and its precision; None when they stay words
    when_valid: Range[datetime] | None = None
    when_precision: str | None = None
    # an `owner` support's yes or no (migration 0018); None: an attestation, counted as yes
    verdict: str | None = None


@dataclass(frozen=True)
class FacetSpec:
    name: str
    value_norm: str
    strength: str = "attribute"
    issuer: str = ""
    value_shown: str | None = None
    supports: tuple[Support, ...] = ()
    valid: Range[datetime] | None = None


@dataclass(frozen=True)
class Target:
    kind: TargetKind
    id: UUID


@dataclass(frozen=True)
class Write:
    accepted: bool
    target_id: UUID | None = None
    created: bool = False
    codes: tuple[str, ...] = ()
    grade: Grade | None = None
    basis: tuple[str, ...] = ()
    holder: UUID | None = None  # key_conflict: the node that holds the key
    state: str | None = None  # propose_same_as: proposed | accepted_by_key | refused
    facets: tuple["Write", ...] = ()  # create_node: one per facet asked for


@dataclass(frozen=True)
class _Edge:
    edge_id: UUID
    ver: int
    from_id: UUID
    to_id: UUID
    type: str
    label: str | None
    made_by: str
    agent: str | None
    grade: str
    confirmed_by: str | None
    status: str
    reason: str | None
    valid: Any
    mine: bool  # written by the transaction still open


_EDGE_SELECT = (
    "SELECT edge_id, ver, from_id, to_id, type, label, made_by, agent, grade, confirmed_by, status, reason, "
    "valid, tx = pg_current_xact_id() FROM perception.edge WHERE edge_id = %s AND upper_inf(sys)"
)


# -- small helpers -------------------------------------------------------------------------------------------


def _require(conn: psycopg.Connection) -> None:
    if conn.info.transaction_status != TransactionStatus.INTRANS:
        raise NotInTransaction("graph writes run inside the caller's transaction")
    level = conn.execute("SELECT current_setting('transaction_isolation')").fetchone()
    if level is None or level[0] != "read committed":
        raise NotInTransaction("graph writes need READ COMMITTED: each statement must read afresh")


def _lock(conn: psycopg.Connection, *parts: Any) -> None:
    digest = hashlib.sha256(canonical(["perception", *map(str, parts)]).encode()).digest()
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (int.from_bytes(digest[:8], "big", signed=True),))


def _sha(state: Mapping[str, Any]) -> bytes:
    """A hash of a row's codes and ids (never its text), for the journal's before/after."""
    return hashlib.sha256(
        canonical({k: str(v) if v is not None else None for k, v in state.items()}).encode()
    ).digest()


def _edge_state(e: _Edge | None) -> bytes | None:
    if e is None:
        return None
    return _sha(
        {
            "edge": e.edge_id, "ver": e.ver, "from": e.from_id, "to": e.to_id, "type": e.type,
            "made_by": e.made_by, "grade": e.grade, "confirmed_by": e.confirmed_by, "status": e.status,
        }
    )  # fmt: skip


def _journal(
    conn: psycopg.Connection,
    op: Op,
    name: str,
    target: Target | None,
    codes: Sequence[str],
    before: bytes | None = None,
    after: bytes | None = None,
) -> None:
    conn.execute(
        "INSERT INTO perception.change_log (op_id, turn_id, actor, agent, tool, op, target_kind, target_id, "
        "codes, before_sha, after_sha) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            op.op_id,
            op.turn_id,
            op.actor,
            op.agent,
            op.tool,
            name,
            target.kind if target else None,
            target.id if target else None,
            list(codes),
            before,
            after,
        ),
    )


def _refuse(
    conn: psycopg.Connection, op: Op, name: str, target: Target | None, *codes: str, **extra: Any
) -> Write:
    _journal(conn, op, name, target, codes)
    return Write(False, target.id if target else None, codes=codes, **extra)


def _check_supports(
    conn: psycopg.Connection, supports: Sequence[Support], target_kind: TargetKind = "edge"
) -> str | None:
    """The first refusal code for these supports of a `target_kind`, or None. Model supports are evidence
    only; structure and key matches are code's; an owner support is the owner's, from an `owner_proven`
    observation; a facet route (`FACET_ROUTES`) is code's `structure` support of a facet, with no partner."""
    for s in supports:
        if s.kind not in KINDS or s.added_by not in MAKERS:
            return "support_not_allowed"
        if s.added_by == "model" and s.kind != "evidence":
            return "support_not_allowed"
        if s.kind in ("structure", "key_match") and s.added_by != "code":
            return "support_not_allowed"
        if s.kind == "owner" and s.added_by != "owner":
            return "support_not_allowed"
        if s.verdict is not None and (s.kind != "owner" or s.verdict not in VERDICTS):
            return "support_not_allowed"
        if s.kind in ("evidence", "key_match") and s.segment_id is None:
            return "segment_missing"
        row = conn.execute(
            "SELECT o.trust, g.observation_id FROM perception.observation o "
            "LEFT JOIN perception.segment g ON g.id = %s WHERE o.id = %s",
            (s.segment_id, s.observation_id),
        ).fetchone()
        if row is None:
            return "observation_missing"
        if s.segment_id is not None and row[1] is None:
            return "segment_missing"
        if s.segment_id is not None and bytes(row[1]) != s.observation_id:
            return "segment_mismatch"
        if s.kind == "owner" and row[0] != "owner_proven":
            return "owner_not_proven"
        if s.route in FACET_ROUTES:
            if target_kind != "facet" or s.added_by != "code" or s.kind != "structure":
                return "support_not_allowed"
            if s.partner_observation is not None or s.partner_segment is not None:
                return "support_not_allowed"
            continue
        if (s.route is None) != (s.partner_observation is None) or (s.route is None) != (
            s.partner_segment is None
        ):
            return "support_not_allowed"
        if s.route is not None:
            if s.route not in ROUTES or s.added_by != "code" or s.kind not in ("structure", "key_match"):
                return "support_not_allowed"
            if s.segment_id is None or s.partner_observation == s.observation_id:
                return "support_not_allowed"
            other = conn.execute(
                "SELECT observation_id FROM perception.segment WHERE id = %s", (s.partner_segment,)
            ).fetchone()
            if other is None:
                return "segment_missing"
            if bytes(other[0]) != s.partner_observation:
                return "segment_mismatch"
    return None


def _add_supports(conn: psycopg.Connection, op: Op, target: Target, supports: Iterable[Support]) -> int:
    """Insert the supports the target does not hold yet; returns how many were new."""
    new = 0
    for s in supports:
        sub = Jsonb(s.sub_selector) if s.sub_selector is not None else None
        held = conn.execute(
            "SELECT 1 FROM perception.support WHERE target_kind = %s AND target_id = %s AND kind = %s "
            "AND added_by = %s AND observation_id = %s AND segment_id IS NOT DISTINCT FROM %s "
            "AND sub_selector IS NOT DISTINCT FROM %s::jsonb AND slot IS NOT DISTINCT FROM %s "
            "AND route IS NOT DISTINCT FROM %s AND partner_observation IS NOT DISTINCT FROM %s "
            "AND partner_segment IS NOT DISTINCT FROM %s AND verdict IS NOT DISTINCT FROM %s",
            (
                target.kind, target.id, s.kind, s.added_by, s.observation_id, s.segment_id, sub, s.slot,
                s.route, s.partner_observation, s.partner_segment, s.verdict,
            ),
        ).fetchone()  # fmt: skip
        if held:
            continue
        conn.execute(
            "INSERT INTO perception.support (id, target_kind, target_id, kind, added_by, turn_id, "
            "observation_id, segment_id, sub_selector, slot, quote, quote_sha, as_read, op_id, route, "
            "partner_observation, partner_segment, when_valid, when_precision, verdict) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                uuid4(), target.kind, target.id, s.kind, s.added_by, op.turn_id, s.observation_id,
                s.segment_id, sub, s.slot, s.quote, s.quote_sha, s.as_read, op.op_id, s.route,
                s.partner_observation, s.partner_segment, s.when_valid, s.when_precision, s.verdict,
            ),
        )  # fmt: skip
        new += 1
    return new


def facts(conn: psycopg.Connection, target: Target) -> list[SupportFacts]:
    """The target's supports with what `grade` needs of their segments, parts and observations."""
    rows = conn.execute(
        """
        SELECT s.kind, s.added_by, s.observation_id, o.sense, o.trust, s.state, s.turn_id, s.segment_id,
               g.author, g.origin, g.instruction, g.outside, g.quote_of, g.content_sha, p.fidelity, s.as_read,
               coalesce(p.blob_digest, d.blob_digest), s.verdict
        FROM perception.support s
        JOIN perception.observation o ON o.id = s.observation_id
        LEFT JOIN perception.segment g ON g.id = s.segment_id
        LEFT JOIN perception.part p ON p.observation_id = g.observation_id AND p.part_id = g.part_id
        LEFT JOIN perception.part d ON d.observation_id = p.observation_id AND d.part_id = p.derived_from
        WHERE s.target_kind = %s AND s.target_id = %s
        ORDER BY s.id
        """,
        (target.kind, target.id),
    ).fetchall()

    def raw(v: Any) -> bytes | None:
        return bytes(v) if v is not None else None

    return [
        SupportFacts(
            kind=r[0], added_by=r[1], observation_id=bytes(r[2]), sense=r[3], trust=r[4], state=r[5],
            turn_id=r[6], segment_id=raw(r[7]), author=r[8], origin=r[9], instruction=bool(r[10]),
            outside=bool(r[11]) if r[11] is not None else True, quote_of=raw(r[12]), content_sha=raw(r[13]),
            fidelity=r[14], as_read=bool(r[15]), blob=raw(r[16]), verdict=r[17],
        )
        for r in rows
    ]  # fmt: skip


def _erase(conn: psycopg.Connection, statement: LiteralString, params: Sequence[Any]) -> None:
    """Run a delete of versioned rows with `perception.erasing` on (the guard allows only that), then put the
    setting back as it was: an eraser that called in keeps its own."""
    row = conn.execute("SELECT current_setting('perception.erasing', true)").fetchone()
    previous = row[0] if row and row[0] is not None else ""
    conn.execute("SELECT set_config('perception.erasing', 'on', true)")
    conn.execute(statement, params)
    conn.execute("SELECT set_config('perception.erasing', %s, true)", (previous,))


# -- edges: versions ---------------------------------------------------------------------------------------


def _current_edge(conn: psycopg.Connection, edge_id: UUID) -> _Edge | None:
    row = conn.execute(_EDGE_SELECT, (edge_id,)).fetchone()
    return _Edge(*row) if row else None


def _write_edge(conn: psycopg.Connection, op: Op, cur: _Edge | None, new: _Edge) -> _Edge:
    """Write `new` as the edge's next version: the first, a rewrite of this transaction's own, or the
    current one closed and `ver + 1` inserted."""
    if cur is not None and cur.mine:
        conn.execute(
            "UPDATE perception.edge SET grade = %s, confirmed_by = %s, status = %s, op_id = %s "
            "WHERE edge_id = %s AND ver = %s",
            (new.grade, new.confirmed_by, new.status, op.op_id, cur.edge_id, cur.ver),
        )
        return _Edge(**{**new.__dict__, "ver": cur.ver, "mine": True})
    row = conn.execute("SELECT clock_timestamp()").fetchone()
    assert row is not None
    now = row[0]
    ver = 1
    if cur is not None:
        conn.execute(
            "UPDATE perception.edge SET sys = tstzrange(lower(sys), %s) WHERE edge_id = %s AND ver = %s",
            (now, cur.edge_id, cur.ver),
        )
        ver = cur.ver + 1
    conn.execute(
        "INSERT INTO perception.edge (edge_id, ver, from_id, to_id, type, label, made_by, agent, grade, "
        "confirmed_by, status, reason, valid, sys, op_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
        "coalesce(%s::tstzrange, tstzrange(NULL, NULL)), tstzrange(%s, NULL), %s)",
        (
            new.edge_id, ver, new.from_id, new.to_id, new.type, new.label, new.made_by, new.agent, new.grade,
            new.confirmed_by, new.status, new.reason, new.valid, now, op.op_id,
        ),
    )  # fmt: skip
    return _Edge(**{**new.__dict__, "ver": ver, "mine": True})


def _said_no(f: Sequence[SupportFacts]) -> bool:
    return any(
        s.kind == "owner" and s.added_by == "owner" and s.trust == "owner_proven" and s.verdict == "no"
        for s in f
    )


def _before_rejection(conn: psycopg.Connection, edge_id: UUID) -> str:
    row = conn.execute(
        "SELECT status FROM perception.edge WHERE edge_id = %s AND status <> 'rejected' "
        "ORDER BY ver DESC LIMIT 1",
        (edge_id,),
    ).fetchone()
    return str(row[0]) if row is not None else "live"


def _owner_status(
    conn: psycopg.Connection, cur: _Edge, f: Sequence[SupportFacts], basis: Sequence[str]
) -> str:
    """The status the owner's verdicts give the edge (see `owner_verdict`): rejected while a no stands; a
    rejection whose no is gone back to the status before it; a `same_as` edge live only on a key match or the
    owner's yes, else proposed."""
    status = cur.status
    if _said_no(f):
        return "rejected"
    if status == "rejected":
        status = _before_rejection(conn, cur.edge_id)
    if cur.type == SAME_AS and status in ("live", "proposed"):
        status = "live" if ("key_match" in basis or "owner" in basis) else "proposed"
    return status


def _settle(
    conn: psycopg.Connection, op: Op, cur: _Edge, corroboration: Corroboration, status: str | None = None
) -> tuple[_Edge, list[str]]:
    """Grade `cur` from its supports and write a version if anything moved. `status` forces a status
    (revival, acceptance); otherwise the owner's verdicts set it (`_owner_status`), and a live or proposed
    edge with nothing that counts is closed."""
    f = facts(conn, Target("edge", cur.edge_id))
    g, basis = grade(f, corroboration=corroboration)
    by = confirmed_by(g, basis)
    codes: list[str] = []
    new_status = _owner_status(conn, cur, f, basis) if status is None else status
    if new_status in ("live", "proposed") and not basis:
        new_status = "retracted"
        codes.append("expired_unconfirmed")
    elif new_status != cur.status:
        if new_status == "rejected":
            codes.append("rejected")
        elif cur.status == "rejected":
            codes.append("restored")
        elif cur.type == SAME_AS and cur.status == "live" and new_status == "proposed":
            codes.append("unaccepted")
        else:
            codes.append("accepted" if cur.status == "proposed" and new_status == "live" else "revived")
    order = {"hypothesis": 0, "corroborated": 1, "confirmed": 2}
    if order[g] > order[cur.grade]:
        codes.append("grade_up")
    elif order[g] < order[cur.grade]:
        codes.append("grade_down")
    elif by != cur.confirmed_by:
        codes.append("confirmer_changed")
    if not codes:
        return cur, codes
    new = _Edge(**{**cur.__dict__, "grade": g, "confirmed_by": by, "status": new_status})
    return _write_edge(conn, op, cur, new), codes


def _relation_lock(
    conn: psycopg.Connection, from_id: UUID, to_id: UUID, type_: str, label: str | None
) -> None:
    _lock(conn, "edge", from_id, to_id, type_, label or "")


def _edge_of(
    conn: psycopg.Connection, from_id: UUID, to_id: UUID, type_: str, label: str | None
) -> UUID | None:
    row = conn.execute(
        "SELECT edge_id FROM perception.edge WHERE from_id = %s AND to_id = %s AND type = %s "
        "AND label IS NOT DISTINCT FROM %s ORDER BY upper_inf(sys) DESC, ver DESC LIMIT 1",
        (from_id, to_id, type_, label),
    ).fetchone()
    return row[0] if row else None


def _lock_edge(conn: psycopg.Connection, edge_id: UUID) -> _Edge | None:
    """Take the edge's relation lock, then read its current version afresh."""
    row = conn.execute(
        "SELECT from_id, to_id, type, label FROM perception.edge WHERE edge_id = %s LIMIT 1", (edge_id,)
    ).fetchone()
    if row is None:
        return None
    _relation_lock(conn, row[0], row[1], row[2], row[3])
    return _current_edge(conn, edge_id)


def _nodes(conn: psycopg.Connection, *ids: UUID) -> dict[UUID, tuple[str, UUID]]:
    """id -> (class, canonical_id) for the ids that exist."""
    rows = conn.execute(
        "SELECT id, class, canonical_id FROM perception.node WHERE id = ANY(%s)", (list(ids),)
    ).fetchall()
    return {r[0]: (r[1], r[2]) for r in rows}


# -- nodes and facets --------------------------------------------------------------------------------------


def _idem(type_: str, facets: Sequence[FacetSpec], supports: Sequence[Support]) -> bytes:
    keys = sorted([f.name, f.issuer, f.value_norm] for f in facets if f.strength in IDENTITY)
    evidence = sorted(
        {
            (s.observation_id.hex(), s.segment_id.hex() if s.segment_id else "", canonical(s.sub_selector))
            for s in supports
        }
    )
    return hashlib.sha256(canonical(["node", type_, keys, [list(e) for e in evidence]]).encode()).digest()


def create_node(
    conn: psycopg.Connection,
    op: Op,
    *,
    type: str,
    cls: str,
    supports: Sequence[Support],
    facets: Sequence[FacetSpec] = (),
    attrs: Mapping[str, Any] | None = None,
    valid: Range[datetime] | None = None,
) -> Write:
    _require(conn)
    name = "create_node"
    if op.actor not in MAKERS:
        return _refuse(conn, op, name, None, "bad_actor")
    if cls not in CLASSES:
        return _refuse(conn, op, name, None, "bad_class")
    if not supports:
        return _refuse(conn, op, name, None, "no_support")
    if any(f.strength not in STRENGTHS for f in facets):
        return _refuse(conn, op, name, None, "bad_strength")
    code = _check_supports(conn, supports, "node") or _check_supports(
        conn, [s for f in facets for s in f.supports], "facet"
    )
    if code:
        return _refuse(conn, op, name, None, code)
    idem = _idem(type, facets, supports)
    node_id = uuid4()
    row = conn.execute(
        "INSERT INTO perception.node (id, type, class, made_by, agent, canonical_id, valid, attrs, op_id, "
        "idem) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (idem) DO NOTHING RETURNING id",
        (node_id, type, cls, op.actor, op.agent, node_id, valid, Jsonb(dict(attrs or {})), op.op_id, idem),
    ).fetchone()
    created = row is not None
    if not created:
        found = conn.execute("SELECT id FROM perception.node WHERE idem = %s", (idem,)).fetchone()
        assert found is not None
        node_id = found[0]
    target = Target("node", node_id)
    _lock(conn, "node", node_id)
    _add_supports(conn, op, target, supports)
    done = tuple(_add_facet(conn, op, node_id, f) for f in facets)
    codes = ("created" if created else "exists", *(c for w in done for c in w.codes if not w.accepted))
    _journal(conn, op, name, target, codes, after=_sha({"node": node_id, "type": type, "class": cls}))
    return Write(True, node_id, created, codes, facets=done)


def join_node(
    conn: psycopg.Connection,
    op: Op,
    node_id: UUID,
    *,
    code: str,
    supports: Sequence[Support],
    facets: Sequence[FacetSpec] = (),
) -> Write:
    """A `create_node` answered by a node the store already holds (`store.binder.same_identity`: one key of
    one anchored issuer is one thing): nothing is made, the call's supports and facets are added to
    `node_id`, and the write says `created = False` with `code`. The same checks as `create_node`."""
    _require(conn)
    name = "create_node"
    target = Target("node", node_id)
    if op.actor not in MAKERS:
        return _refuse(conn, op, name, target, "bad_actor")
    if not supports:
        return _refuse(conn, op, name, target, "no_support")
    if any(f.strength not in STRENGTHS for f in facets):
        return _refuse(conn, op, name, target, "bad_strength")
    if not _nodes(conn, node_id):
        return _refuse(conn, op, name, target, "unknown_node")
    problem = _check_supports(conn, supports, "node") or _check_supports(
        conn, [s for f in facets for s in f.supports], "facet"
    )
    if problem:
        return _refuse(conn, op, name, target, problem)
    _lock(conn, "node", node_id)
    _add_supports(conn, op, target, supports)
    done = tuple(_add_facet(conn, op, node_id, f) for f in facets)
    codes = ("exists", code, *(c for w in done for c in w.codes if not w.accepted))
    _journal(conn, op, name, target, codes)
    return Write(True, node_id, False, codes, facets=done)


def add_facet(conn: psycopg.Connection, op: Op, node_id: UUID, facet: FacetSpec) -> Write:
    _require(conn)
    if op.actor not in MAKERS:
        return _refuse(conn, op, "add_facet", Target("node", node_id), "bad_actor")
    if facet.strength not in STRENGTHS:
        return _refuse(conn, op, "add_facet", Target("node", node_id), "bad_strength")
    if not _nodes(conn, node_id):
        return _refuse(conn, op, "add_facet", Target("node", node_id), "unknown_node")
    code = _check_supports(conn, facet.supports, "facet")
    if code:
        return _refuse(conn, op, "add_facet", Target("node", node_id), code)
    return _add_facet(conn, op, node_id, facet)


def _grounded(conn: psycopg.Connection, supports: Sequence[Support]) -> bool:
    """Whether a key rests on something that is no reading: the owner's word, or a support not taken "as
    read" on a segment whose part is not a `reading`."""
    for s in supports:
        if s.kind == "owner":
            return True
        if s.segment_id is None or s.as_read:
            continue
        row = conn.execute(
            "SELECT p.fidelity FROM perception.segment g JOIN perception.part p "
            "ON p.observation_id = g.observation_id AND p.part_id = g.part_id WHERE g.id = %s",
            (s.segment_id,),
        ).fetchone()
        if row is not None and row[0] != "reading":
            return True
    return False


def _facet_state(facet_id: UUID, node_id: UUID, f: FacetSpec) -> bytes:
    return _sha({"facet": facet_id, "node": node_id, "name": f.name, "strength": f.strength})


def _add_facet(conn: psycopg.Connection, op: Op, node_id: UUID, f: FacetSpec) -> Write:
    name = "add_facet"
    _lock(conn, "facet", node_id, f.name, f.issuer, f.value_norm)
    row = conn.execute(
        "SELECT id FROM perception.facet WHERE node_id = %s AND name = %s AND issuer = %s "
        "AND value_norm = %s AND upper_inf(sys)",
        (node_id, f.name, f.issuer, f.value_norm),
    ).fetchone()
    if row is not None:
        target = Target("facet", row[0])
        _add_supports(conn, op, target, f.supports)
        _journal(conn, op, name, target, ("exists",))
        return Write(True, row[0], False, ("exists",))
    if f.strength in IDENTITY and not _grounded(conn, f.supports):
        return _refuse(conn, op, name, Target("node", node_id), "key_from_reading")

    def holder() -> UUID | None:
        held = conn.execute(
            "SELECT node_id FROM perception.facet WHERE name = %s AND issuer = %s AND value_norm = %s "
            "AND strength = 'key' AND upper_inf(sys) AND node_id <> %s",
            (f.name, f.issuer, f.value_norm, node_id),
        ).fetchone()
        return held[0] if held else None

    if f.strength == "key" and (other := holder()) is not None:
        return _refuse(conn, op, name, Target("node", node_id), "key_conflict", holder=other)
    facet_id = uuid4()
    stamp = conn.execute("SELECT clock_timestamp()").fetchone()
    assert stamp is not None
    try:
        with conn.transaction():  # a savepoint: a key taken meanwhile by another transaction is a refusal
            conn.execute(
                "INSERT INTO perception.facet (id, ver, node_id, strength, name, issuer, value_norm, "
                "value_shown, made_by, valid, sys, op_id) VALUES (%s, 1, %s, %s, %s, %s, %s, %s, %s, "
                "coalesce(%s::tstzrange, tstzrange(NULL, NULL)), tstzrange(%s, NULL), %s)",
                (
                    facet_id, node_id, f.strength, f.name, f.issuer, f.value_norm, f.value_shown, op.actor,
                    f.valid, stamp[0], op.op_id,
                ),
            )  # fmt: skip
    except psycopg.errors.UniqueViolation:
        return _refuse(conn, op, name, Target("node", node_id), "key_conflict", holder=holder())
    target = Target("facet", facet_id)
    _add_supports(conn, op, target, f.supports)
    _journal(conn, op, name, target, ("created",), after=_facet_state(facet_id, node_id, f))
    return Write(True, facet_id, True, ("created",))


def raise_key(conn: psycopg.Connection, op: Op, facet_id: UUID) -> Write:
    """A live `soft` facet becomes `key` (a new version; its supports stay with its id)."""
    _require(conn)
    name = "raise_key"
    row = conn.execute(
        "SELECT ver, node_id, name, issuer, value_norm, strength, tx = pg_current_xact_id() "
        "FROM perception.facet "
        "WHERE id = %s AND upper_inf(sys)",
        (facet_id,),
    ).fetchone()
    if row is None:
        return _refuse(conn, op, name, Target("facet", facet_id), "unknown_target")
    ver, node_id, fname, issuer, value, strength, mine = row
    _lock(conn, "facet", node_id, fname, issuer, value)
    if strength == "key":
        _journal(conn, op, name, Target("facet", facet_id), ("exists",))
        return Write(True, facet_id, False, ("exists",))
    if strength != "soft":
        return _refuse(conn, op, name, Target("facet", facet_id), "bad_strength")
    if _key_span(conn, facet_id) is None and not _owner_said(conn, facet_id):
        return _refuse(conn, op, name, Target("facet", facet_id), "key_from_reading")
    held = conn.execute(
        "SELECT node_id FROM perception.facet WHERE name = %s AND issuer = %s AND value_norm = %s "
        "AND strength = 'key' AND upper_inf(sys) AND node_id <> %s",
        (fname, issuer, value, node_id),
    ).fetchone()
    if held is not None:
        return _refuse(conn, op, name, Target("facet", facet_id), "key_conflict", holder=held[0])
    if mine:  # the version guard keeps one version per transaction: raise it in a later one
        return _refuse(conn, op, name, Target("facet", facet_id), "same_transaction")
    stamp = conn.execute("SELECT clock_timestamp()").fetchone()
    assert stamp is not None
    conn.execute(
        "UPDATE perception.facet SET sys = tstzrange(lower(sys), %s) WHERE id = %s AND ver = %s",
        (stamp[0], facet_id, ver),
    )
    conn.execute(
        "INSERT INTO perception.facet (id, ver, node_id, strength, name, issuer, value_norm, value_shown, "
        "made_by, valid, sys, op_id) "
        "SELECT id, ver + 1, node_id, 'key', name, issuer, value_norm, value_shown, "
        "made_by, valid, tstzrange(%s, NULL), %s FROM perception.facet WHERE id = %s AND ver = %s",
        (stamp[0], op.op_id, facet_id, ver),
    )
    _journal(conn, op, name, Target("facet", facet_id), ("raised",))
    return Write(True, facet_id, False, ("raised",))


# -- edges -------------------------------------------------------------------------------------------------


def create_edge(
    conn: psycopg.Connection,
    op: Op,
    *,
    from_id: UUID,
    to_id: UUID,
    type: str,
    supports: Sequence[Support],
    label: str | None = None,
    corroboration: Corroboration,
    reason: str | None = None,
    valid: Range[datetime] | None = None,
) -> Write:
    _require(conn)
    name = "create_edge"
    if op.actor not in MAKERS:
        return _refuse(conn, op, name, None, "bad_actor")
    if type == SAME_AS:
        return _refuse(conn, op, name, None, "same_as_by_proposal")
    if from_id == to_id:
        return _refuse(conn, op, name, None, "self_edge")
    if len(_nodes(conn, from_id, to_id)) != 2:
        return _refuse(conn, op, name, None, "unknown_node")
    if not supports:
        return _refuse(conn, op, name, None, "no_support")
    code = _check_supports(conn, supports)
    if code:
        return _refuse(conn, op, name, None, code)
    if op.actor == "owner" and not any(s.kind == "owner" for s in supports):
        return _refuse(conn, op, name, None, "owner_support_missing")
    _relation_lock(conn, from_id, to_id, type, label)
    edge_id = _edge_of(conn, from_id, to_id, type, label)
    cur = _current_edge(conn, edge_id) if edge_id else None
    if edge_id is not None and cur is None:  # every version closed (not by these primitives): left alone
        return _refuse(conn, op, name, Target("edge", edge_id), "edge_closed")
    if cur is not None:
        target = Target("edge", cur.edge_id)
        if cur.status == "rejected":
            return _refuse(conn, op, name, target, "edge_rejected")
        added = _add_supports(conn, op, target, supports)
        revive = "live" if cur.status == "retracted" and added else None
        after, codes = _settle(conn, op, cur, corroboration, revive)
        codes = ["supported" if added else "exists", *codes]
        g, basis = grade(facts(conn, target), corroboration=corroboration)
        _journal(conn, op, name, target, codes, _edge_state(cur), _edge_state(after))
        return Write(True, cur.edge_id, False, tuple(codes), g, basis)
    edge_id = uuid4()
    target = Target("edge", edge_id)
    _add_supports(conn, op, target, supports)
    g, basis = grade(facts(conn, target), corroboration=corroboration)
    if not basis:
        # nothing written stays: the supports go with the refusal (the savepoint-free way: delete them)
        conn.execute(
            "DELETE FROM perception.support WHERE target_kind = 'edge' AND target_id = %s", (edge_id,)
        )
        return _refuse(conn, op, name, None, "no_support_counts")
    new = _Edge(
        edge_id, 1, from_id, to_id, type, label, op.actor, op.agent, g, confirmed_by(g, basis), "live",
        reason, valid, True,
    )  # fmt: skip
    after = _write_edge(conn, op, None, new)
    _journal(conn, op, name, target, ("created",), None, _edge_state(after))
    return Write(True, edge_id, True, ("created",), g, basis)


def add_support(
    conn: psycopg.Connection, op: Op, target: Target, support: Support, *, corroboration: Corroboration
) -> Write:
    _require(conn)
    name = "add_support"
    code = _check_supports(conn, [support], target.kind)
    if code:
        return _refuse(conn, op, name, target, code)
    if target.kind == "edge":
        cur = _lock_edge(conn, target.id)
        if cur is None:
            return _refuse(conn, op, name, target, "unknown_target")
        added = _add_supports(conn, op, target, [support])
        after, codes = _settle(conn, op, cur, corroboration)
        g, basis = grade(facts(conn, target), corroboration=corroboration)
        codes = ["supported" if added else "exists", *codes]
        _journal(conn, op, name, target, codes, _edge_state(cur), _edge_state(after))
        return Write(True, target.id, False, tuple(codes), g, basis)
    exists = conn.execute(
        "SELECT 1 FROM perception.node WHERE id = %s"
        if target.kind == "node"
        else "SELECT 1 FROM perception.facet WHERE id = %s AND upper_inf(sys)",
        (target.id,),
    ).fetchone()
    if not exists:
        return _refuse(conn, op, name, target, "unknown_target")
    _lock(conn, target.kind, target.id)
    added = _add_supports(conn, op, target, [support])
    codes = ("supported" if added else "exists",)
    _journal(conn, op, name, target, codes)
    return Write(True, target.id, False, codes)


def retract(
    conn: psycopg.Connection, op: Op, edge_id: UUID, *, outside_context: bool, under_read: bytes | None
) -> Write:
    """V12. `outside_context`: the turn's context holds outside text; `under_read`: the observation under
    read in that turn (None when none is)."""
    _require(conn)
    name = "retract"
    target = Target("edge", edge_id)
    cur = _lock_edge(conn, edge_id)
    if cur is None:
        return _refuse(conn, op, name, target, "unknown_edge")
    if cur.status == "retracted" and cur.made_by == "model":
        _journal(conn, op, name, target, ("exists",))
        return Write(True, edge_id, False, ("exists",), cast(Grade, cur.grade))
    if cur.made_by != "model" or cur.grade != "hypothesis" or cur.status != "live":
        return _refuse(conn, op, name, target, "not_yours")
    if outside_context:
        observations = {s.observation_id for s in facts(conn, target)}
        if under_read is None or observations - {under_read}:
            return _refuse(conn, op, name, target, "not_in_scope")
    after = _write_edge(conn, op, cur, _Edge(**{**cur.__dict__, "status": "retracted"}))
    _journal(conn, op, name, target, ("retracted",), _edge_state(cur), _edge_state(after))
    return Write(True, edge_id, False, ("retracted",), cast(Grade, cur.grade))


# -- same_as -----------------------------------------------------------------------------------------------


def _cluster_facets(conn: psycopg.Connection, node_id: UUID) -> list[tuple[str, str, str, str, UUID]]:
    """(name, issuer, value_norm, strength, facet id) of the live facets of the node's cluster."""
    rows = conn.execute(
        "SELECT f.name, f.issuer, f.value_norm, f.strength, f.id FROM perception.facet f "
        "JOIN perception.node n ON n.id = f.node_id "
        "WHERE upper_inf(f.sys) "
        "AND n.canonical_id = (SELECT canonical_id FROM perception.node WHERE id = %s)",
        (node_id,),
    ).fetchall()
    return [(r[0], r[1], r[2], r[3], r[4]) for r in rows]


def _key_span(conn: psycopg.Connection, facet_id: UUID) -> tuple[bytes, bytes] | None:
    """A support of the facet on a span that is not a reading: (observation id, segment id)."""
    row = conn.execute(
        "SELECT s.observation_id, s.segment_id FROM perception.support s "
        "JOIN perception.segment g ON g.id = s.segment_id "
        "JOIN perception.part p ON p.observation_id = g.observation_id AND p.part_id = g.part_id "
        "WHERE s.target_kind = 'facet' AND s.target_id = %s AND p.fidelity <> 'reading' AND NOT s.as_read "
        "ORDER BY s.id LIMIT 1",
        (facet_id,),
    ).fetchone()
    return (bytes(row[0]), bytes(row[1])) if row else None


def _owner_said(conn: psycopg.Connection, facet_id: UUID) -> bool:
    row = conn.execute(
        "SELECT 1 FROM perception.support WHERE target_kind = 'facet' AND target_id = %s AND kind = 'owner' "
        "AND verdict IS DISTINCT FROM 'no' "
        "LIMIT 1",
        (facet_id,),
    ).fetchone()
    return row is not None


def _shared_key(conn: psycopg.Connection, a: UUID, b: UUID) -> tuple[str, tuple[bytes, bytes] | None]:
    """('conflict', None), ('shared', the key's span) or ('none', None)."""
    fa, fb = _cluster_facets(conn, a), _cluster_facets(conn, b)

    def keys(fs: Sequence[tuple[str, str, str, str, UUID]]) -> dict[tuple[str, str], set[str]]:
        out: dict[tuple[str, str], set[str]] = {}
        for n, i, v, strength, _ in fs:
            if strength == "key":
                out.setdefault((n, i), set()).add(v)
        return out

    ka, kb = keys(fa), keys(fb)
    for kind in ka.keys() & kb.keys():
        if not ka[kind] & kb[kind]:
            return "conflict", None
    for held, other in ((ka, fb), (kb, fa)):
        for n, i, v, _, facet_id in other:
            if v in held.get((n, i), set()):
                span = _key_span(conn, facet_id)
                if span is not None:
                    return "shared", span
    return "none", None


def propose_same_as(
    conn: psycopg.Connection,
    op: Op,
    a: UUID,
    b: UUID,
    *,
    supports: Sequence[Support],
    corroboration: Corroboration,
    reason: str | None = None,
) -> Write:
    _require(conn)
    name = "propose_same_as"
    refused = {"state": "refused"}
    if op.actor not in MAKERS:
        return _refuse(conn, op, name, None, "bad_actor", **refused)
    if a == b:
        return _refuse(conn, op, name, None, "self_edge", **refused)
    nodes = _nodes(conn, a, b)
    if len(nodes) != 2:
        return _refuse(conn, op, name, None, "unknown_node", **refused)
    if nodes[a][0] != "entity" or nodes[b][0] != "entity":
        return _refuse(conn, op, name, None, "not_entity", **refused)
    if not supports:
        return _refuse(conn, op, name, None, "no_support", **refused)
    code = _check_supports(conn, supports)
    if code:
        return _refuse(conn, op, name, None, code, **refused)
    lo, hi = sorted((a, b))
    _relation_lock(conn, lo, hi, SAME_AS, None)
    _lock(conn, "canonical")
    edge_id = _edge_of(conn, lo, hi, SAME_AS, None)
    cur = _current_edge(conn, edge_id) if edge_id else None
    if cur is not None and cur.status == "rejected":
        return _refuse(conn, op, name, Target("edge", cur.edge_id), "edge_rejected", **refused)
    if cur is not None and cur.status == "live":  # accepted before: the same answer again
        target = Target("edge", cur.edge_id)
        _add_supports(conn, op, target, supports)
        _journal(conn, op, name, target, ("exists",))
        g, basis = grade(facts(conn, target), corroboration=corroboration)
        return Write(True, cur.edge_id, False, ("exists",), g, basis, state="accepted_by_key")
    nodes = _nodes(conn, a, b)  # afresh, under the lock
    if nodes[a][1] == nodes[b][1]:
        return _refuse(conn, op, name, None, "already_same", **refused)
    verdict, span = _shared_key(conn, a, b)
    if verdict == "conflict":
        return _refuse(conn, op, name, None, "conflicting_keys", **refused)
    edge_id = cur.edge_id if cur else uuid4()
    target = Target("edge", edge_id)
    all_supports = list(supports)
    if span is not None:
        all_supports.append(Support("key_match", "code", span[0], span[1], slot="key"))
    _add_supports(conn, op, target, all_supports)
    status = "live" if span is not None else "proposed"
    if cur is None:
        g, basis = grade(facts(conn, target), corroboration=corroboration)
        new = _Edge(
            edge_id, 1, lo, hi, SAME_AS, None, op.actor, op.agent, g, confirmed_by(g, basis), status, reason,
            None, True,
        )  # fmt: skip
        after = _write_edge(conn, op, None, new)
        codes = ["created", status]
    else:
        after, settled = _settle(conn, op, cur, corroboration, "live" if span is not None else "proposed")
        codes = ["exists", *settled]
    if after.status == "live":
        _recompute_canonical(conn, [a, b])
    state = "accepted_by_key" if after.status == "live" else "proposed"
    _journal(conn, op, name, target, codes, _edge_state(cur), _edge_state(after))
    g, basis = grade(facts(conn, target), corroboration=corroboration)
    return Write(True, edge_id, cur is None, tuple(codes), g, basis, state=state)


def split_same_as(conn: psycopg.Connection, op: Op, edge_id: UUID, *, answer: bytes) -> Write:
    """The owner's no to a live `same_as` edge (see the module docstring). `answer`: the id of the
    `owner_proven` observation that says so."""
    _require(conn)
    name = "split_same_as"
    target = Target("edge", edge_id)
    if op.actor != "owner":
        return _refuse(conn, op, name, target, "bad_actor")
    row = conn.execute("SELECT trust FROM perception.observation WHERE id = %s", (answer,)).fetchone()
    if row is None:
        return _refuse(conn, op, name, target, "observation_missing")
    if row[0] != "owner_proven":
        return _refuse(conn, op, name, target, "owner_not_proven")
    _lock(conn, "canonical")
    cur = _lock_edge(conn, edge_id)
    if cur is None:
        return _refuse(conn, op, name, target, "unknown_edge")
    if cur.type != SAME_AS:
        return _refuse(conn, op, name, target, "not_same_as")
    if cur.status == "rejected":
        _journal(conn, op, name, target, ("exists",))
        return Write(True, edge_id, False, ("exists",), cast(Grade, cur.grade), state="rejected")
    if cur.status != "live":
        return _refuse(conn, op, name, target, "not_live")
    _add_supports(conn, op, target, [Support("owner", "owner", answer, verdict="no")])
    after = _write_edge(conn, op, cur, _Edge(**{**cur.__dict__, "status": "rejected"}))
    _recompute_canonical(conn, [cur.from_id, cur.to_id])
    _journal(conn, op, name, target, ("split",), _edge_state(cur), _edge_state(after))
    return Write(True, edge_id, False, ("split",), cast(Grade, cur.grade), state="rejected")


def owner_verdict(
    conn: psycopg.Connection, op: Op, edge_id: UUID, support: Support, *, corroboration: Corroboration
) -> Write:
    """The owner's yes or no on an edge (an answer or a correction): `support` is an `owner` support with
    its `verdict`, from the `owner_proven` observation that says so. A yes confirms the edge (`confirmed` by
    the owner) and accepts a proposed `same_as`; a no rejects the edge (`status = rejected`, kept so it is not
    proposed again) and splits a live `same_as`. Both rest on the support alone: erasing the answer and
    regrading (`regrade`) restores what the edge was before (`_owner_status`). `state` is the edge's status
    after the verdict."""
    _require(conn)
    name = "owner_verdict"
    target = Target("edge", edge_id)
    if op.actor != "owner" or support.kind != "owner" or support.verdict not in VERDICTS:
        return _refuse(conn, op, name, target, "bad_actor")
    code = _check_supports(conn, [support])
    if code:
        return _refuse(conn, op, name, target, code)
    if cur := _lock_edge(conn, edge_id):
        if cur.type == SAME_AS:
            _lock(conn, "canonical")
    if cur is None:
        return _refuse(conn, op, name, target, "unknown_edge")
    if cur.status == "retracted":
        return _refuse(conn, op, name, target, "not_live")
    added = _add_supports(conn, op, target, [support])
    after, codes = _settle(conn, op, cur, corroboration)
    if cur.type == SAME_AS and (cur.status == "live") != (after.status == "live"):
        _recompute_canonical(conn, [cur.from_id, cur.to_id])
    codes = ["supported" if added else "exists", *codes]
    g, basis = grade(facts(conn, target), corroboration=corroboration)
    _journal(conn, op, name, target, codes, _edge_state(cur), _edge_state(after))
    return Write(True, edge_id, False, tuple(codes), g, basis, state=after.status)


NODE_STATUS = ("provisional", "confirmed", "retired")


def settle_node(conn: psycopg.Connection, op: Op, node_id: UUID) -> Write:
    """A node's status from the owner's verdicts on it: `confirmed` while an owner yes (or attestation)
    support stands, `retired` while an owner no does (a no wins), else `provisional` (the one tap on a
    matter, M6). Recomputable, so an erased answer leaves the status it found. `state` is the status."""
    _require(conn)
    _lock(conn, "node", node_id)
    row = conn.execute("SELECT status FROM perception.node WHERE id = %s", (node_id,)).fetchone()
    if row is None:
        return Write(True, node_id, codes=("absent",))
    verdicts = {
        r[0] or "yes"
        for r in conn.execute(
            "SELECT s.verdict FROM perception.support s JOIN perception.observation o "
            "ON o.id = s.observation_id WHERE s.target_kind = 'node' AND s.target_id = %s "
            "AND s.kind = 'owner' AND s.added_by = 'owner' AND o.trust = 'owner_proven'",
            (node_id,),
        ).fetchall()
    }
    status = "retired" if "no" in verdicts else "confirmed" if "yes" in verdicts else "provisional"
    if status == row[0]:
        return Write(True, node_id, state=status)
    conn.execute("UPDATE perception.node SET status = %s WHERE id = %s", (status, node_id))
    _journal(conn, op, "settle_node", Target("node", node_id), (status,))
    return Write(True, node_id, False, (status,), state=status)


def _component(conn: psycopg.Connection, node_id: UUID) -> list[UUID]:
    rows = conn.execute(
        """
        WITH RECURSIVE c(id) AS (
            SELECT id FROM perception.node WHERE id = %s
            UNION
            SELECT CASE WHEN e.from_id = c.id THEN e.to_id ELSE e.from_id END
            FROM perception.edge e JOIN c ON e.from_id = c.id OR e.to_id = c.id
            WHERE e.type = 'same_as' AND e.status = 'live' AND upper_inf(e.sys)
        )
        SELECT id FROM c
        """,
        (node_id,),
    ).fetchall()
    return [r[0] for r in rows]


def _recompute_canonical(conn: psycopg.Connection, seeds: Iterable[UUID]) -> None:
    """Each cluster's canonical node is its oldest (then smallest id), over live `same_as` edges; the
    clusters the seeds belong to and the ones they belonged to are recomputed, so a split restores the
    earlier world."""
    _lock(conn, "canonical")
    seeds = list(seeds)
    rows = conn.execute(
        "SELECT id FROM perception.node WHERE id = ANY(%s) OR canonical_id IN "
        "(SELECT canonical_id FROM perception.node WHERE id = ANY(%s)) ORDER BY id",
        (seeds, seeds),
    ).fetchall()
    done: set[UUID] = set()
    for (node_id,) in rows:
        if node_id in done:
            continue
        members = _component(conn, node_id)
        if not members:
            continue
        conn.execute(
            "UPDATE perception.node SET canonical_id = c.id FROM (SELECT id FROM perception.node "
            "WHERE id = ANY(%s) ORDER BY created_at, id LIMIT 1) c "
            "WHERE perception.node.id = ANY(%s) AND perception.node.canonical_id <> c.id",
            (members, members),
        )
        done.update(members)


# -- regrade -----------------------------------------------------------------------------------------------


def regrade(
    conn: psycopg.Connection, target: Target, op: Op | None = None, *, corroboration: Corroboration
) -> Write:
    """Recompute `target` from its remaining supports (see the module docstring). Codes: `deleted`,
    `expired_unconfirmed`, `grade_up`, `grade_down`, `confirmer_changed`, or none when nothing moved."""
    _require(conn)
    op = op or Op("code")
    if target.kind == "edge":
        return _regrade_edge(conn, op, target, corroboration)
    if target.kind == "facet":
        return _regrade_facet(conn, op, target)
    return _regrade_node(conn, op, target)


def _has_supports(conn: psycopg.Connection, target: Target) -> bool:
    row = conn.execute(
        "SELECT 1 FROM perception.support WHERE target_kind = %s AND target_id = %s LIMIT 1",
        (target.kind, target.id),
    ).fetchone()
    return row is not None


def _regrade_edge(conn: psycopg.Connection, op: Op, target: Target, corroboration: Corroboration) -> Write:
    cur = _lock_edge(conn, target.id)
    if cur is None:
        gone = conn.execute("SELECT 1 FROM perception.edge WHERE edge_id = %s", (target.id,)).fetchone()
        if gone is None:
            return Write(True, target.id, codes=("absent",))
    if not _has_supports(conn, target):
        ends = conn.execute(
            "SELECT from_id, to_id, type FROM perception.edge WHERE edge_id = %s LIMIT 1", (target.id,)
        ).fetchone()
        _erase(conn, "DELETE FROM perception.edge WHERE edge_id = %s", (target.id,))
        if ends is not None and ends[2] == SAME_AS:
            _recompute_canonical(conn, [ends[0], ends[1]])
        _journal(conn, op, "regrade", target, ("deleted",), _edge_state(cur))
        return Write(True, target.id, codes=("deleted",))
    if cur is None:  # every version closed and supports remain: nothing current to regrade
        return Write(True, target.id)
    after, codes = _settle(conn, op, cur, corroboration)
    g, basis = grade(facts(conn, target), corroboration=corroboration)
    if codes:
        if cur.type == SAME_AS and (cur.status == "live") != (after.status == "live"):
            _recompute_canonical(conn, [cur.from_id, cur.to_id])
        _journal(conn, op, "regrade", target, codes, _edge_state(cur), _edge_state(after))
    return Write(True, target.id, False, tuple(codes), g, basis)


def _regrade_facet(conn: psycopg.Connection, op: Op, target: Target) -> Write:
    row = conn.execute(
        "SELECT node_id, name, issuer, value_norm FROM perception.facet WHERE id = %s LIMIT 1", (target.id,)
    ).fetchone()
    if row is None:
        return Write(True, target.id, codes=("absent",))
    _lock(conn, "facet", *row)
    if _has_supports(conn, target):
        return Write(True, target.id)
    _erase(conn, "DELETE FROM perception.facet WHERE id = %s", (target.id,))
    _journal(conn, op, "regrade", target, ("deleted",))
    return Write(True, target.id, codes=("deleted",))


def _regrade_node(conn: psycopg.Connection, op: Op, target: Target) -> Write:
    _lock(conn, "node", target.id)
    if not _nodes(conn, target.id):
        return Write(True, target.id, codes=("absent",))
    live = conn.execute(
        "SELECT 1 FROM perception.edge WHERE (from_id = %s OR to_id = %s) AND upper_inf(sys) "
        "AND status = 'live' LIMIT 1",
        (target.id, target.id),
    ).fetchone()
    if live is not None or _has_supports(conn, target):
        return Write(True, target.id)
    _lock(conn, "canonical")
    cluster = [
        r[0]
        for r in conn.execute(
            "SELECT id FROM perception.node WHERE id <> %s AND canonical_id = "
            "(SELECT canonical_id FROM perception.node WHERE id = %s)",
            (target.id, target.id),
        ).fetchall()
    ]
    # the supports of what the node's deletion cascades to: its facets and every version of its edges
    conn.execute(
        "DELETE FROM perception.support WHERE (target_kind = 'facet' AND target_id IN "
        "(SELECT id FROM perception.facet WHERE node_id = %s)) OR (target_kind = 'edge' AND target_id IN "
        "(SELECT edge_id FROM perception.edge WHERE from_id = %s OR to_id = %s))",
        (target.id, target.id, target.id),
    )
    _erase(conn, "DELETE FROM perception.node WHERE id = %s", (target.id,))
    if cluster:
        _recompute_canonical(conn, cluster)
    _journal(conn, op, "regrade", target, ("deleted",))
    return Write(True, target.id, codes=("deleted",))
