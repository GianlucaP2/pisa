"""Mention linking (`pisa.perception.store.mentions`, run by the executor after a plan) on a real store: the
`stated` route (a key, soft key or name stated whole), the `author` route (the words of an actor the store
knows: a named counterpart, the user, a record's party), no mention from an instruction segment, a reading
kept as read, idempotence, erasure with the observation, and that a mention is no support: it grades nothing
and makes nothing local. Synthetic data only, `example` hosts."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import UUID

import psycopg
import pytest
from psycopg import sql

from pisa.catalog import load
from pisa.perception.adapters import observe
from pisa.perception.observation import segment_id
from pisa.perception.store import graph, mentions
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.gate import Verdict
from pisa.perception.store.graph import FacetSpec, Op, Support
from pisa.perception.store.ingest import ingest
from pisa.perception.store.migrate import migrate
from pisa.perception.tools.executor import execute
from pisa.perception.tools.importer import import_card
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET, fresh
from tests.test_perception_ingest import with_bytes

CATALOG = load()
TYPES = CATALOG.graph
ZONE = "Europe/Rome"


def passes(_obs: Any) -> Verdict:
    return Verdict(True, (), {}, ())


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_mentions"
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


def oid(obs: dict[str, Any]) -> bytes:
    return bytes.fromhex(obs["id"].removeprefix("sha256:"))


def sid(obs: dict[str, Any], local: str) -> bytes:
    seg = next(s for s in obs["data"]["segments"] if s["id"] == local)
    return bytes.fromhex(segment_id(obs["id"], seg["part"], seg["selector"]))


def stored(
    conn: psycopg.Connection,
    blobs: BlobStore,
    obs: dict[str, Any],
    gate: Any = passes,
    media: dict[str, bytes] | None = None,
) -> None:
    with conn.transaction():
        assert ingest(conn, obs, gate=gate, blobs=blobs, media=media).status == "inserted"


def entity(
    conn: psycopg.Connection, obs: dict[str, Any], local: str, type_: str, *facets: tuple[str, str, str]
) -> UUID:
    """An entity node made by code, supported on one segment, with (name, strength, value) facets."""
    support = Support("evidence", "code", oid(obs), sid(obs, local))
    specs = tuple(FacetSpec(n, v, strength=s, value_shown=v, supports=(support,)) for n, s, v in facets)
    with conn.transaction():
        w = graph.create_node(
            conn, Op("code", agent="test"), type=type_, cls="entity", supports=[support], facets=specs
        )
    assert w.accepted and w.target_id is not None, w.codes
    return w.target_id


def link(conn: psycopg.Connection, obs: dict[str, Any], **kw: Any) -> list[mentions.Mention]:
    with conn.transaction():
        return mentions.link(conn, obs, **kw)


def rows(conn: psycopg.Connection) -> list[tuple[UUID, bytes, str, str, bool]]:
    return [
        (r[0], bytes(r[1]), r[2], r[3], r[4])
        for r in conn.execute(
            "SELECT node_id, segment_id, route, facet, as_read FROM perception.mention ORDER BY 1, 2"
        ).fetchall()
    ]


def count(conn: psycopg.Connection, query: str, *args: Any) -> int:
    row = conn.execute(query, args).fetchone()  # type: ignore[arg-type]
    return int(row[0]) if row else 0


def test_a_stated_key_or_name_links_each_segment_that_states_it_whole(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    mail = fresh("a_order_mail")
    stored(conn, blobs, mail)
    order = entity(conn, mail, "s3", "order", ("order_number", "soft", "lo-48213"))
    luca = entity(conn, mail, "s2", "person", ("name", "name", "luca"))
    partial = entity(conn, mail, "s3", "order", ("order_number", "soft", "lo-4821"))  # never whole
    supports = count(conn, "SELECT count(*) FROM perception.support")
    made = link(conn, mail)
    got = {(m.node, m.segment) for m in made if m.route == "stated"}
    # the subject (s1) and the confirmation (s3) state the order number; "Hi Luca" (s2) and the user's
    # quoted line (s4: "Luca wrote") name the person: a quote names what it states
    assert got == {
        (order, sid(mail, "s1")),
        (order, sid(mail, "s3")),
        (luca, sid(mail, "s2")),
        (luca, sid(mail, "s4")),
    }
    assert all(
        m.facet == ("order_number" if m.node == order else "name") for m in made if m.route == "stated"
    )
    assert partial not in {m.node for m in made}
    # a mention is no support, and one journal row each
    assert count(conn, "SELECT count(*) FROM perception.support") == supports
    assert count(conn, "SELECT count(*) FROM perception.change_log WHERE op = 'mention'") == len(made)
    assert link(conn, mail) == []  # idempotent


def test_the_author_route_links_a_named_counterparts_own_words_and_never_a_quote(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    mail = fresh("a_order_mail")  # from "Lumen & Oak"
    stored(conn, blobs, mail)
    shop = entity(conn, mail, "s2", "org", ("name", "name", "lumen & oak"))
    made = link(conn, mail)
    authored = {m.segment for m in made if m.node == shop and m.route == "author"}
    assert authored == {sid(mail, "s1"), sid(mail, "s2"), sid(mail, "s3")}  # s4 is the user's quoted line
    assert all(m.facet == "" for m in made if m.route == "author")


def test_no_author_when_two_clusters_hold_the_name_or_the_sender_is_a_lookalike(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    mail = fresh("a_order_mail")
    stored(conn, blobs, mail)
    entity(conn, mail, "s2", "org", ("name", "name", "lumen & oak"))
    entity(conn, mail, "s3", "org", ("name", "name", "lumen & oak"))
    with conn.transaction():
        assert mentions.actor_of(conn, oid(mail)) is None
    conn.execute("UPDATE perception.observation SET trust = 'lookalike' WHERE id = %s", (oid(mail),))
    with conn.transaction():
        assert mentions.actor_of(conn, oid(mail)) is None


def test_the_users_own_words_mention_the_user(conn: psycopg.Connection, blobs: BlobStore) -> None:
    raw = (
        b"BEGIN:VCARD\r\nVERSION:4.0\r\nUID:urn:uuid:00000000-0000-4000-8000-000000000001\r\n"
        b"FN:Luca Example\r\nEMAIL:luca@mail.example\r\nREV:20261101T120000Z\r\nEND:VCARD\r\n"
    )
    card = observe(
        "contacts", raw, {"book": "b-1", "device": "iphone-1", "op_id": "op-1", "own": True}, CATALOG
    )
    got = import_card(conn, card, types=TYPES, gate=passes, blobs=blobs, owner_zone=ZONE)
    (user,) = got.nodes
    turn = fresh("b_chat_turn")  # the user's own chat turn, a signed device op
    stored(conn, blobs, turn)
    made = link(conn, turn)
    assert [(m.node, m.segment, m.route) for m in made] == [(user, sid(turn, "s1"), "author")]


def test_a_record_s_fields_mention_its_source_s_party(conn: psycopg.Connection, blobs: BlobStore) -> None:
    record = fresh("g_courier_status")
    stored(conn, blobs, record)
    courier = entity(conn, record, "s1", "org", ("name", "name", "pacco rapido"))
    parties = [("api.courier", "org")]
    with conn.transaction():
        assert mentions.actor_of(conn, oid(record), parties) == courier
        assert mentions.actor_of(conn, oid(record)) is None  # no party declared: unknown
    made = link(conn, record, parties=parties)
    system = {s["id"] for s in record["data"]["segments"] if s["author"] == "system"}
    assert {m.segment for m in made if m.route == "author"} == {sid(record, s) for s in system}


def test_no_mention_from_an_instruction_segment(conn: psycopg.Connection, blobs: BlobStore) -> None:
    mail = fresh("a_order_mail")
    injected = sid(mail, "s3").hex()

    def gate(_obs: Any) -> Verdict:
        return Verdict(True, (), {injected: "injected"}, ())

    stored(conn, blobs, mail, gate)
    order = entity(conn, mail, "s1", "order", ("order_number", "soft", "lo-48213"))
    made = link(conn, mail)
    assert {m.segment for m in made if m.node == order} == {sid(mail, "s1")}


def test_a_reading_mentions_as_read_and_a_decoded_code_does_not(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    photo, media = with_bytes(fresh("d_photo_glance"))
    stored(conn, blobs, photo, media=media)
    shop = entity(conn, photo, "s2", "org", ("name", "name", "lumen & oak"))
    parcel = entity(conn, photo, "s3", "parcel", ("tracking_number", "soft", "zx-7731-204"))
    link(conn, photo)
    assert rows(conn) == sorted(
        [
            (shop, sid(photo, "s2"), "stated", "name", True),  # scene text: a reading
            (parcel, sid(photo, "s3"), "stated", "tracking_number", False),  # a decoded code, check ok
        ]
    )


def test_a_mention_goes_with_its_observation_and_its_node(conn: psycopg.Connection, blobs: BlobStore) -> None:
    mail = fresh("a_order_mail")
    stored(conn, blobs, mail)
    entity(conn, mail, "s3", "order", ("order_number", "soft", "lo-48213"))
    link(conn, mail)
    assert count(conn, "SELECT count(*) FROM perception.mention") == 2
    with conn.transaction():
        conn.execute("SET LOCAL perception.erasing = on")
        conn.execute("DELETE FROM perception.observation WHERE id = %s", (oid(mail),))
    assert count(conn, "SELECT count(*) FROM perception.mention") == 0


def test_the_executor_links_after_the_plan_and_a_mention_grades_nothing(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    first = fresh("a_order_mail")
    stored(conn, blobs, first)
    order = entity(conn, first, "s3", "order", ("order_number", "soft", "lo-48213"))
    invoice, media = with_bytes(fresh("f_invoice_mail"))  # states the order number in its subject
    before = count(conn, "SELECT count(*) FROM perception.support")
    ex = execute(conn, invoice, [], types=TYPES, gate=passes, blobs=blobs, owner_zone=ZONE, media=media)
    assert ex.ingest.status == "inserted"
    linked = {node for node, *_ in rows(conn)}
    assert order in linked
    # no support was written, so the invoice is no observation that supports the order (V5 locality)
    assert count(conn, "SELECT count(*) FROM perception.support") == before
    assert (
        count(
            conn,
            "SELECT count(*) FROM perception.support WHERE observation_id = %s",
            oid(invoice),
        )
        == 0
    )
