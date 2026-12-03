"""The graph's write primitives on a real store: idempotent nodes, facets and the one live holder of a key,
edges as relations whose grade is computed from their supports, one version per edge per transaction,
retraction (V12), same_as proposals and acceptance by key (V13), regrade after erasure and expiry (spec 3.3
step 4, 3.4), the journal, and two transactions writing one edge."""

import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql

from pisa.perception.store import graph
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.gate import Verdict
from pisa.perception.store.graph import FacetSpec, Op, Support, Target
from pisa.perception.store.ingest import ingest
from pisa.perception.store.migrate import migrate
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET, fresh

MAIL, CHAT, COURIER, CAL, CAL_UPDATE = (
    "a_order_mail",
    "b_chat_turn",
    "g_courier_status",
    "c_calendar_event",
    "c_calendar_update",
)


def passes(_obs: Any) -> Verdict:
    return Verdict(True, (), {}, ())


@pytest.fixture
def store_url(test_database_url: str) -> Iterator[str]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_graph"
    with psycopg.connect(admin, autocommit=True) as conn:
        drop_database(conn, name)
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = urlunparse(parsed._replace(path=f"/{name}"))
    migrate(url)
    yield url
    with psycopg.connect(admin, autocommit=True) as conn:
        drop_database(conn, name)


@pytest.fixture
def conn(store_url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(store_url, autocommit=True) as c:
        yield c


@pytest.fixture
def obs(conn: psycopg.Connection, tmp_path: Path) -> dict[str, bytes]:
    """The examples without blob parts, ingested: name -> observation id."""
    blobs = BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)
    out: dict[str, bytes] = {}
    for name in (MAIL, CHAT, COURIER, CAL, CAL_UPDATE):
        result = ingest(conn, fresh(name), gate=passes, blobs=blobs)
        assert result.status in ("inserted", "revised")
        out[name] = bytes.fromhex(result.observation_id.removeprefix("sha256:"))
    return out


def seg(conn: psycopg.Connection, observation: bytes, idx: int = 0) -> bytes:
    row = conn.execute(
        "SELECT id FROM perception.segment WHERE observation_id = %s ORDER BY idx OFFSET %s LIMIT 1",
        (observation, idx),
    ).fetchone()
    assert row is not None
    return bytes(row[0])


def ev(conn: psycopg.Connection, observation: bytes, idx: int = 0, by: str = "model") -> Support:
    return Support("evidence", by, observation, seg(conn, observation, idx))


MODEL = Op("model", tool="graph.create_edge", turn_id=uuid4())


def model_op() -> Op:
    return Op("model", tool="graph.create_edge", turn_id=uuid4())


def node(
    conn: psycopg.Connection, o: bytes, idx: int, type_: str = "org", cls: str = "entity", **kw: Any
) -> UUID:
    w = graph.create_node(conn, kw.pop("op", MODEL), type=type_, cls=cls, supports=[ev(conn, o, idx)], **kw)
    assert w.accepted and w.target_id is not None, w.codes
    return w.target_id


def versions(conn: psycopg.Connection, edge_id: UUID) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT ver, grade, confirmed_by, status, upper_inf(sys), lower(sys), upper(sys) "
        "FROM perception.edge WHERE edge_id = %s ORDER BY ver",
        (edge_id,),
    ).fetchall()


def journal(conn: psycopg.Connection) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT op, actor, tool, target_kind, target_id, codes FROM perception.change_log "
        "WHERE op <> 'ingest' ORDER BY seq"
    ).fetchall()


def erase(conn: psycopg.Connection, observation: bytes) -> None:
    with conn.transaction():
        conn.execute("SET LOCAL perception.erasing = on")
        conn.execute("DELETE FROM perception.observation WHERE id = %s", (observation,))


# -- the transaction rule ---------------------------------------------------------------------------------


def test_a_primitive_refuses_to_run_outside_a_transaction(
    conn: psycopg.Connection, obs: dict[str, bytes]
) -> None:
    with pytest.raises(graph.NotInTransaction):
        graph.create_node(conn, MODEL, type="org", cls="entity", supports=[ev(conn, obs[MAIL])])
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        with pytest.raises(graph.NotInTransaction):
            graph.create_node(conn, MODEL, type="org", cls="entity", supports=[ev(conn, obs[MAIL])])


# -- nodes and facets ---------------------------------------------------------------------------------------


