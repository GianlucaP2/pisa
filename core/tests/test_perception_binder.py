"""The binder (`pisa.perception.store.binder`): proposals only. A structured record no candidate matter was
found for is joined to the best open matter as a code-made hypothesis when it passes the bar and leads by the
margin; below the bar a new matter is opened as before; it never writes above hypothesis."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import UUID, uuid4

import psycopg
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from psycopg import sql

from pisa.catalog import load
from pisa.perception.store import binder as B
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.candidates import Found
from pisa.perception.store.gate import Verdict
from pisa.perception.store.migrate import migrate
from pisa.perception.tools import fieldmap
from pisa.perception.tools.executor import execute, execute_record
from pisa.perception.tools.run import CatalogKeys
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET, envelope, fresh

CATALOG = load()
TYPES = CATALOG.graph
MAPS = fieldmap.load(TYPES, CATALOG.senses)
AT = datetime(2026, 11, 14, 10, tzinfo=UTC)
SOURCE = "pisa:mcp/courier-1"


def weights(
    bar: float = 0.0, margin: float = 0.0, levels: dict[str, dict[str, float]] | None = None
) -> B.Weights:
    return B.weights_from({"format": "binder-1", "bar": bar, "margin": margin, "weights": levels or {}})


LEVELS: dict[str, dict[str, float]] = {
    "dt": {"le_1h": 2.0, "le_1d": 1.0},
    "held": {"other": -5.0},
    "party": {"name": 3.0},
    "kind": {"other": -1.0},
}
PLAIN = weights(levels=LEVELS)


def rec(**over: Any) -> B.Record:
    base: dict[str, Any] = {
        "at": AT,
        "source": SOURCE,
        "subject": "ZX-1",
        "sense": "api.courier",
        "event": "shipped",
        "kind": "purchase",
        "through": {"parcel": None},
        "parties": {"carrier": None},
        "texts": ("zx-1", "in_transit"),
    }
    return B.Record(**{**base, **over})


def matter(type_: str = "matter.purchase", **over: Any) -> Found:
    base: dict[str, Any] = {
        "node": uuid4(),
        "type": type_,
        "node_class": "matter",
        "routes": ("time_party",),
        "score": 0.4,
        "nearest": AT - timedelta(minutes=30),
    }
    return Found(**{**base, **over})


# -- pure ----------------------------------------------------------------------------------------------------


def test_the_builtin_weights_load_and_a_bad_file_names_its_problems() -> None:
    w = B.load()
    assert len(w.digest) == 64 and set(w.weights) <= set(B.FEATURES) and w.margin >= 0
    assert B.load().digest == w.digest
    with pytest.raises(B.BinderFileError) as e:
        B.weights_from(
            {"format": "binder-1", "bar": 0, "margin": 0, "weights": {"colour": {}, "dt": {"le_2h": 1.0}}}
        )
    assert e.value.problems == ("weights.colour: unknown_feature", "weights.dt.le_2h: unknown_level")
    with pytest.raises(B.BinderFileError):
        B.weights_from({"format": "binder-2", "bar": 0, "weights": {}})


def test_each_feature_level() -> None:
    r = rec()
    assert B.features(matter(), r) == {"dt": "le_1h", "party": "none", "held": "free", "kind": "own"}
    assert B.features(matter(nearest=AT + timedelta(hours=5)), r)["dt"] == "le_1d"
    assert B.features(matter(nearest=AT - timedelta(days=2)), r)["dt"] == "le_3d"
    assert B.features(matter(nearest=AT - timedelta(days=4)), r)["dt"] == "le_window"
    carrier = str(uuid4())
    assert (
        B.features(matter(roles=(("carrier", carrier),)), rec(parties={"carrier": carrier}))["party"]
        == "node"
    )
    named = matter(role_names=(("carrier", "pacco rapido"),))
    assert B.features(named, rec(texts=("delivered by pacco rapido",)))["party"] == "name"
    assert (
        B.features(named, rec(texts=("delivered by pacco rapidoexpress",)))["party"] == "none"
    )  # whole only
    # a name held in a role the record does not name is no party of it
    assert B.features(matter(role_names=(("seller", "zx-1"),)), r)["party"] == "none"
    assert B.features(matter(seen=frozenset({(SOURCE, "ZX-9")})), r)["held"] == "other"
    assert B.features(matter(seen=frozenset({("pisa:mail/acct-1", "<m>")})), r)["held"] == "free"
    assert B.features(matter(roles=(("parcel", str(uuid4())),)), r)["held"] == "other"
    assert B.features(matter("matter.sale"), r)["kind"] == "other"


def test_only_an_open_matter_of_the_time_route_with_a_rule_for_the_event_is_eligible() -> None:
    r = rec()
    assert B.eligible(matter(), r, TYPES)
    assert not B.eligible(matter(routes=("graph",)), r, TYPES)
    assert not B.eligible(matter(status="closed"), r, TYPES)
    assert not B.eligible(matter("matter.appointment"), r, TYPES)  # no rule for `shipped`
    assert B.eligible(matter("matter.sale"), r, TYPES)
    assert not B.eligible(Found(uuid4(), "parcel", "entity", ("time_party",), 0.4), r, TYPES)


def test_decide_binds_the_leader_above_the_bar_and_says_why_it_does_not_otherwise() -> None:
    near, far = matter(), matter(nearest=AT - timedelta(hours=20))
    d = B.decide(rec(), [far, near], TYPES, PLAIN)
    assert d.outcome == "bound" and d.matter == near.node and d.kind == "purchase"
    assert d.score == 2.0 and d.runner_up == 1.0
    assert d.features == ("dt:le_1h", "party:none", "held:free", "kind:own")
    assert [s.node for s in d.scored] == [near.node, far.node]
    assert B.decide(rec(), [far, near], TYPES, weights(2.5, levels=LEVELS)).outcome == "below_bar"
    tight = weights(0.0, 1.5, LEVELS)
    assert B.decide(rec(), [far, near], TYPES, tight).outcome == "ambiguous"
    assert B.decide(rec(), [matter("matter.appointment")], TYPES, PLAIN) == B.Decision("no_candidate")
    assert B.decide(rec(), [], TYPES, PLAIN).outcome == "no_candidate"
    held = matter(seen=frozenset({(SOURCE, "ZX-9")}))
    assert B.decide(rec(), [held], TYPES, PLAIN).outcome == "below_bar"


def test_kind_alone_never_decides_between_matters_of_two_kinds_nothing_ties_the_record_to() -> None:
    """long-202 (QUALITY-AUDIT, the mixed matter): a sale's parcel was bound to an open purchase because the
    map's own kind outscored the sale, with no party named and neither matter awaiting the shipment. With a
    free matter of another kind in sight, the leader needs a tie of its own: it names the record's party, or
    it awaits the record's event. Otherwise the binder cannot tell them apart."""
    purchase, sale = matter(), matter("matter.sale")
    d = B.decide(rec(), [sale, purchase], TYPES, PLAIN)
    assert d.outcome == "ambiguous" and d.matter is None
    assert d.features == ("dt:le_1h", "party:none", "held:free", "kind:own")  # the leader, as before
    # the purchase awaits the shipment: that ties the record to it
    awaiting = matter(expected=("shipped",))
    assert B.decide(rec(), [sale, awaiting], TYPES, PLAIN).matter == awaiting.node
    # the record's own party is bound to the purchase: that ties it too
    carrier = uuid4()
    named = matter(roles=(("carrier", str(carrier)),))
    assert B.decide(rec(parties={"carrier": str(carrier)}), [sale, named], TYPES, PLAIN).matter == named.node
    # a sale that already holds another parcel is no rival, and a second purchase is told apart as before
    held = matter("matter.sale", seen=frozenset({(SOURCE, "ZX-9")}))
    assert B.decide(rec(), [held, purchase], TYPES, PLAIN).matter == purchase.node
    far = matter(nearest=AT - timedelta(hours=20))
    assert B.decide(rec(), [far, purchase], TYPES, PLAIN).matter == purchase.node


