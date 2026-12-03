"""D17 (`pisa.perception.store.binder.same_identity`): one key of one anchored issuer is one thing.

A key with no validator is `soft` and unique nowhere, so a plan can make a second `order` for a number the
store already holds, and open a second purchase for it. When the same anchored party (or the user) made
both statements, the executor answers such a step with the stored node (`created: false`; journal code
`key_same_issuer` for the entity, `matter_same_identity` for the matter) and nothing is made twice. The same
number from a look-alike sender, or from a shop nothing anchors, stays two things."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import UUID

import psycopg
import pytest
from psycopg import sql

from pisa.perception.store import binder
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.migrate import migrate
from tests import test_perception_party_address as pa
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET

SHOP, LOOKALIKE = pa.SHOP, pa.LOOKALIKE


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_sameidentity"
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = urlunparse(parsed._replace(path=f"/{name}"))
    migrate(url)
    with psycopg.connect(url, autocommit=True) as c:
        yield c
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)


def shop_mail(n: int, when: str, first: str, sender: str = f"orders@{SHOP}", auth: str | None = None) -> Any:
    """A mail of the shop's (or of `sender`): `first`, then the order number alone on its line."""
    domain = sender.rpartition("@")[2]
    return pa.mail(f"<a{n}@{domain}>", sender, [first, "LO-1001"], when, auth=auth)


def opened(conn: psycopg.Connection, blobs: BlobStore, *, anchored: bool = True) -> UUID:
    """The shop's confirmation opens the purchase and its order (a soft key); with `anchored`, the user's own
    mail to the shop's address then joins it and binds the shop: an anchored party of the matter."""
    plan = pa.opener() + pa.event("$n1", "order_placed", relation="opens")
    matter = pa.run(conn, blobs, shop_mail(1, "2026-11-10T08:00:00Z", "Your order is confirmed."), plan)["n1"]
    if anchored:
        pa.anchors_the_shop(conn, blobs, matter)
    return matter


def count(conn: psycopg.Connection, type_: str) -> int:
    row = conn.execute(
        "SELECT count(DISTINCT canonical_id) FROM perception.node WHERE type = %s AND status <> 'retired'",
        (type_,),
    ).fetchone()
    assert row is not None
    return int(row[0])


def journal(conn: psycopg.Connection, code: str) -> int:
    row = conn.execute(
        "SELECT count(*) FROM perception.change_log WHERE op = 'tool_call' AND %s = ANY(codes)", (code,)
    ).fetchone()
    assert row is not None
    return int(row[0])


def test_a_second_order_for_the_anchored_shop_s_number_is_the_stored_order(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = opened(conn, blobs)
    plan = [
        pa.step("n1", "graph.create_node", type="order", evidence=[{"segment": "s2"}],
                facets=[{"name": "order_number", "value": {"segment": "s2", "slot": "key"}}]),
        pa.step("n2", "graph.create_edge", **{"from": str(matter), "to": "$n1", "type": "role",
                "label": "order", "evidence": [{"segment": "s2"}]}),
        *pa.event(matter, "shipped"),
    ]  # fmt: skip
    packed = shop_mail(2, "2026-11-12T08:00:00Z", "We have packed your order.")
    made = pa.run(conn, blobs, packed, plan, matter)
    assert count(conn, "order") == 1
    assert journal(conn, binder.KEY_SAME_ISSUER) == 1
    # the stored order holds the number once, stated by both mails
    stated = conn.execute(
        "SELECT count(DISTINCT s.observation_id) FROM perception.facet f JOIN perception.support s "
        "ON s.target_kind = 'facet' AND s.target_id = f.id WHERE f.node_id = %s AND f.name = 'order_number' "
        "AND upper_inf(f.sys)",
        (made["n1"],),
    ).fetchone()
    assert stated is not None and stated[0] == 2


def test_a_second_purchase_for_the_anchored_shop_s_number_is_the_stored_purchase(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = opened(conn, blobs)
    plan = pa.opener() + pa.event("$n1", "shipped")
    made = pa.run(conn, blobs, shop_mail(2, "2026-11-12T08:00:00Z", "Your order has shipped."), plan)
    assert made["n1"] == matter  # the step that would open a purchase answers with the stored one
    assert (count(conn, "matter.purchase"), count(conn, "order")) == (1, 1)
    assert journal(conn, binder.MATTER_SAME_IDENTITY) == 1 and journal(conn, binder.KEY_SAME_ISSUER) == 1
    joined = conn.execute(
        "SELECT to_id FROM perception.edge WHERE from_id = %s AND type = 'part_of' AND status = 'live' "
        "AND upper_inf(sys)",
        (made["n21"],),
    ).fetchall()
    assert joined == [(matter,)]  # the mail's event is the stored matter's


def test_the_same_number_from_a_look_alike_sender_stays_a_second_purchase(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = opened(conn, blobs)
    forged = shop_mail(
        2, "2026-11-12T08:00:00Z", "Your order has shipped.", f"orders@{LOOKALIKE}", f"dkim:{LOOKALIKE}"
    )
    made = pa.run(conn, blobs, forged, pa.opener() + pa.event("$n1", "shipped"))
    assert made["n1"] != matter
    assert (count(conn, "matter.purchase"), count(conn, "order")) == (2, 2)
    assert journal(conn, binder.MATTER_SAME_IDENTITY) == 0 and journal(conn, binder.KEY_SAME_ISSUER) == 0


def test_the_same_number_from_a_shop_nothing_anchors_stays_a_second_purchase(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = opened(conn, blobs, anchored=False)
    again = shop_mail(2, "2026-11-12T08:00:00Z", "Your order has shipped.")
    made = pa.run(conn, blobs, again, pa.opener() + pa.event("$n1", "shipped"))
    assert made["n1"] != matter
    assert (count(conn, "matter.purchase"), count(conn, "order")) == (2, 2)