def test_the_same_node_twice_is_one_node(conn: psycopg.Connection, obs: dict[str, bytes]) -> None:
    key = FacetSpec("order_number", "LO-48213", "key", supports=(ev(conn, obs[MAIL], 2),))
    with conn.transaction():
        first = graph.create_node(
            conn,
            MODEL,
            type="event.order_placed",
            cls="event",
            supports=[ev(conn, obs[MAIL], 2)],
            facets=[key],
        )
    with conn.transaction():
        again = graph.create_node(
            conn,
            model_op(),
            type="event.order_placed",
            cls="event",
            supports=[ev(conn, obs[MAIL], 2)],
            facets=[key],
        )
    assert first.created and not again.created and again.target_id == first.target_id
    assert [f.codes for f in again.facets] == [("exists",)]
    # another evidence set is another creation
    with conn.transaction():
        other = graph.create_node(
            conn, MODEL, type="event.order_placed", cls="event", supports=[ev(conn, obs[MAIL], 1)]
        )
    assert other.created and other.target_id != first.target_id
    counts = conn.execute(
        "SELECT (SELECT count(*) FROM perception.node), (SELECT count(*) FROM perception.facet), "
        "(SELECT count(*) FROM perception.support WHERE target_kind = 'node')"
    ).fetchone()
    assert counts == (2, 1, 2)
    row = conn.execute(
        "SELECT made_by, status, canonical_id = id FROM perception.node WHERE id = %s", (first.target_id,)
    )
    assert row.fetchone() == ("model", "provisional", True)


def test_a_node_needs_a_support_and_a_known_class(conn: psycopg.Connection, obs: dict[str, bytes]) -> None:
    with conn.transaction():
        assert graph.create_node(conn, MODEL, type="org", cls="entity", supports=[]).codes == ("no_support",)
        assert graph.create_node(
            conn, MODEL, type="org", cls="thing", supports=[ev(conn, obs[MAIL])]
        ).codes == ("bad_class",)
        wrong = Support("evidence", "model", obs[CHAT], seg(conn, obs[MAIL]))
        assert graph.create_node(conn, MODEL, type="org", cls="entity", supports=[wrong]).codes == (
            "segment_mismatch",
        )
    assert conn.execute("SELECT count(*) FROM perception.node").fetchone() == (0,)
    assert [r[5] for r in journal(conn)] == [["no_support"], ["bad_class"], ["segment_mismatch"]]


def test_a_live_key_has_one_holder(conn: psycopg.Connection, obs: dict[str, bytes]) -> None:
    with conn.transaction():
        a = node(conn, obs[MAIL], 1)
        b = node(conn, obs[COURIER], 0)
        key = FacetSpec("order_number", "LO-48213", "key", supports=(ev(conn, obs[MAIL], 2, "code"),))
        held = graph.add_facet(conn, Op("code"), a, key)
        refused = graph.add_facet(conn, Op("code"), b, key)
        again = graph.add_facet(conn, Op("code"), a, key)
    assert held.created and refused.codes == ("key_conflict",) and refused.holder == a
    assert not again.created and again.target_id == held.target_id
    assert conn.execute("SELECT count(*) FROM perception.facet").fetchone() == (1,)
    assert ("add_facet", "code", None, "node", b, ["key_conflict"]) in journal(conn)


# -- edges --------------------------------------------------------------------------------------------------


def test_a_model_edge_is_a_hypothesis_and_one_relation_gathers_its_evidence(
    conn: psycopg.Connection, obs: dict[str, bytes]
) -> None:
    with conn.transaction():
        e, m = (
            node(conn, obs[MAIL], 2, "event.order_placed", "event"),
            node(conn, obs[MAIL], 1, "matter.purchase", "matter"),
        )
    with conn.transaction():
        first = graph.create_edge(
            conn,
            MODEL,
            from_id=e,
            to_id=m,
            type="part_of",
            supports=[ev(conn, obs[MAIL], 2)],
            corroboration="strict",
        )
    assert first.created and (first.grade, first.basis) == ("hypothesis", ("evidence",))
    with conn.transaction():  # the same call again
        same = graph.create_edge(
            conn,
            MODEL,
            from_id=e,
            to_id=m,
            type="part_of",
            supports=[ev(conn, obs[MAIL], 2)],
            corroboration="strict",
        )
    assert not same.created and same.codes == ("exists",) and same.target_id == first.target_id
    with conn.transaction():  # another model call, on another source: models alone never corroborate
        other = graph.create_edge(
            conn,
            model_op(),
            from_id=e,
            to_id=m,
            type="part_of",
            supports=[ev(conn, obs[CHAT])],
            corroboration="strict",
        )
    assert other.codes == ("supported",) and other.grade == "hypothesis"
    assert first.target_id is not None
    with conn.transaction():  # code's own evidence from an independent source corroborates
        code = graph.add_support(
            conn,
            Op("code"),
            Target("edge", first.target_id),
            ev(conn, obs[COURIER], 0, "code"),
            corroboration="strict",
        )
    assert code.codes == ("supported", "grade_up") and code.grade == "corroborated"
    rows = versions(conn, first.target_id)
    assert [(r[0], r[1], r[4]) for r in rows] == [(1, "hypothesis", False), (2, "corroborated", True)]
    assert rows[0][6] == rows[1][5]  # the closed version ends where the next begins