def test_a_late_step_is_the_matter_s_that_awaited_it_whatever_kind_is_in_sight() -> None:
    """robust-heavy-112 and -118 (the long-202 rule narrowed, B6): the purchase's wait for the shipment ended
    before the courier's record came (open or missed: the step is late). That ties the record to it, as a
    wait at the record's time does: it is bound, not held beside a free sale, and the purchase's overdue
    alarm does not stand for a step that came. A wait that begins only after the record (long-202) ties
    nothing: still ambiguous."""
    sale = matter("matter.sale")
    late = matter(late=("shipped",))
    assert B.decide(rec(), [sale, late], TYPES, PLAIN).matter == late.node
    assert B.decide(rec(), [sale, matter(late=("delivered",))], TYPES, PLAIN).outcome == "ambiguous"


# -- through the executor ------------------------------------------------------------------------------------


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_binder"
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = urlunparse(parsed._replace(path=f"/{name}"))
    migrate(url)
    with psycopg.connect(url, autocommit=True) as c:
        yield c
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)


def _gate(_obs: Any) -> Verdict:
    return Verdict(True, (), {}, ())


class _AllValid:
    """A key guard that validates every key (the upper bound): the binder stays at hypothesis even then."""

    def check_key(self, shown: Any, pointer: Any, facet: str, issuer: str, *, text: str | None) -> str | None:
        return None

    def validated(self, facet: str, issuer: str) -> bool:
        return True


