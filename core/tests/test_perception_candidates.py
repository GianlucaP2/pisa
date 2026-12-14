"""The candidate search for a new observation (`pisa.perception.store.candidates`, spec 3.7 Q3): each route
finds what it should and nothing else, the ranks merge by code, and each candidate carries the (source,
subject) pairs it was seen in."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import UUID

import psycopg
import pytest
from psycopg import sql

from pisa.catalog import load
from pisa.perception.store import candidates as cand
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.gate import Verdict
from pisa.perception.store.migrate import migrate
from pisa.perception.tools import fieldmap
from pisa.perception.tools.executor import execute, execute_record
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET, envelope, fresh

CATALOG = load()
TYPES = CATALOG.graph
MAPS = fieldmap.load(TYPES, CATALOG.senses)
COURIER_SOURCE = "pisa:mcp/courier-1"


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_cand"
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


def order_mail(conn: psycopg.Connection, blobs: BlobStore) -> UUID:
    """The shop's order mail opens a purchase (an extraction plan); the matter's id."""

    def step(ref: str, tool: str, **arguments: Any) -> dict[str, Any]:
        return {"ref": ref, "tool": tool, "arguments": {**arguments, "reason": "test"}}

    plan = [
        step("n1", "graph.create_node", type="matter.purchase", evidence=[{"segment": "s3", "slot": "kind"}]),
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


def record(conn: psycopg.Connection, blobs: BlobStore, obs: dict[str, Any]) -> fieldmap.FieldPlan:
    fp, _ = execute_record(
        conn, obs, maps=MAPS, binder=None, types=TYPES, gate=_gate, blobs=blobs, owner_zone="Europe/Rome"
    )
    return fp


def query(obs: dict[str, Any]) -> cand.Query:
    q = fieldmap.query_for(obs, MAPS, TYPES)
    assert q is not None
    return q


def by_node(found: list[cand.Found]) -> dict[UUID, cand.Found]:
    return {f.node: f for f in found}


def nodes_of(conn: psycopg.Connection, type_: str) -> list[UUID]:
    return [r[0] for r in conn.execute("SELECT id FROM perception.node WHERE type = %s", (type_,)).fetchall()]


def test_windows_come_from_the_playbooks_that_expect_the_sense() -> None:
    # a parcel waits a week at a pickup point before it goes back (D-188): the purchase's window is seven days
    assert cand.windows(TYPES, "api.courier") == {
        "matter.purchase": timedelta(days=7),
        "matter.sale": timedelta(days=6),
    }
    # the purchase awaits its delivery slot from the calendar (W6-1): five days from the order or shipment
    assert cand.windows(TYPES, "calendar") == {
        "matter.appointment": timedelta(days=1),
        "matter.purchase": timedelta(days=5),
    }
    assert "matter.appointment" not in cand.windows(TYPES, "api.courier")


def test_the_query_of_a_record_holds_its_keys_revision_chain_time_and_party_types() -> None:
    obs = courier("ZX-1", "2026-11-14T10:00:00Z")
    q = query(obs)
    assert q.keys == (("tracking_number", "zx-1"),)
    assert (q.source, q.subject, q.sense) == (COURIER_SOURCE, "ZX-1", "api.courier")
    assert q.at == datetime(2026, 11, 14, 10, tzinfo=UTC)
    assert q.party_types == ("org",) and q.thread is None
    assert fieldmap.query_for(fresh("a_order_mail"), MAPS, TYPES) is None  # no field map for mail


def test_key_revision_and_party_routes_and_the_role_hop(conn: psycopg.Connection, tmp_path: Path) -> None:
    blobs = BlobStore(tmp_path / "b", FAKE_ROOT_SECRET)
    record(conn, blobs, courier("ZX-1", "2026-11-14T10:00:00Z"))
    (matter,), (parcel,), (carrier,) = (nodes_of(conn, t) for t in ("matter.purchase", "parcel", "org"))
    # the same tracking number in another record: the key finds the parcel, the role hop its matter
    other = courier("ZX-1", "2026-11-30T10:00:00Z", revision="2")
    other = envelope(other["source"], other["type"], "another-subject", other["time"], other["data"])
    found = by_node(cand.find(conn, query(other)))
    assert "key" in found[parcel].routes and "graph" in found[matter].routes
    assert found[parcel].score == 1.0 and found[matter].score == 0.5
    assert found[carrier].routes == ("party",)  # seen in this source: the courier the feed is
    # the next revision of the same record: its revision chain is its thread
    later = by_node(cand.find(conn, query(courier("ZX-1", "2026-11-30T10:00:00Z", "delivered", "2"))))
    assert {"thread", "key"} <= set(later[parcel].routes) and "thread" in later[matter].routes
    # cards: the parcel's soft key as shown, the matter's roles, what each was seen in
    assert later[parcel].facets == (("tracking_number", "ZX-1"),)
    assert set(later[matter].roles) == {("carrier", str(carrier)), ("parcel", str(parcel))}
    assert later[matter].seen == frozenset({(COURIER_SOURCE, "ZX-1")})
    # another tracking number of another source: nothing at all (out of every window, no key, no source)
    stranger = courier("QQ-9", "2027-03-01T10:00:00Z")
    stranger = envelope("pisa:mcp/courier-2", stranger["type"], "QQ-9", stranger["time"], stranger["data"])
    assert cand.find(conn, query(stranger)) == []


def test_the_time_and_party_route_finds_an_open_matter_in_its_window_only(
    conn: psycopg.Connection, tmp_path: Path
) -> None:
    blobs = BlobStore(tmp_path / "b", FAKE_ROOT_SECRET)
    matter = order_mail(conn, blobs)  # captured 2026-11-12T08:14:09Z
    inside = by_node(cand.find(conn, query(courier("ZX-2", "2026-11-13T07:00:00Z"))))
    assert inside[matter].routes == ("time_party",) and inside[matter].score == 0.4
    assert inside[matter].nearest == datetime(2026, 11, 12, 8, 14, 9, tzinfo=UTC)
    assert inside[matter].seen == frozenset({("pisa:mail/acct-1", "<b7f2@lumen-oak.example>")})
    assert matter not in by_node(cand.find(conn, query(courier("ZX-2", "2026-11-20T08:00:00Z"))))
    # inside the window of the shipment the replay now awaits (W6-1), the expectation route finds it too
    awaited = by_node(cand.find(conn, query(courier("ZX-2", "2026-11-16T08:00:00Z"))))[matter]
    assert awaited.routes == ("expectation", "time_party") and awaited.expected == ("shipped",)
    # a calendar row is expected by a purchase too (its delivery slot, W6-1), within five days
    row = fresh("c_calendar_event")  # captured 2026-11-10T09:00:00Z
    assert by_node(cand.find(conn, query(row)))[matter].routes == ("time_party",)
    # a matter the replay closed is not a candidate (the replay already wrote the matter's open head)
    conn.execute(
        "INSERT INTO perception.matter_head (matter_id, playbook, playbook_digest, state, standing, status, "
        "replay_sha, replayed_at) VALUES (%s, 'purchase', '\\x00', 'delivered', 'provisional', 'closed', "
        "'\\x00', now()) ON CONFLICT (matter_id) DO UPDATE SET state = 'delivered', status = 'closed'",
        (matter,),
    )
    assert matter not in by_node(cand.find(conn, query(courier("ZX-2", "2026-11-13T07:00:00Z"))))


def test_a_matter_that_binds_the_sources_party_ranks_higher_on_the_time_route(
    conn: psycopg.Connection, tmp_path: Path
) -> None:
    blobs = BlobStore(tmp_path / "b", FAKE_ROOT_SECRET)
    record(conn, blobs, courier("ZX-1", "2026-11-14T10:00:00Z"))
    (matter,) = nodes_of(conn, "matter.purchase")
    found = by_node(cand.find(conn, query(courier("ZX-3", "2026-11-15T10:00:00Z"))))
    assert "time_party" in found[matter].routes and found[matter].score == 0.5


def test_the_expectation_route_reads_open_expectations(conn: psycopg.Connection, tmp_path: Path) -> None:
    blobs = BlobStore(tmp_path / "b", FAKE_ROOT_SECRET)
    matter = order_mail(conn, blobs)
    conn.execute(
        "INSERT INTO perception.expectation (id, matter_id, rule_ref, event_type, time_window, senses, cues, "
        "on_miss, opened_by, moves_state) SELECT gen_random_uuid(), %s, 'expect.9', 'shipped', "
        "tstzrange('2026-11-13', '2026-12-30'), '{api.courier}', '[]', 'ask', e.from_id, true "
        "FROM perception.edge e WHERE e.to_id = %s AND e.type = 'part_of' LIMIT 1",
        (matter, matter),
    )
    found = by_node(cand.find(conn, query(courier("ZX-2", "2026-12-20T08:00:00Z"))))
    assert found[matter].routes == ("expectation",) and found[matter].score == 0.6


def test_routes_alone_is_q3_and_an_empty_query_finds_nothing(
    conn: psycopg.Connection, tmp_path: Path
) -> None:
    blobs = BlobStore(tmp_path / "b", FAKE_ROOT_SECRET)
    record(conn, blobs, courier("ZX-1", "2026-11-14T10:00:00Z"))
    assert cand.routes(conn, cand.Query()) == []
    # as Q3 states it: the parcel by its key, and no hop back from it to its matter
    assert [r for _, r, _ in cand.routes(conn, cand.Query(keys=(("tracking_number", "zx-1"),)))] == [["key"]]
    back = cand.Query(keys=(("tracking_number", "zx-1"),), roles_back=True)
    ranked = cand.routes(conn, back)
    assert [r for _, r, _ in ranked] == [["key"], ["graph"]]
    assert [s for _, _, s in ranked] == [1.0, 0.5]
