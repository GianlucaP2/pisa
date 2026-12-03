"""Identity (spec 7, M4's row; stage 0's identity bars): two different hard keys never merge (the collision
fault), a split after a merge restores the earlier world byte for byte, a reading never becomes a key, and a
parcel's label and its barcode bind a photo to the order's purchase through the key, at the grade the rules
allow."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql

from pisa.catalog import load
from pisa.perception.store import graph
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.dump import digest, dump, world
from pisa.perception.store.gate import Verdict
from pisa.perception.store.graph import FacetSpec, Op, Support
from pisa.perception.store.ingest import ingest
from pisa.perception.store.migrate import migrate
from pisa.perception.tools.executor import Executed, execute
from pisa.perception.tools.prompt import Card
from pisa.perception.tools.run import CatalogKeys
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET, fresh
from tests.test_perception_ingest import with_bytes

TYPES = load().graph
ZONE = "Europe/Rome"
TRACKING = "ZX-7731-204"


class ValidatesAll:
    """A key guard that validates every key: what the product does once a key type has a validator."""

    def check_key(self, shown: Any, pointer: Any, facet: str, issuer: str, *, text: str | None) -> str | None:
        return None

    def validated(self, facet: str, issuer: str) -> bool:
        return True


def passes(_obs: Any) -> Verdict:
    return Verdict(True, (), {}, ())


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_ident"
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


def obs_id(obs: dict[str, Any]) -> bytes:
    return bytes.fromhex(obs["id"].removeprefix("sha256:"))


def stored(conn: psycopg.Connection, blobs: BlobStore, *names: str) -> dict[str, bytes]:
    """The examples ingested with bytes behind their blobs: name -> observation id."""
    out = {}
    for name in names:
        obs, media = with_bytes(fresh(name))
        result = ingest(conn, obs, gate=passes, blobs=blobs, media=media)
        assert result.status in ("inserted", "revised"), result.codes
        out[name] = obs_id(obs)
    return out


def seg(conn: psycopg.Connection, observation: bytes, idx: int = 0) -> bytes:
    row = conn.execute(
        "SELECT id FROM perception.segment WHERE observation_id = %s ORDER BY idx OFFSET %s LIMIT 1",
        (observation, idx),
    ).fetchone()
    assert row is not None
    return bytes(row[0])


def ev(conn: psycopg.Connection, observation: bytes, idx: int = 0, by: str = "code", **kw: Any) -> Support:
    return Support("evidence", by, observation, seg(conn, observation, idx), **kw)


def entity(conn: psycopg.Connection, observation: bytes, idx: int, type_: str = "order") -> UUID:
    w = graph.create_node(
        conn, Op("model", turn_id=uuid4()), type=type_, cls="entity", supports=[ev(conn, observation, idx)]
    )
    assert w.accepted and w.target_id is not None, w.codes
    return w.target_id


def canonicals(conn: psycopg.Connection) -> int:
    row = conn.execute("SELECT count(DISTINCT canonical_id) FROM perception.node").fetchone()
    return int(row[0]) if row else 0


MAIL, COURIER, CHAT, PHOTO = "a_order_mail", "g_courier_status", "b_chat_turn", "d_photo_glance"
CAL = "c_calendar_event"


# -- the collision fault: two different hard keys never merge ---------------------------------------------


@pytest.mark.parametrize("strength", ["key", "soft"])
def test_two_orders_whose_keys_differ_by_one_character_stay_two(
    conn: psycopg.Connection, blobs: BlobStore, strength: str
) -> None:
    with conn.transaction():
        o = stored(conn, blobs, MAIL, COURIER)
        a, b = entity(conn, o[MAIL], 1), entity(conn, o[COURIER], 0)
        graph.add_facet(
            conn,
            Op("code"),
            a,
            FacetSpec("order_number", "lo-48213", strength, supports=(ev(conn, o[MAIL], 2),)),
        )
        graph.add_facet(
            conn,
            Op("code"),
            b,
            FacetSpec("order_number", "lo-48231", strength, supports=(ev(conn, o[COURIER], 1),)),
        )
        w = graph.propose_same_as(
            conn,
            Op("model", turn_id=uuid4()),
            a,
            b,
            supports=[ev(conn, o[COURIER], 1, "model")],
            corroboration="strict",
        )
    # two validated keys of one name refuse the merge; two soft keys are no hard keys: a proposal only
    assert w.state == ("refused" if strength == "key" else "proposed")
    assert canonicals(conn) == 2


# -- split after merge ------------------------------------------------------------------------------------


def _merge_by_key(conn: psycopg.Connection, o: dict[str, bytes], a: UUID, b: UUID) -> UUID:
    graph.add_facet(
        conn, Op("code"), a, FacetSpec("order_number", "lo-48213", "key", supports=(ev(conn, o[MAIL], 2),))
    )
    graph.add_facet(
        conn,
        Op("code"),
        b,
        FacetSpec("order_number", "lo-48213", "attribute", supports=(ev(conn, o[COURIER], 1),)),
    )
    w = graph.propose_same_as(
        conn,
        Op("model", turn_id=uuid4()),
        a,
        b,
        supports=[ev(conn, o[COURIER], 1, "model")],
        corroboration="strict",
    )
    assert w.state == "accepted_by_key" and w.target_id is not None
    return w.target_id


def test_a_split_after_a_merge_restores_the_earlier_world_byte_for_byte(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    with conn.transaction():
        o = stored(conn, blobs, MAIL, COURIER, CHAT)
        a, b = entity(conn, o[MAIL], 1), entity(conn, o[COURIER], 0)
        graph.add_facet(
            conn,
            Op("code"),
            a,
            FacetSpec("order_number", "lo-48213", "key", supports=(ev(conn, o[MAIL], 2),)),
        )
        graph.add_facet(
            conn,
            Op("code"),
            b,
            FacetSpec("order_number", "lo-48213", "attribute", supports=(ev(conn, o[COURIER], 1),)),
        )
    before, history = world(conn), dump(conn)
    with conn.transaction():
        merged = graph.propose_same_as(
            conn,
            Op("model", turn_id=uuid4()),
            a,
            b,
            supports=[ev(conn, o[COURIER], 1, "model")],
            corroboration="strict",
        )
    assert merged.state == "accepted_by_key" and merged.target_id is not None
    assert canonicals(conn) == 1 and world(conn) != before
    with conn.transaction():
        split = graph.split_same_as(conn, Op("owner"), merged.target_id, answer=o[CHAT])
    assert split.accepted and split.codes == ("split",) and split.state == "rejected"
    after = world(conn)
    assert after == before and digest(after) == digest(before)
    assert dump(conn) != history  # the history is kept: the merge and the split are versions and journal rows
    statuses = conn.execute(
        "SELECT status FROM perception.edge WHERE edge_id = %s ORDER BY ver", (merged.target_id,)
    ).fetchall()
    assert statuses == [("live",), ("rejected",)]
    with conn.transaction():  # the same proposal is never asked again
        again = graph.propose_same_as(
            conn,
            Op("model", turn_id=uuid4()),
            a,
            b,
            supports=[ev(conn, o[COURIER], 1, "model")],
            corroboration="strict",
        )
    assert again.codes == ("edge_rejected",) and world(conn) == before


def test_splitting_one_link_of_a_three_node_cluster_keeps_the_other_merge(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    with conn.transaction():
        o = stored(conn, blobs, MAIL, COURIER, CHAT, CAL)
        a, b, c = entity(conn, o[MAIL], 1), entity(conn, o[COURIER], 0), entity(conn, o[CAL], 0)
        graph.add_facet(
            conn,
            Op("code"),
            c,
            FacetSpec("order_number", "lo-48213", "attribute", supports=(ev(conn, o[CAL], 0),)),
        )
    with conn.transaction():
        _merge_by_key(conn, o, a, b)
    only_ab = world(conn)
    with conn.transaction():
        bc = graph.propose_same_as(
            conn,
            Op("model", turn_id=uuid4()),
            c,
            b,
            supports=[ev(conn, o[CAL], 0, "model")],
            corroboration="strict",
        )
    assert bc.state == "accepted_by_key" and bc.target_id is not None and canonicals(conn) == 1
    with conn.transaction():
        graph.split_same_as(conn, Op("owner"), bc.target_id, answer=o[CHAT])
    assert canonicals(conn) == 2 and world(conn) == only_ab  # c is alone again; a and b stay one


def test_only_the_users_proven_word_splits_a_live_merge(conn: psycopg.Connection, blobs: BlobStore) -> None:
    with conn.transaction():
        o = stored(conn, blobs, MAIL, COURIER, CHAT)
        a, b = entity(conn, o[MAIL], 1), entity(conn, o[COURIER], 0)
        edge = _merge_by_key(conn, o, a, b)
    with conn.transaction():
        assert graph.split_same_as(conn, Op("model"), edge, answer=o[CHAT]).codes == ("bad_actor",)
        assert graph.split_same_as(conn, Op("owner"), edge, answer=o[MAIL]).codes == ("owner_not_proven",)
        assert graph.split_same_as(conn, Op("owner"), uuid4(), answer=o[CHAT]).codes == ("unknown_edge",)
    assert canonicals(conn) == 1


# -- a reading never becomes a key ------------------------------------------------------------------------


def _reading_support(conn: psycopg.Connection, photo: bytes) -> Support:
    """The scene-text reading of the label (segment s2 of the photo, description d1): taken as read."""
    return Support("evidence", "code", photo, seg(conn, photo, 1), as_read=True)


@pytest.mark.parametrize("strength", ["key", "soft"])
def test_a_key_facet_on_a_reading_is_refused_by_the_store(
    conn: psycopg.Connection, blobs: BlobStore, strength: str
) -> None:
    with conn.transaction():
        o = stored(conn, blobs, PHOTO)
        parcel = entity(conn, o[PHOTO], 0, "parcel")
        refused = graph.add_facet(
            conn,
            Op("code"),
            parcel,
            FacetSpec("tracking_number", "zx-7731-2", strength, supports=(_reading_support(conn, o[PHOTO]),)),
        )
        kept = graph.add_facet(
            conn,
            Op("code"),
            parcel,
            FacetSpec(
                "tracking_number", "zx-7731-2", "attribute", supports=(_reading_support(conn, o[PHOTO]),)
            ),
        )
        decoded = graph.add_facet(
            conn,
            Op("code"),
            parcel,
            FacetSpec("tracking_number", "zx-7731-204", strength, supports=(ev(conn, o[PHOTO], 2),)),
        )
    assert refused.codes == ("key_from_reading",) and not refused.accepted
    assert kept.accepted and decoded.accepted
    rows = conn.execute("SELECT strength, value_norm FROM perception.facet ORDER BY value_norm").fetchall()
    assert rows == [("attribute", "zx-7731-2"), (strength, "zx-7731-204")]


def test_a_node_created_with_a_key_read_from_a_label_keeps_no_key(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    with conn.transaction():
        o = stored(conn, blobs, PHOTO)
        w = graph.create_node(
            conn,
            Op("code"),
            type="parcel",
            cls="entity",
            supports=[ev(conn, o[PHOTO], 0)],
            facets=[
                FacetSpec("tracking_number", "zx-7731-2", "key", supports=(_reading_support(conn, o[PHOTO]),))
            ],
        )
    assert w.accepted and [f.codes for f in w.facets] == [("key_from_reading",)]
    assert conn.execute("SELECT count(*) FROM perception.facet").fetchone() == (0,)


def run(
    conn: psycopg.Connection, blobs: BlobStore, name: str, plan: list[Any], keys: Any, **kw: Any
) -> Executed:
    obs, media = with_bytes(fresh(name))
    return execute(
        conn,
        obs,
        plan,
        types=TYPES,
        gate=passes,
        blobs=blobs,
        owner_zone=ZONE,
        media=media,
        image_size=lambda _b: (1200, 1600),
        keys=keys,
        **kw,
    )


def step(ref: str, tool: str, **arguments: Any) -> dict[str, Any]:
    return {"ref": ref, "tool": tool, "arguments": {**arguments, "reason": "test"}}


def first(ex: Executed, ref: str) -> Any:
    return next(s.result for s in ex.steps if s.ref == ref)


@pytest.mark.parametrize("keys", [ValidatesAll(), CatalogKeys()], ids=["all-validated", "product"])
def test_the_tools_demote_a_key_pointed_at_a_label_reading_and_keep_the_decoded_code(
    conn: psycopg.Connection, blobs: BlobStore, keys: Any
) -> None:
    plan = [
        step(
            "n1",
            "graph.create_node",
            type="parcel",
            evidence=[{"segment": "s1"}],
            facets=[
                {"name": "tracking_number", "value": {"segment": "s2", "description": "d1", "slot": "key"}}
            ],
        ),
        step(
            "n2",
            "graph.create_node",
            type="parcel",
            evidence=[{"segment": "s1"}, {"segment": "s3"}],
            facets=[
                {"name": "tracking_number", "value": {"segment": "s3", "description": "d2", "slot": "key"}}
            ],
        ),
    ]
    ex = run(conn, blobs, PHOTO, plan, keys)
    label, code = first(ex, "n1").structured, first(ex, "n2").structured
    assert label["facets"] == [{"name": "tracking_number", "strength": "attribute"}]
    assert {"field": "/facets/0", "code": "key_demoted"} in label["rejected"]
    strength = "key" if isinstance(keys, ValidatesAll) else "soft"
    assert code["facets"] == [{"name": "tracking_number", "strength": strength}], first(ex, "n2").refusals
    read_keys = conn.execute(
        "SELECT count(*) FROM perception.facet f JOIN perception.support s ON s.target_kind = 'facet' "
        "AND s.target_id = f.id WHERE f.strength IN ('key', 'soft') AND s.as_read"
    ).fetchone()
    assert read_keys == (0,)


# -- the label and the barcode bind the photo to the order's purchase through the key -----------------------


def _purchase(conn: psycopg.Connection, blobs: BlobStore, keys: Any) -> tuple[str, str]:
    """The order mail opens the purchase (its order role); the courier record binds the parcel by its tracking
    number and adds its delivery. Returns (the purchase, the parcel)."""
    order = [
        step(
            "n1",
            "graph.create_node",
            type="order",
            evidence=[{"segment": "s3"}],
            facets=[
                {
                    "name": "order_number",
                    "value": {"segment": "s3", "from": "s3.1.3", "to": "s3.1.5", "slot": "key"},
                }
            ],
        ),
        step("n2", "graph.create_node", type="matter.purchase", evidence=[{"segment": "s3", "slot": "kind"}]),
        step(
            "n3",
            "graph.create_node",
            type="event.order_placed",
            evidence=[{"segment": "s3", "slot": "kind"}],
            attrs={"relation": "opens"},
        ),
        step(
            "n4",
            "graph.create_edge",
            **{"from": "$n3", "to": "$n2", "type": "part_of", "evidence": [{"segment": "s3"}]},
        ),
        step(
            "n5",
            "graph.create_edge",
            **{"from": "$n2", "to": "$n1", "type": "role", "label": "order", "evidence": [{"segment": "s3"}]},
        ),
    ]
    ex = run(conn, blobs, MAIL, order, keys)
    matter = str(ex.made["n2"])
    courier = [
        step(
            "n1",
            "graph.create_node",
            type="parcel",
            evidence=[{"segment": "s2"}],
            facets=[{"name": "tracking_number", "value": {"segment": "s2", "slot": "key"}}],
        ),
        step(
            "n2",
            "graph.create_edge",
            **{
                "from": matter,
                "to": "$n1",
                "type": "role",
                "label": "parcel",
                "evidence": [{"segment": "s2"}],
            },
        ),
    ]
    ex = run(
        conn, blobs, COURIER, courier, keys, cards=[Card(node=matter, type="matter.purchase")], actor="code"
    )
    assert not any(s.result.is_error for s in ex.steps), [s.result.code for s in ex.steps]
    return matter, str(ex.made["n1"])


def _photo_plan(matter: str, pointer: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        step(
            "n1",
            "graph.create_node",
            type="event.delivered",
            evidence=[pointer],
            attrs={"relation": "restates"},
        ),
        step(
            "n2",
            "graph.create_edge",
            **{"from": "$n1", "to": matter, "type": "part_of", "evidence": [pointer]},
        ),
    ]


BARCODE = {"segment": "s3", "description": "d2"}
LABEL = {"segment": "s2", "description": "d1"}


@pytest.mark.parametrize(
    ("keys", "pointer", "grade"),
    [
        (ValidatesAll(), BARCODE, "confirmed"),  # a decoded code with a valid check is a key's other side
        (ValidatesAll(), LABEL, "hypothesis"),  # a label read by a reader never matches a key
        (CatalogKeys(), BARCODE, "hypothesis"),  # a tracking number has no validator: it is soft
        (CatalogKeys(), LABEL, "hypothesis"),
    ],
    ids=["validated-barcode", "validated-label", "product-barcode", "product-label"],
)
def test_a_photo_of_the_parcel_binds_to_the_order_s_purchase_at_the_grade_the_rules_allow(
    conn: psycopg.Connection, blobs: BlobStore, keys: Any, pointer: dict[str, Any], grade: str
) -> None:
    matter, parcel = _purchase(conn, blobs, keys)
    cards = [Card(node=matter, type="matter.purchase"), Card(node=parcel, type="parcel")]
    ex = run(conn, blobs, PHOTO, _photo_plan(matter, pointer), keys, cards=cards)
    edge = first(ex, "n2")
    assert not edge.is_error, edge.code
    assert edge.structured["grade"] == grade
    basis = ["evidence", "key_match"] if grade == "confirmed" else ["evidence"]
    assert edge.structured["basis"] == basis
    if grade == "confirmed":  # the key match rests on the decoded code, never on the label's reading
        row = conn.execute(
            "SELECT s.as_read, p.fidelity FROM perception.support s JOIN perception.segment g ON "
            "g.id = s.segment_id JOIN perception.part p ON p.observation_id = g.observation_id AND "
            "p.part_id = g.part_id WHERE s.kind = 'key_match' AND s.target_id = %s",
            (edge.target,),
        ).fetchall()
        assert row == [(False, "source")]