def courier(tracking: str, captured: str, status: str = "in_transit", revision: str = "1") -> dict[str, Any]:
    obs = fresh("g_courier_status")
    obs["data"]["parts"][0]["json"].update(tracking_number=tracking, status=status)
    obs["data"]["ref"]["revision"] = revision
    obs["data"]["times"] = {
        "valid": {"start": captured},
        "captured": captured,
        "clock": {"basis": "source_api"},
    }
    return envelope(obs["source"], obs["type"], tracking, captured, obs["data"])


def order_mail(conn: psycopg.Connection, blobs: BlobStore, kind: str = "purchase") -> UUID:
    """The shop's order mail (captured 2026-11-12T08:14:09Z) opens a matter by an extraction plan."""

    def step(ref: str, tool: str, **arguments: Any) -> dict[str, Any]:
        return {"ref": ref, "tool": tool, "arguments": {**arguments, "reason": "test"}}

    plan = [
        step("n1", "graph.create_node", type=f"matter.{kind}", evidence=[{"segment": "s3", "slot": "kind"}]),
        step(
            "n2",
            "graph.create_node",
            type="event.order_placed",
            evidence=[{"segment": "s3"}],
            attrs={"relation": "opens"},
        ),
        step(
            "n3",
            "graph.create_edge",
            **{"from": "$n2", "to": "$n1", "type": "part_of", "evidence": [{"segment": "s3"}]},
        ),
    ]
    ex = execute(
        conn, fresh("a_order_mail"), plan, types=TYPES, gate=_gate, blobs=blobs, owner_zone="Europe/Rome"
    )
    return ex.made["n1"]


def run_record(
    conn: psycopg.Connection, blobs: BlobStore, obs: dict[str, Any], w: B.Weights | None, keys: Any = None
) -> tuple[fieldmap.FieldPlan, Any]:
    return execute_record(
        conn, obs, maps=MAPS, binder=w, types=TYPES, gate=_gate, blobs=blobs, owner_zone="Europe/Rome",
        keys=keys or CatalogKeys(),
    )  # fmt: skip


def scalar(conn: psycopg.Connection, query: str, *params: Any) -> Any:
    row = conn.execute(query, params).fetchone()  # type: ignore[arg-type]
    return row[0] if row else None