def test_code_adding_its_key_match_in_the_same_transaction_writes_one_version(
    conn: psycopg.Connection, obs: dict[str, bytes]
) -> None:
    """Spec 4.1's second example: the model's edge comes out confirmed because code adds its key match in the
    same transaction; the transaction leaves one version."""
    with conn.transaction():
        e, m = (
            node(conn, obs[MAIL], 2, "event.order_placed", "event"),
            node(conn, obs[MAIL], 1, "matter.purchase", "matter"),
        )
    with conn.transaction():
        made = graph.create_edge(
            conn,
            MODEL,
            from_id=e,
            to_id=m,
            type="part_of",
            supports=[ev(conn, obs[MAIL], 2)],
            corroboration="strict",
        )
        assert made.target_id is not None
        key = Support("key_match", "code", obs[MAIL], seg(conn, obs[MAIL], 2), slot="key")
        matched = graph.add_support(
            conn, Op("code"), Target("edge", made.target_id), key, corroboration="strict"
        )
    assert (matched.grade, matched.basis) == ("confirmed", ("evidence", "key_match"))
    assert [r[:4] for r in versions(conn, made.target_id)] == [(1, "confirmed", "key", "live")]
    # later transactions close it and insert the next version as usual; one that moves nothing writes none
    with conn.transaction():
        conn.execute("UPDATE perception.support SET state = 'expired' WHERE kind = 'key_match'")
        same = graph.add_support(
            conn,
            Op("code"),
            Target("edge", made.target_id),
            ev(conn, obs[CHAT], 0, "code"),
            corroboration="strict",
        )
    assert same.codes == ("supported",) and same.grade == "confirmed"
    with conn.transaction():
        conn.execute("DELETE FROM perception.support WHERE kind = 'key_match'")
        down = graph.regrade(conn, Target("edge", made.target_id), corroboration="strict")
    assert down.codes == ("grade_down",) and down.grade == "corroborated"
    assert [r[:5] for r in versions(conn, made.target_id)] == [
        (1, "confirmed", "key", "live", False),
        (2, "corroborated", None, "live", True),
    ]


def test_the_guard_refuses_a_second_version_or_a_close_in_one_transaction(
    conn: psycopg.Connection, obs: dict[str, bytes]
) -> None:
    with conn.transaction():
        a, b = node(conn, obs[MAIL], 1), node(conn, obs[CHAT], 0)
        w = graph.create_edge(
            conn,
            MODEL,
            from_id=a,
            to_id=b,
            type="related_to",
            label="x",
            supports=[ev(conn, obs[MAIL], 1)],
            corroboration="strict",
        )
    assert w.target_id is not None
    with pytest.raises(psycopg.errors.RaiseException, match="one version per transaction"):
        with conn.transaction():
            conn.execute(
                "UPDATE perception.edge SET sys = tstzrange(lower(sys), now()) WHERE edge_id = %s",
                (w.target_id,),
            )
            conn.execute(
                "INSERT INTO perception.edge (edge_id, ver, from_id, to_id, type, made_by, grade, op_id) "
                "VALUES (%s, 2, %s, %s, 'related_to', 'model', 'hypothesis', %s)",
                (w.target_id, a, b, uuid4()),
            )
            conn.execute(
                "UPDATE perception.edge SET sys = tstzrange(lower(sys), clock_timestamp()) "
                "WHERE edge_id = %s AND ver = 2",
                (w.target_id,),
            )
    with pytest.raises(psycopg.errors.RaiseException, match="one version per transaction"):
        with conn.transaction():
            conn.execute(
                "INSERT INTO perception.edge (edge_id, ver, from_id, to_id, type, made_by, grade, op_id) "
                "VALUES (%s, 1, %s, %s, 'related_to', 'model', 'hypothesis', %s)",
                (uuid4(), a, b, uuid4()),
            )
            conn.execute(
                "UPDATE perception.edge SET to_id = %s "
                "WHERE ver = 1 AND to_id = %s AND tx = pg_current_xact_id()",
                (a, b),
            )
    assert [r[0] for r in versions(conn, w.target_id)] == [1]


