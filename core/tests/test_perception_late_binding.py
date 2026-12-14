"""Late binding (B6, 3 Dec): a structured record that waited (`fieldmap` `skipped = "waits"`: the binder saw a
matter that could take it and chose none) binds when an expectation that awaits it opens later.

- long-204 m6, in miniature: the courier's record comes before the shop's order mail (a late mail); only a
  sale is in sight, so the record waits; the order mail then opens a purchase that awaits the shipment at the
  record's time, and the record joins it;
- long-204 m2, in miniature: the user's own word opened the purchase and moved nothing (an order held, the
  purchase awaits no shipment yet), so the record waits beside it; the shop's order mail then takes the
  order step, the purchase awaits the shipment, and the record joins it.

The re-binding is the record's own field map run again over the store as it now is, through the executor
(the same plan, the same association rows), in the transaction of the item that opened the expectation; in
the records' time order; a delivery again changes nothing."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest

from pisa.perception.store import binder as B
from pisa.perception.store.blobs import BlobStore
from pisa.perception.tools import fieldmap
from pisa.perception.tools.executor import execute_record
from pisa.perception.tools.prompt import Card
from tests.perception_examples import FAKE_ROOT_SECRET
from tests.test_perception_copass import MAPS, TYPES, courier, mail, passes, run, step
from tests.test_perception_expectations import events_of, fresh_store, order_mail, order_plan, rows

# a bar no candidate passes: the binder proposes none, so a record beside a free matter waits
HIGH = B.weights_from({"format": "binder-1", "bar": 100.0, "margin": 0.0, "weights": {}})
SHIPPED_AT = "2026-11-14T10:00:00Z"  # inside the order's shipment window (13 to 17 Nov)
DELIVERED_AT = "2026-11-17T10:00:00Z"  # inside the delivery window the shipment arms (16 to 18 Nov)


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    with fresh_store(test_database_url, "_late") as c:
        yield c


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)


def record(conn: psycopg.Connection, blobs: BlobStore, obs: dict[str, Any]) -> fieldmap.FieldPlan:
    fp, ex = execute_record(
        conn, obs, maps=MAPS, binder=HIGH, types=TYPES, gate=passes, blobs=blobs, owner_zone="Europe/Rome",
        field_maps=MAPS,
    )  # fmt: skip
    assert ex.ingest.status in ("inserted", "revised", "duplicate"), ex.ingest
    return fp


def sold(conn: psycopg.Connection, blobs: BlobStore) -> UUID:
    """A marketplace sale, open and holding no parcel: a matter the courier's record could go to."""
    obs = mail("<s1@swapshelf.example>", "Your item sold: order SW-30417.", when="2026-11-12T08:00:00Z")
    return run(conn, blobs, obs, [
        step("n1", "graph.create_node", type="matter.sale", evidence=[{"segment": "s1", "slot": "kind"}]),
        step("n2", "graph.create_node", type="event.order_placed", evidence=[{"segment": "s1"}],
             attrs={"relation": "opens"}),
        step("n3", "graph.create_edge", **{"from": "$n2", "to": "$n1", "type": "part_of",
                                           "evidence": [{"segment": "s1"}]}),
    ])["n1"]  # fmt: skip


def told(conn: psycopg.Connection, blobs: BlobStore) -> UUID:
    """The user's own chat says they ordered the lamp: it opens a purchase and moves nothing (the order is the
    seller's to place), so the purchase awaits no shipment yet."""
    obs = mail(
        "<c1@app.example>", "I ordered the Arco desk lamp.", author="owner", sense="chat",
        proof="device_signature", when="2026-11-11T08:00:00Z",
    )  # fmt: skip
    return run(conn, blobs, obs, [
        step("n1", "graph.create_node", type="matter.purchase", evidence=[{"segment": "s1", "slot": "kind"}]),
        step("n2", "graph.create_node", type="event.order_placed", evidence=[{"segment": "s1"}],
             attrs={"relation": "opens"}),
        step("n3", "graph.create_edge", **{"from": "$n2", "to": "$n1", "type": "part_of",
                                           "evidence": [{"segment": "s1"}]}),
    ])["n1"]  # fmt: skip


def confirmed_by_the_shop(conn: psycopg.Connection, blobs: BlobStore, purchase: UUID) -> None:
    """The shop's order mail, read late, takes the order step on the purchase the user opened."""
    obs = order_mail()
    run(conn, blobs, obs, [
        step("n1", "graph.create_node", type="event.order_placed", evidence=[{"segment": "s1"}],
             attrs={"relation": "advances"}),
        step("n2", "graph.create_edge", **{"from": "$n1", "to": str(purchase), "type": "part_of",
                                           "evidence": [{"segment": "s1"}]}),
    ], cards=[Card(str(purchase), "matter.purchase")])  # fmt: skip