def test_a_record_with_no_shared_key_joins_the_open_matter_as_a_hypothesis(
    conn: psycopg.Connection, tmp_path: Path
) -> None:
    blobs = BlobStore(tmp_path / "b", FAKE_ROOT_SECRET)
    shop = order_mail(conn, blobs)
    fp, ex = run_record(conn, blobs, courier("ZX-5", "2026-11-12T09:00:00Z"), PLAIN)
    assert fp.decision is not None and fp.decision.outcome == "bound" and fp.decision.matter == shop
    assert "matter" not in fp.creates.values()  # no second matter
    assert scalar(conn, "SELECT count(*) FROM perception.node WHERE class = 'matter'") == 1
    part_of = next(s["ref"] for s in fp.plan if s["arguments"]["type"] == "part_of")
    edge = ex.made[part_of]
    assert (
        scalar(conn, "SELECT to_id FROM perception.edge WHERE edge_id = %s AND upper_inf(sys)", edge) == shop
    )
    assert scalar(conn, "SELECT grade FROM perception.edge WHERE edge_id = %s AND upper_inf(sys)", edge) == (
        "hypothesis"
    )
    assert scalar(conn, "SELECT made_by FROM perception.edge WHERE edge_id = %s", edge) == "code"
    # joined by association only: no role edge carries the record's parcel (and its key) into the matter
    assert scalar(conn, "SELECT count(*) FROM perception.edge WHERE type = 'role'") == 0
    row = conn.execute(
        "SELECT matter_id, outcome, features, candidates, weights_digest FROM perception.binding"
    ).fetchall()
    assert row == [
        (shop, "bound", ["dt:le_1h", "party:none", "held:free", "kind:own"], 1, bytes.fromhex(PLAIN.digest))
    ]
    # its next revision follows it (the matter's chain), with no second decision and still no role edge
    fp2, _ = run_record(conn, blobs, courier("ZX-5", "2026-11-13T09:00:00Z", "delivered", "2"), PLAIN)
    assert fp2.decision is None and "matter" not in fp2.creates.values()
    assert scalar(conn, "SELECT count(*) FROM perception.binding") == 1
    assert scalar(conn, "SELECT count(*) FROM perception.edge WHERE type = 'role'") == 0
    assert (
        scalar(conn, "SELECT count(*) FROM perception.edge WHERE type = 'part_of' AND to_id = %s", shop) == 3
    )


def test_below_the_bar_beside_a_matter_that_could_take_it_the_record_waits_and_opens_nothing(
    conn: psycopg.Connection, tmp_path: Path
) -> None:
    """B2: the binder saw an open matter that holds no parcel yet and could not choose it. The record is no
    new purchase by that alone: it opens no matter (so nothing is awaited and nothing alarms); its parcel
    is stored with its key, and the decision says why."""
    blobs = BlobStore(tmp_path / "b", FAKE_ROOT_SECRET)
    order_mail(conn, blobs)
    high = weights(100.0, levels=LEVELS)
    fp, _ = run_record(conn, blobs, courier("ZX-5", "2026-11-12T09:00:00Z"), high)
    assert fp.decision is not None and fp.decision.outcome == "below_bar"
    assert fp.skipped == "waits" and "matter" not in fp.creates.values()
    assert "event" not in fp.creates.values()
    assert scalar(conn, "SELECT count(*) FROM perception.node WHERE class = 'matter'") == 1
    assert scalar(conn, "SELECT count(*) FROM perception.node WHERE class = 'event'") == 1  # the order's
    assert scalar(conn, "SELECT value_norm FROM perception.facet WHERE name = 'tracking_number'") == "zx-5"
    assert scalar(conn, "SELECT outcome FROM perception.binding") == "below_bar"
    assert scalar(conn, "SELECT matter_id FROM perception.binding") is None
    assert scalar(conn, "SELECT count(*) FROM perception.expectation WHERE event_type = 'delivered'") == 0
    # without the binder nothing is asked, so a matter is opened as before, and nothing recorded
    fp, _ = run_record(conn, blobs, courier("ZX-6", "2026-11-12T10:00:00Z"), None)
    assert fp.decision is None and "matter" in fp.creates.values()
    assert scalar(conn, "SELECT count(*) FROM perception.binding") == 1


def test_below_the_bar_beside_a_matter_that_holds_another_parcel_a_new_matter_is_opened(
    conn: psycopg.Connection, tmp_path: Path
) -> None:
    """The only matter in sight already holds another record of this source: it cannot be this parcel's, so
    the record is a new purchase's first sight, as before."""
    blobs = BlobStore(tmp_path / "b", FAKE_ROOT_SECRET)
    shop = order_mail(conn, blobs)
    fp, _ = run_record(conn, blobs, courier("ZX-5", "2026-11-12T09:00:00Z"), PLAIN)
    assert fp.decision is not None and fp.decision.matter == shop
    fp, _ = run_record(conn, blobs, courier("ZX-6", "2026-11-12T10:00:00Z"), weights(100.0, levels=LEVELS))
    assert fp.decision is not None and fp.decision.outcome == "below_bar"
    assert fp.skipped is None and "matter" in fp.creates.values()
    assert scalar(conn, "SELECT count(*) FROM perception.node WHERE class = 'matter'") == 2