def test_edge_refusals(conn: psycopg.Connection, obs: dict[str, bytes]) -> None:
    with conn.transaction():
        a, b = node(conn, obs[MAIL], 1), node(conn, obs[CHAT], 0)
        e = ev(conn, obs[MAIL], 1)
        cases = {
            "self_edge": dict(from_id=a, to_id=a, type="related_to", supports=[e]),
            "unknown_node": dict(from_id=a, to_id=uuid4(), type="related_to", supports=[e]),
            "same_as_by_proposal": dict(from_id=a, to_id=b, type="same_as", supports=[e]),
            "no_support": dict(from_id=a, to_id=b, type="related_to", supports=[]),
            "support_not_allowed": dict(
                from_id=a,
                to_id=b,
                type="related_to",
                supports=[Support("key_match", "model", obs[MAIL], e.segment_id)],
            ),
            "owner_not_proven": dict(
                from_id=a,
                to_id=b,
                type="related_to",
                supports=[Support("owner", "owner", obs[MAIL], e.segment_id)],
            ),
        }
        for code, kw in cases.items():
            assert graph.create_edge(conn, MODEL, **kw, corroboration="strict").codes == (code,), code
        # an instruction is evidence for nothing: an edge on it alone is not written
        conn.execute("UPDATE perception.segment SET instruction = true WHERE id = %s", (e.segment_id,))
        assert graph.create_edge(
            conn, MODEL, from_id=a, to_id=b, type="related_to", supports=[e], corroboration="strict"
        ).codes == ("no_support_counts",)
        owner_edge = graph.create_edge(
            conn,
            Op("owner"),
            from_id=a,
            to_id=b,
            type="role",
            supports=[ev(conn, obs[CHAT], 0, "owner")],
            corroboration="strict",
        )
        assert owner_edge.codes == ("owner_support_missing",)
    assert conn.execute("SELECT count(*) FROM perception.edge").fetchone() == (0,)
    assert conn.execute("SELECT count(*) FROM perception.support WHERE target_kind = 'edge'").fetchone() == (
        0,
    )


def test_the_owners_answer_confirms_and_a_rejected_edge_is_not_written_again(
    conn: psycopg.Connection, obs: dict[str, bytes]
) -> None:
    with conn.transaction():
        a, b = node(conn, obs[MAIL], 1), node(conn, obs[CHAT], 0)
        answer = Support("owner", "owner", obs[CHAT], seg(conn, obs[CHAT]))
        w = graph.create_edge(
            conn,
            Op("owner"),
            from_id=a,
            to_id=b,
            type="role",
            label="counterpart",
            supports=[answer],
            corroboration="strict",
        )
    assert (w.grade, w.basis) == ("confirmed", ("owner",))
    assert versions(conn, w.target_id)[0][:4] == (1, "confirmed", "owner", "live")  # type: ignore[arg-type]
    with (
        conn.transaction()
    ):  # the owner's no, written as a version by hand (M6 writes it through its own path)
        conn.execute(
            "UPDATE perception.edge SET sys = tstzrange(lower(sys), now()) WHERE edge_id = %s",
            (w.target_id,),
        )
        conn.execute(
            "INSERT INTO perception.edge (edge_id, ver, from_id, to_id, type, label, made_by, grade, status, "
            "op_id) "
            "VALUES (%s, 2, %s, %s, 'role', 'counterpart', 'owner', 'hypothesis', 'rejected', %s)",
            (w.target_id, a, b, uuid4()),
        )
    with conn.transaction():
        again = graph.create_edge(
            conn,
            MODEL,
            from_id=a,
            to_id=b,
            type="role",
            label="counterpart",
            supports=[ev(conn, obs[MAIL], 1)],
            corroboration="strict",
        )
    assert again.codes == ("edge_rejected",)
    assert len(versions(conn, w.target_id)) == 2  # type: ignore[arg-type]


# -- retract ------------------------------------------------------------------------------------------------