def late_order(conn: psycopg.Connection, blobs: BlobStore) -> UUID:
    obs = order_mail()
    return run(conn, blobs, obs, order_plan(obs))["n1"]


def bindings(conn: psycopg.Connection) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT o.revision, x.outcome, x.matter_id FROM perception.binding x "
        "JOIN perception.observation o ON o.id = x.observation_id ORDER BY o.revision"
    ).fetchall()


def snapshot(conn: psycopg.Connection) -> tuple[Any, ...]:
    """What a delivery again must leave as it was: live edges, nodes, bindings and expectations."""
    return (
        conn.execute(
            "SELECT type, from_id, to_id, grade FROM perception.edge WHERE upper_inf(sys) ORDER BY 1, 2, 3"
        ).fetchall(),
        conn.execute("SELECT type, count(*) FROM perception.node GROUP BY 1 ORDER BY 1").fetchall(),
        bindings(conn),
        conn.execute(
            "SELECT matter_id, rule_ref, event_type, state FROM perception.expectation ORDER BY 1, 2"
        ).fetchall(),
    )


def test_m6_a_record_that_waited_joins_the_purchase_a_late_order_mail_opens(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    sale = sold(conn, blobs)
    assert record(conn, blobs, courier("1", "in_transit", SHIPPED_AT)).skipped == "waits"
    assert bindings(conn) == [("1", "below_bar", None)]
    purchase = late_order(conn, blobs)
    assert events_of(conn, purchase) == ["event.order_placed", "event.shipped"]
    assert events_of(conn, sale) == ["event.order_placed"]
    got = rows(conn, purchase)
    assert ("expect.0", "shipped", "met") in got and ("expect.1", "delivered|at_pickup_point", "open") in got
    # joined by association, as a first pass would have joined it: no role edge, the join's row
    assert bindings(conn) == [("1", "joined", purchase)]
    roles = conn.execute(
        "SELECT label FROM perception.edge WHERE type = 'role' AND from_id = %s AND upper_inf(sys)",
        (purchase,),
    ).fetchall()
    assert ("parcel",) not in roles


def test_m2_a_record_beside_an_order_held_joins_once_the_shop_takes_the_order_step(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    purchase = told(conn, blobs)
    assert rows(conn, purchase) == []  # the user's word moved nothing: no shipment is awaited
    assert record(conn, blobs, courier("1", "in_transit", SHIPPED_AT)).skipped == "waits"
    confirmed_by_the_shop(conn, blobs, purchase)
    assert events_of(conn, purchase)[-1] == "event.shipped"
    got = rows(conn, purchase)
    assert ("expect.0", "shipped", "met") in got and ("expect.1", "delivered|at_pickup_point", "open") in got
    assert bindings(conn) == [("1", "joined", purchase)]


@pytest.mark.parametrize("delivered_first", [False, True])
def test_waiting_revisions_join_in_their_time_order_and_a_delivery_again_changes_nothing(
    conn: psycopg.Connection, blobs: BlobStore, delivered_first: bool
) -> None:
    """Two revisions of one parcel wait (in either arrival order); the late order mail places the shipment,
    whose wait for the delivery then places the next revision, in the records' time order. The same items
    delivered again change nothing."""
    sold(conn, blobs)
    first, second = courier("1", "in_transit", SHIPPED_AT), courier("2", "delivered", DELIVERED_AT)
    for obs in (second, first) if delivered_first else (first, second):
        assert record(conn, blobs, obs).skipped == "waits"
    purchase = late_order(conn, blobs)
    assert events_of(conn, purchase) == ["event.order_placed", "event.shipped", "event.delivered"]
    assert ("expect.1", "delivered|at_pickup_point", "met") in rows(conn, purchase)
    before = snapshot(conn)
    late_order(conn, blobs)
    record(conn, blobs, first)
    record(conn, blobs, second)
    assert snapshot(conn) == before


def test_a_record_no_wait_covers_keeps_waiting(conn: psycopg.Connection, blobs: BlobStore) -> None:
    """The order's shipment window (13 to 17 Nov) does not hold a record of 12 Nov, 12:00: the late order mail
    places nothing, and the record still opens nothing."""
    sold(conn, blobs)
    assert record(conn, blobs, courier("1", "in_transit", "2026-11-12T12:00:00Z")).skipped == "waits"
    purchase = late_order(conn, blobs)
    assert events_of(conn, purchase) == ["event.order_placed"]
    assert bindings(conn) == [("1", "below_bar", None)]
    kinds = conn.execute("SELECT type FROM perception.node WHERE class = 'matter' ORDER BY 1").fetchall()
    assert kinds == [("matter.purchase",), ("matter.sale",)]