def test_a_record_may_join_a_matter_of_another_kind_that_expects_its_sense(
    conn: psycopg.Connection, tmp_path: Path
) -> None:
    blobs = BlobStore(tmp_path / "b", FAKE_ROOT_SECRET)
    sale = order_mail(conn, blobs, "sale")
    w = weights(-10.0, levels={"dt": {"le_1h": 1.0}})
    fp, _ = run_record(conn, blobs, courier("ZX-7", "2026-11-12T09:00:00Z"), w)
    assert fp.ok and fp.decision is not None and fp.decision.matter == sale and fp.decision.kind == "sale"
    assert [s["arguments"]["type"] for s in fp.plan] == ["org", "parcel", "event.shipped", "part_of"]


def test_the_binding_row_goes_with_its_observation(conn: psycopg.Connection, tmp_path: Path) -> None:
    blobs = BlobStore(tmp_path / "b", FAKE_ROOT_SECRET)
    order_mail(conn, blobs)
    obs = courier("ZX-5", "2026-11-12T09:00:00Z")
    run_record(conn, blobs, obs, PLAIN)
    with conn.transaction():
        conn.execute("SET LOCAL perception.erasing = on")
        conn.execute("DELETE FROM perception.observation WHERE id = %s", (bytes.fromhex(obs["id"][7:]),))
    assert scalar(conn, "SELECT count(*) FROM perception.binding") == 0


@settings(max_examples=12, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    bar=st.floats(-20, 20),
    margin=st.floats(0, 4),
    w=st.lists(st.floats(-6, 6), min_size=11, max_size=11),
    minutes=st.integers(0, 6 * 24 * 60),
    all_valid=st.booleans(),
)
def test_the_binder_never_writes_above_hypothesis(
    conn: psycopg.Connection,
    tmp_path: Path,
    bar: float,
    margin: float,
    w: list[float],
    minutes: int,
    all_valid: bool,
) -> None:
    conn.execute("TRUNCATE perception.observation CASCADE")
    conn.execute("TRUNCATE perception.node CASCADE")
    blobs = BlobStore(tmp_path / "b", FAKE_ROOT_SECRET)
    order_mail(conn, blobs)
    order_mail(conn, blobs, "sale")  # an idempotent re-run of the mail: a second matter of another kind
    levels = iter(w)
    doc = {n: {lv: round(next(levels), 3) for lv in lvs} for n, lvs in B.FEATURES.items()}
    ws = B.weights_from({"format": "binder-1", "bar": bar, "margin": margin, "weights": doc})
    at = (
        (datetime(2026, 11, 12, 8, tzinfo=UTC) + timedelta(minutes=minutes))
        .isoformat()
        .replace("+00:00", "Z")
    )
    for i, status in enumerate(("in_transit", "delivered")):
        fp, ex = run_record(
            conn, blobs, courier("ZX-8", at, status, str(i + 1)), ws, _AllValid() if all_valid else None
        )
        if fp.decision is not None and fp.decision.outcome == "bound":
            for edge in ex.made.values():
                grade = scalar(
                    conn, "SELECT grade FROM perception.edge WHERE edge_id = %s AND upper_inf(sys)", edge
                )
                assert grade in (None, "hypothesis")
    above = scalar(
        conn,
        "SELECT count(*) FROM perception.edge e JOIN perception.binding b ON b.matter_id = e.to_id "
        "WHERE upper_inf(e.sys) AND e.grade <> 'hypothesis' AND e.made_by = 'code'",
    )
    assert above == 0


def test_the_binder_s_decision_is_stored_before_the_record_s_own_corroboration_pass(
    conn: psycopg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bound record is an association for the corroboration pass of its own plan (A1's ruling 2, whatever
    route made the join): its `binding` row is written before that pass runs."""
    from pisa.perception.store import copass

    blobs = BlobStore(tmp_path / "b", FAKE_ROOT_SECRET)
    order_mail(conn, blobs)
    seen: list[list[str]] = []
    original = copass.corroborate

    def watched(c: psycopg.Connection, *args: Any, **kwargs: Any) -> Any:
        seen.append([r[0] for r in c.execute("SELECT outcome FROM perception.binding").fetchall()])
        return original(c, *args, **kwargs)

    monkeypatch.setattr(copass, "corroborate", watched)
    fp, _ = run_record(conn, blobs, courier("ZX-5", "2026-11-12T09:00:00Z"), PLAIN)
    assert fp.decision is not None and fp.decision.outcome == "bound"
    assert seen == [["bound"]]