def test_retract_takes_back_only_a_live_model_hypothesis_in_scope(
    conn: psycopg.Connection, obs: dict[str, bytes]
) -> None:
    with conn.transaction():
        a, b, c = node(conn, obs[MAIL], 1), node(conn, obs[CHAT], 0), node(conn, obs[COURIER], 0)
        mine = graph.create_edge(
            conn,
            MODEL,
            from_id=a,
            to_id=b,
            type="related_to",
            label="x",
            supports=[ev(conn, obs[MAIL], 1)],
            corroboration="strict",
        )
        wide = graph.create_edge(
            conn,
            MODEL,
            from_id=a,
            to_id=c,
            type="related_to",
            label="y",
            supports=[ev(conn, obs[MAIL], 1), ev(conn, obs[COURIER], 0)],
            corroboration="strict",
        )
        coded = graph.create_edge(
            conn,
            Op("code"),
            from_id=b,
            to_id=c,
            type="contains",
            supports=[ev(conn, obs[CHAT], 0, "code")],
            corroboration="strict",
        )
    assert mine.target_id and wide.target_id and coded.target_id
    with conn.transaction():
        assert graph.retract(conn, MODEL, coded.target_id, outside_context=False, under_read=None).codes == (
            "not_yours",
        )
        assert graph.retract(
            conn, MODEL, wide.target_id, outside_context=True, under_read=obs[MAIL]
        ).codes == ("not_in_scope",)
        assert graph.retract(conn, MODEL, uuid4(), outside_context=False, under_read=None).codes == (
            "unknown_edge",
        )
        done = graph.retract(conn, MODEL, mine.target_id, outside_context=True, under_read=obs[MAIL])
    assert done.accepted and done.codes == ("retracted",)
    assert [(r[0], r[3], r[4]) for r in versions(conn, mine.target_id)] == [
        (1, "live", False),
        (2, "retracted", True),
    ]
    with conn.transaction():
        assert graph.retract(conn, MODEL, mine.target_id, outside_context=False, under_read=None).codes == (
            "exists",
        )
        # corroborated is no longer the model's to take back
        graph.add_support(
            conn,
            Op("code"),
            Target("edge", wide.target_id),
            ev(conn, obs[CHAT], 0, "code"),
            corroboration="strict",
        )
    with conn.transaction():
        assert graph.retract(conn, MODEL, wide.target_id, outside_context=False, under_read=None).codes == (
            "not_yours",
        )


# -- same_as ------------------------------------------------------------------------------------------------


def test_same_as_is_a_proposal_unless_a_hard_key_is_shared(
    conn: psycopg.Connection, obs: dict[str, bytes]
) -> None:
    op = Op("model", tool="graph.propose_merge", turn_id=uuid4())
    with conn.transaction():
        a, b = node(conn, obs[MAIL], 1), node(conn, obs[COURIER], 0)
        proposal = graph.propose_same_as(
            conn, op, a, b, supports=[ev(conn, obs[COURIER], 1)], corroboration="strict"
        )
    assert proposal.state == "proposed" and proposal.grade == "hypothesis" and proposal.target_id
    assert versions(conn, proposal.target_id)[0][3] == "proposed"
    assert conn.execute("SELECT count(DISTINCT canonical_id) FROM perception.node").fetchone() == (2,)
    # a's key; b names the same value, read from a source span (not a reading): the key is shared
    with conn.transaction():
        graph.add_facet(
            conn,
            Op("code"),
            a,
            FacetSpec("order_number", "LO-48213", "key", supports=(ev(conn, obs[MAIL], 2, "code"),)),
        )
        graph.add_facet(
            conn,
            Op("code"),
            b,
            FacetSpec("order_number", "LO-48213", "attribute", supports=(ev(conn, obs[COURIER], 1, "code"),)),
        )
        accepted = graph.propose_same_as(
            conn, op, b, a, supports=[ev(conn, obs[COURIER], 1)], corroboration="strict"
        )
    assert accepted.state == "accepted_by_key" and accepted.target_id == proposal.target_id
    assert (accepted.grade, accepted.basis) == ("confirmed", ("evidence", "key_match"))
    assert [r[3] for r in versions(conn, proposal.target_id)] == ["proposed", "live"]
    oldest = conn.execute("SELECT id FROM perception.node ORDER BY created_at, id LIMIT 1").fetchone()
    assert conn.execute("SELECT DISTINCT canonical_id FROM perception.node").fetchall() == [oldest]
    with conn.transaction():
        repeat = graph.propose_same_as(
            conn, op, a, b, supports=[ev(conn, obs[COURIER], 1)], corroboration="strict"
        )
    assert repeat.state == "accepted_by_key" and repeat.codes == ("exists",)


def test_same_as_refusals(conn: psycopg.Connection, obs: dict[str, bytes]) -> None:
    op = Op("model", tool="graph.propose_merge", turn_id=uuid4())
    with conn.transaction():
        a, b = node(conn, obs[MAIL], 1), node(conn, obs[COURIER], 0)
        event = node(conn, obs[MAIL], 2, "event.order_placed", "event")
        e = [ev(conn, obs[COURIER], 1)]
        assert graph.propose_same_as(conn, op, a, event, supports=e, corroboration="strict").codes == (
            "not_entity",
        )
        assert graph.propose_same_as(conn, op, a, a, supports=e, corroboration="strict").codes == (
            "self_edge",
        )
        graph.add_facet(
            conn, Op("code"), a, FacetSpec("vat", "IT001", "key", supports=(ev(conn, obs[MAIL], 2, "code"),))
        )
        graph.add_facet(
            conn,
            Op("code"),
            b,
            FacetSpec("vat", "IT002", "key", supports=(ev(conn, obs[COURIER], 1, "code"),)),
        )
        refused = graph.propose_same_as(conn, op, a, b, supports=e, corroboration="strict")
    assert refused.state == "refused" and refused.codes == ("conflicting_keys",)
    assert conn.execute("SELECT count(*) FROM perception.edge").fetchone() == (0,)


# -- regrade ------------------------------------------------------------------------------------------------


def test_regrade_after_erasure_moves_down_then_deletes(
    conn: psycopg.Connection, obs: dict[str, bytes]
) -> None:
    with conn.transaction():
        a, b = node(conn, obs[MAIL], 1), node(conn, obs[CHAT], 0)
        w = graph.create_edge(
            conn,
            MODEL,
            from_id=a,
            to_id=b,
            type="related_to",
            label="x",
            supports=[ev(conn, obs[MAIL], 1), ev(conn, obs[COURIER], 0, "code")],
            corroboration="strict",
        )
        graph.add_support(
            conn,
            Op("code"),
            Target("edge", w.target_id),  # type: ignore[arg-type]
            ev(conn, obs[CHAT], 0, "code"),
            corroboration="strict",
        )
    assert w.target_id and versions(conn, w.target_id)[-1][1] == "corroborated"
    erase(conn, obs[CHAT])  # node b's support and one of the edge's go
    with conn.transaction():
        down = graph.regrade(conn, Target("edge", w.target_id), corroboration="strict")
    assert down.codes == ()  # mail and courier still corroborate
    erase(conn, obs[COURIER])
    with conn.transaction():
        down = graph.regrade(conn, Target("edge", w.target_id), corroboration="strict")
    assert down.codes == ("grade_down",) and down.grade == "hypothesis"
    # b has no support left but a live edge: it stays
    with conn.transaction():
        assert graph.regrade(conn, Target("node", b), corroboration="strict").codes == ()
    erase(conn, obs[MAIL])
    with conn.transaction():
        gone = graph.regrade(conn, Target("edge", w.target_id), corroboration="strict")
        node_a = graph.regrade(conn, Target("node", a), corroboration="strict")
        node_b = graph.regrade(conn, Target("node", b), corroboration="strict")
    assert gone.codes == ("deleted",) and node_a.codes == ("deleted",) and node_b.codes == ("deleted",)
    left = conn.execute(
        "SELECT (SELECT count(*) FROM perception.edge), (SELECT count(*) FROM perception.node), "
        "(SELECT count(*) FROM perception.support)"
    ).fetchone()
    assert left == (0, 0, 0)
    ops = [(r[0], r[5]) for r in journal(conn) if r[0] == "regrade"]
    assert ops == [
        ("regrade", ["grade_down"]),
        ("regrade", ["deleted"]),
        ("regrade", ["deleted"]),
        ("regrade", ["deleted"]),
    ]


def test_an_edge_left_with_only_expired_evidence_is_closed(
    conn: psycopg.Connection, obs: dict[str, bytes]
) -> None:
    with conn.transaction():
        a, b = node(conn, obs[MAIL], 1), node(conn, obs[CHAT], 0)
        w = graph.create_edge(
            conn,
            MODEL,
            from_id=a,
            to_id=b,
            type="related_to",
            label="x",
            supports=[ev(conn, obs[MAIL], 1)],
            corroboration="strict",
        )
        kept = graph.create_edge(
            conn,
            MODEL,
            from_id=b,
            to_id=a,
            type="role",
            label="counterpart",
            supports=[
                ev(conn, obs[MAIL], 1),
                Support("key_match", "code", obs[MAIL], seg(conn, obs[MAIL], 2)),
            ],
            corroboration="strict",
        )
    conn.execute("UPDATE perception.support SET state = 'expired' WHERE observation_id = %s", (obs[MAIL],))
    with conn.transaction():
        closed = graph.regrade(conn, Target("edge", w.target_id), corroboration="strict")  # type: ignore[arg-type]
        key = graph.regrade(conn, Target("edge", kept.target_id), corroboration="strict")  # type: ignore[arg-type]
    assert closed.codes == ("expired_unconfirmed",)
    assert versions(conn, w.target_id)[-1][3:5] == ("retracted", True)  # type: ignore[arg-type]
    assert key.codes == () and key.grade == "confirmed"  # a key match holds after its source expires
    # new evidence revives the closed edge
    with conn.transaction():
        back = graph.create_edge(
            conn,
            model_op(),
            from_id=a,
            to_id=b,
            type="related_to",
            label="x",
            supports=[ev(conn, obs[CHAT])],
            corroboration="strict",
        )
    assert back.codes == ("supported", "revived") and versions(conn, w.target_id)[-1][3] == "live"  # type: ignore[arg-type]


def test_a_split_after_a_merge_restores_the_earlier_world(
    conn: psycopg.Connection, obs: dict[str, bytes]
) -> None:
    op = Op("model", tool="graph.propose_merge", turn_id=uuid4())
    with conn.transaction():
        a, b = node(conn, obs[MAIL], 1), node(conn, obs[COURIER], 0)
        graph.add_facet(
            conn,
            Op("code"),
            a,
            FacetSpec("order_number", "LO-48213", "key", supports=(ev(conn, obs[MAIL], 2, "code"),)),
        )
        graph.add_facet(
            conn,
            Op("code"),
            b,
            FacetSpec("order_number", "LO-48213", "attribute", supports=(ev(conn, obs[COURIER], 1, "code"),)),
        )
        merged = graph.propose_same_as(
            conn, op, a, b, supports=[ev(conn, obs[COURIER], 1)], corroboration="strict"
        )
    assert merged.state == "accepted_by_key"
    assert conn.execute("SELECT count(DISTINCT canonical_id) FROM perception.node").fetchone() == (1,)
    erase(conn, obs[COURIER])  # b and the merge rested on the courier record
    with conn.transaction():
        graph.regrade(conn, Target("edge", merged.target_id), corroboration="strict")  # type: ignore[arg-type]
    assert conn.execute("SELECT count(*) FROM perception.edge").fetchone() == (0,)
    assert conn.execute("SELECT bool_and(canonical_id = id) FROM perception.node").fetchone() == (True,)


def test_a_facet_with_no_support_is_deleted(conn: psycopg.Connection, obs: dict[str, bytes]) -> None:
    with conn.transaction():
        a = node(conn, obs[MAIL], 1)
        f = graph.add_facet(
            conn,
            Op("code"),
            a,
            FacetSpec("name", "lumen oak", "name", supports=(ev(conn, obs[COURIER], 0, "code"),)),
        )
    erase(conn, obs[COURIER])
    with conn.transaction():
        assert graph.regrade(conn, Target("facet", f.target_id), corroboration="strict").codes == ("deleted",)  # type: ignore[arg-type]
        assert graph.regrade(conn, Target("node", a), corroboration="strict").codes == ()
    assert conn.execute("SELECT count(*) FROM perception.facet").fetchone() == (0,)


def test_the_journal_holds_codes_and_ids_never_text(conn: psycopg.Connection, obs: dict[str, bytes]) -> None:
    with conn.transaction():
        a, b = node(conn, obs[MAIL], 1), node(conn, obs[CHAT], 0)
        graph.add_facet(
            conn,
            Op("code"),
            a,
            FacetSpec(
                "order_number",
                "LO-48213",
                "key",
                value_shown="LO-48213",
                supports=(ev(conn, obs[MAIL], 2, "code"),),
            ),
        )
        graph.create_edge(
            conn,
            MODEL,
            from_id=a,
            to_id=b,
            type="related_to",
            label="same shop same week",
            reason="Both name Lumen & Oak.",
            supports=[Support("evidence", "model", obs[MAIL], seg(conn, obs[MAIL], 1), quote="Hi Luca")],
            corroboration="strict",
        )
    rows = conn.execute(
        "SELECT to_jsonb(c) - 'seq' - 'at' FROM perception.change_log c WHERE op <> 'ingest'"
    ).fetchall()
    text = repr(rows)
    for secret in ("LO-48213", "same shop", "Lumen", "Luca", obs[MAIL].hex()):
        assert secret not in text
    assert {r[0]["op"] for r in rows} == {"create_node", "add_facet", "create_edge"}


# -- concurrency --------------------------------------------------------------------------------------------


def _waiting(watch: psycopg.Connection, pid: int) -> bool:
    row = watch.execute("SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", (pid,)).fetchone()
    return row is not None and row[0] == "Lock"


def test_two_transactions_writing_one_edge_serialize(
    store_url: str, conn: psycopg.Connection, obs: dict[str, bytes]
) -> None:
    """The first holds the edge; the second waits for it, then reads its committed version and supports:
    one edge, one current version, every support kept, the grade from all of them."""
    with conn.transaction():
        a, b = node(conn, obs[MAIL], 1), node(conn, obs[CHAT], 0)
    with (
        psycopg.connect(store_url, autocommit=True) as one,
        psycopg.connect(store_url, autocommit=True) as two,
    ):
        pid = two.info.backend_pid
        result: dict[str, Any] = {}

        def second() -> None:
            with two.transaction():
                result["w"] = graph.create_edge(
                    two,
                    Op("code"),
                    from_id=a,
                    to_id=b,
                    type="related_to",
                    label="x",
                    supports=[ev(two, obs[COURIER], 0, "code")],
                    corroboration="strict",
                )

        with one.transaction():
            first = graph.create_edge(
                one,
                MODEL,
                from_id=a,
                to_id=b,
                type="related_to",
                label="x",
                supports=[ev(one, obs[MAIL], 1)],
                corroboration="strict",
            )
            t = threading.Thread(target=second)
            t.start()
            deadline = time.monotonic() + 10
            while not _waiting(conn, pid):
                assert time.monotonic() < deadline, "the second writer never waited"
                time.sleep(0.02)
            assert "w" not in result
        t.join(10)
    w = result["w"]
    assert first.created and not w.created and w.target_id == first.target_id
    assert w.codes == ("supported", "grade_up") and w.grade == "corroborated"
    assert first.target_id is not None
    rows = versions(conn, first.target_id)
    assert [(r[0], r[1], r[4]) for r in rows] == [(1, "hypothesis", False), (2, "corroborated", True)]
    assert conn.execute("SELECT count(DISTINCT edge_id) FROM perception.edge").fetchone() == (1,)
    assert conn.execute("SELECT count(*) FROM perception.support WHERE target_kind = 'edge'").fetchone() == (
        2,
    )


def test_many_concurrent_writers_lose_no_support(
    store_url: str, conn: psycopg.Connection, obs: dict[str, bytes]
) -> None:
    with conn.transaction():
        a, b = node(conn, obs[MAIL], 1), node(conn, obs[CHAT], 0)
        made = graph.create_edge(
            conn,
            MODEL,
            from_id=a,
            to_id=b,
            type="related_to",
            label="x",
            supports=[ev(conn, obs[MAIL], 1)],
            corroboration="strict",
        )
    assert made.target_id is not None
    edge = Target("edge", made.target_id)
    supports = [ev(conn, o, i, "code") for o in (obs[CHAT], obs[COURIER], obs[CAL]) for i in range(1)]
    supports += [
        ev(conn, obs[COURIER], 1, "code"),
        ev(conn, obs[CAL], 1, "code"),
        ev(conn, obs[CAL_UPDATE], 0, "code"),
    ]
    barrier = threading.Barrier(len(supports))
    errors: list[BaseException] = []

    def write(s: Support) -> None:
        try:
            with psycopg.connect(store_url, autocommit=True) as c, c.transaction():
                barrier.wait(10)
                assert graph.add_support(c, Op("code"), edge, s, corroboration="strict").accepted
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(s,)) for s in supports]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors
    rows = versions(conn, made.target_id)
    assert sum(1 for r in rows if r[4]) == 1
    assert all(rows[i][6] == rows[i + 1][5] for i in range(len(rows) - 1))
    assert conn.execute("SELECT count(*) FROM perception.support WHERE target_kind = 'edge'").fetchone() == (
        1 + len(supports),
    )
    with conn.transaction():
        assert (
            graph.regrade(conn, edge, corroboration="strict").codes == ()
        )  # the stored grade is the grade of every support
    assert rows[-1][1] == "corroborated"
