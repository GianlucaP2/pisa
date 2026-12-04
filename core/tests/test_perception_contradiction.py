"""Contradiction across senses (`pisa.perception.store.contradiction`, spec 4.3, T5.5) on a real store.

The parcel life (spec 7's M5 check): the shop's mail, the courier's record and the user's photo agree on the
order, and the user's voice note says the lamp is black where the mail says brass: exactly one
contradiction, marked as read, that changes no grade and no state. Then each rule by itself: the entity,
role and event scopes; the slots the catalog says are single (a person's second address is none); one
observation, one author's copy, a quote and two revisions of one record never contradict themselves; an
instruction span raises nothing; a disagreement that goes away is cleared and comes back; idempotence; the
row dies with either support (erasure by provenance); and a property test that the detector writes nothing
but surprises."""

import hashlib
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import UUID

import psycopg
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from psycopg import sql
from psycopg.types.range import Range

from pisa.perception.adapters import observe
from pisa.perception.store import contradiction, graph
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.dump import world
from pisa.perception.store.graph import FacetSpec, Op, Support
from pisa.perception.store.ingest import ingest
from pisa.perception.store.migrate import migrate
from pisa.perception.tools import words as wordmod
from pisa.perception.tools.executor import execute
from pisa.perception.tools.prompt import Card
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET, fresh
from tests.test_perception_copass import (
    CATALOG,
    TYPES,
    candidates,
    count,
    courier,
    fieldmap_run,
    mail,
    obs_id,
    passes,
    run,
    step,
    words_of,
)
from tests.test_perception_ingest import with_bytes
from tests.test_perception_owner_open import AUDIO
from tests.test_perception_party_address import anchors_the_shop

ORDER = "LO-48213"
TRACKING = "ZX-7731-204"
CODE = Op("code", agent="test")


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_contra"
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


def surprises(conn: psycopg.Connection, state: str = "open") -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT scope, slot, as_read, observation_a, observation_b FROM perception.surprise "
        "WHERE state = %s ORDER BY slot, scope",
        (state,),
    ).fetchall()


def voice(capture: str, text: str, when: str) -> dict[str, Any]:
    """A voice note through the real adapter, every word of its transcript aligned to the audio."""
    raw_words = [(a, b) for sentence in wordmod.split(text) for a, b in sentence]
    align = [[a, b, round(0.2 + 0.3 * i, 1), round(0.4 + 0.3 * i, 1)] for i, (a, b) in enumerate(raw_words)]
    audio = {
        "file": "blobs/" + hashlib.sha256(AUDIO).hexdigest(),
        "media_type": "audio/wav",
        "size": len(AUDIO),
    }
    engine = {"name": "edge.transcribe", "version": "0"}
    raw = {
        "capture_id": capture, "device": "iphone-1", "op_id": f"op-{capture}",
        "started": "2026-11-17T17:40:00Z", "ended": when, "audio": audio,
        "speech": [0.2, 0.4 + 0.3 * len(raw_words)],
        "transcript": {"text": text, "lang": "en", "align": align, "engine": engine},
    }  # fmt: skip
    return observe("voice", raw, {}, CATALOG)


def transcript_words(obs: dict[str, Any], value: str) -> dict[str, Any]:
    """A pointer to `value`'s words in the voice note's transcript (the description's text)."""
    seg = obs["data"]["segments"][0]["id"]
    text = obs["data"]["descriptions"][0]["text"]
    at = text.index(value)
    hit = [
        (n, w)
        for n, sentence in enumerate(wordmod.split(text), 1)
        for w, (a, b) in enumerate(sentence, 1)
        if at <= a and b <= at + len(value)
    ]
    (fs, fw), (ls, lw) = hit[0], hit[-1]
    return {"segment": seg, "from": wordmod.word_id(seg, fs, fw), "to": wordmod.word_id(seg, ls, lw)}


# -- the parcel life ---------------------------------------------------------------------------------------


def shop_mail() -> dict[str, Any]:
    return mail(
        "<o1@lumen-oak.example>",
        f"Your order {ORDER} is confirmed: Arco desk lamp, brass, 89.00 EUR.\n"
        f"Your parcel {TRACKING} has left our store.",
        sender="orders@lumen-oak.example",
    )


def shop_plan(obs: dict[str, Any]) -> list[dict[str, Any]]:
    """The reader's plan for the shop's mail: the purchase, its order, item and parcel, and its opening."""
    text = obs["data"]["parts"][0]["text"]
    order = words_of(text, "s1", ORDER)
    colour = {**words_of(text, "s1", "brass"), "slot": "attribute"}
    tracking = words_of(text[text.index("Your parcel") :], "s2", TRACKING)  # word ids count in s2's own text
    role = "graph.create_edge"
    return [
        step("n1", "graph.create_node", type="matter.purchase", evidence=[{"segment": "s1", "slot": "kind"}]),
        step("n2", "graph.create_node", type="order", evidence=[{"segment": "s1"}], facets=[
            {"name": "order_number", "value": order}]),
        step("n3", "graph.create_node", type="product", evidence=[{"segment": "s1"}], facets=[
            {"name": "colour", "value": colour}]),
        step("n4", "graph.create_node", type="parcel", evidence=[{"segment": "s2"}], facets=[
            {"name": "tracking_number", "value": tracking}]),
        step("n5", "graph.create_node", type="event.order_placed", evidence=[{"segment": "s1"}],
             attrs={"relation": "opens"}),
        step("n6", role, **{"from": "$n5", "to": "$n1", "type": "part_of", "evidence": [{"segment": "s1"}]}),
        step("n7", role, **{"from": "$n1", "to": "$n2", "type": "role", "label": "order",
                            "evidence": [{"segment": "s1"}]}),
        step("n8", role, **{"from": "$n1", "to": "$n3", "type": "role", "label": "item",
                            "evidence": [{"segment": "s1"}]}),
        step("n9", role, **{"from": "$n1", "to": "$n4", "type": "role", "label": "parcel",
                            "evidence": [{"segment": "s2"}]}),
    ]  # fmt: skip


def the_matter(conn: psycopg.Connection) -> UUID:
    (row,) = conn.execute("SELECT id FROM perception.node WHERE class = 'matter'").fetchall()
    return row[0]


def photo_plan(matter: UUID) -> list[dict[str, Any]]:
    """The user's photo of the parcel: the decoded label is the delivered parcel of the shown matter."""
    return [
        step("n1", "graph.create_node", type="event.delivered", evidence=[{"segment": "s3"}],
             attrs={"relation": "advances"}),
        step("n2", "graph.create_edge", **{"from": "$n1", "to": str(matter), "type": "part_of",
                                           "evidence": [{"segment": "s3"}]}),
    ]  # fmt: skip


def voice_plan(obs: dict[str, Any], matter: UUID, colour: str = "black") -> list[dict[str, Any]]:
    """The user's voice note: the lamp that came, and its colour, bound as the matter's item."""
    seg = obs["data"]["segments"][0]["id"]
    pointer = {**transcript_words(obs, colour), "slot": "attribute"}
    return [
        step("n1", "graph.create_node", type="product", evidence=[{"segment": seg}],
             facets=[{"name": "colour", "value": pointer}]),
        step("n2", "graph.create_edge", **{"from": str(matter), "to": "$n1", "type": "role", "label": "item",
                                           "evidence": [{"segment": seg}]}),
    ]  # fmt: skip


def parcel_life(conn: psycopg.Connection, blobs: BlobStore) -> dict[str, Any]:
    shop = shop_mail()
    run(conn, blobs, shop, shop_plan(shop))
    anchors_the_shop(conn, blobs, the_matter(conn))  # the user's own mail to the shop: an anchored party
    record = courier("1", "in_transit", "2026-11-14T10:00:00Z")
    fieldmap_run(conn, blobs, record, candidates(conn))
    matter = the_matter(conn)
    photo, media = with_bytes(fresh("d_photo_glance"))
    ex = execute(
        conn, photo, photo_plan(matter), types=TYPES, gate=passes, blobs=blobs, owner_zone="Europe/Rome",
        cards=[Card(str(matter), "matter.purchase")], media=media, image_size=lambda _b: (1000, 1000),
        actor="model",
    )  # fmt: skip
    assert ex.ingest.status == "inserted" and not ex.refusals, ex.refusals
    note = voice("v-1", "The Lumen and Oak parcel arrived, but the lamp is black.", "2026-11-17T17:41:09Z")
    run_media(conn, blobs, note, voice_plan(note, matter), matter)
    return {"shop": shop, "record": record, "photo": photo, "voice": note, "matter": matter}


def run_media(
    conn: psycopg.Connection, blobs: BlobStore, obs: dict[str, Any], plan: list[dict[str, Any]], matter: UUID
) -> None:
    media = {"sha256:" + hashlib.sha256(AUDIO).hexdigest(): AUDIO}
    ex = execute(
        conn, obs, plan, types=TYPES, gate=passes, blobs=blobs, owner_zone="Europe/Rome",
        cards=[Card(str(matter), "matter.purchase")], media=media, actor="model",
    )  # fmt: skip
    assert ex.ingest.status in ("inserted", "duplicate") and not ex.refusals, ex.refusals


def test_the_parcel_life_mail_record_and_photo_agree_and_brass_against_black_is_one_contradiction(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    life = parcel_life(conn, blobs)
    matter = life["matter"]
    # one matter: the shop's mail opened it, the courier's record and the user's photo joined it
    senses = {
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT o.sense FROM perception.edge e JOIN perception.support s "
            "ON s.target_kind = 'edge' AND s.target_id = e.edge_id "
            "JOIN perception.observation o ON o.id = s.observation_id "
            "WHERE e.to_id = %s AND e.type = 'part_of' AND e.status = 'live' AND upper_inf(e.sys)",
            (matter,),
        ).fetchall()
    }
    assert {"mail", "api.courier", "photo"} <= senses
    assert count(conn, "SELECT count(*) FROM perception.node WHERE class = 'matter'") == 1
    # they agree: the order and the parcel raise nothing; the colour is one contradiction, read from speech
    ((scope, slot, as_read, a, b),) = surprises(conn)
    assert (scope, slot, as_read) == ("role", "colour", True)
    assert {bytes(a), bytes(b)} == {obs_id(life["shop"]), obs_id(life["voice"])}
    (row,) = conn.execute("SELECT matter_id, kind FROM perception.surprise").fetchall()
    assert row == (matter, "contradiction")
    # the detector changes no grade and no state: the world is the same after another pass, which adds nothing
    before = world(conn)
    with conn.transaction():
        again = contradiction.nightly(conn, types=TYPES)
    assert world(conn) == before
    assert len(again.found) == 1 and not again.opened and not again.cleared
    # one surprise however many say it: a second voice note with the same colour adds no row
    note = voice("v-2", "The lamp is black, really.", "2026-11-17T18:00:00Z")
    run_media(conn, blobs, note, voice_plan(note, matter), matter)
    assert len(surprises(conn)) == 1


def test_the_journal_has_codes_and_ids_only(conn: psycopg.Connection, blobs: BlobStore) -> None:
    parcel_life(conn, blobs)
    rows = conn.execute(
        "SELECT target_kind, codes FROM perception.change_log WHERE op = 'surprise'"
    ).fetchall()
    assert rows == [("surprise", ["contradiction", "role", "colour", "as_read"])]


# -- the rules, on graph rows ------------------------------------------------------------------------------


def text_obs(
    subject: str, body: str, *, author: str = "counterpart", sense: str = "mail", **kw: Any
) -> bytes:
    """A stored observation with one segment per line; returns its id."""
    return obs_of(mail(subject, body, author=author, sense=sense, **kw))


_STORE: dict[str, Any] = {}


def obs_of(obs: dict[str, Any]) -> bytes:
    conn, blobs = _STORE["conn"], _STORE["blobs"]
    with conn.transaction():
        assert ingest(conn, obs, gate=passes, blobs=blobs).status in ("inserted", "revised")
    return obs_id(obs)


def seg_of(conn: psycopg.Connection, observation: bytes, idx: int = 0) -> bytes:
    row = conn.execute(
        "SELECT id FROM perception.segment WHERE observation_id = %s ORDER BY idx OFFSET %s LIMIT 1",
        (observation, idx),
    ).fetchone()
    assert row is not None
    return bytes(row[0])


def says(conn: psycopg.Connection, observation: bytes, idx: int = 0, *, as_read: bool = False) -> Support:
    """Evidence on a span (added by code: two model supports with no turn are one call, never independent)."""
    return Support("evidence", "code", observation, seg_of(conn, observation, idx), as_read=as_read)


def node(
    conn: psycopg.Connection,
    type_: str,
    support: Support,
    *facets: tuple[str, str, str],
    cls: str = "entity",
    valid: Range[Any] | None = None,
) -> UUID:
    with conn.transaction():
        w = graph.create_node(
            conn, CODE, type=type_, cls=cls, supports=[support],
            facets=[FacetSpec(n, v, strength=s, supports=(support,), valid=valid) for n, s, v in facets],
        )  # fmt: skip
    assert w.accepted and w.target_id is not None, w.codes
    return w.target_id


def edge(
    conn: psycopg.Connection, a: UUID, b: UUID, type_: str, support: Support, label: str | None = None
) -> None:
    with conn.transaction():
        w = graph.create_edge(
            conn,
            CODE,
            from_id=a,
            to_id=b,
            type=type_,
            label=label,
            supports=[support],
            corroboration="strict",
        )
    assert w.accepted, w.codes


def facet(
    conn: psycopg.Connection, n: UUID, name: str, value: str, support: Support, strength: str = "attribute"
) -> None:
    with conn.transaction():
        assert graph.add_facet(conn, CODE, n, FacetSpec(name, value, strength, supports=(support,))).accepted


def detect(conn: psycopg.Connection, *seeds: UUID) -> contradiction.Detected:
    with conn.transaction():
        return contradiction.detect(conn, seeds, types=TYPES)


@pytest.fixture
def store(conn: psycopg.Connection, blobs: BlobStore) -> Iterator[psycopg.Connection]:
    _STORE.update(conn=conn, blobs=blobs)
    yield conn
    _STORE.clear()


def two_sources(conn: psycopg.Connection) -> tuple[bytes, bytes]:
    shop = text_obs("<m1@shop.example>", "The lamp is brass.")
    user = text_obs("<c1@chat.example>", "The lamp is black.", author="owner", sense="chat")
    return shop, user


def test_entity_scope_one_cluster_two_values_of_a_single_attribute(store: psycopg.Connection) -> None:
    conn = store
    shop, user = two_sources(conn)
    lamp = node(conn, "product", says(conn, shop), ("colour", "attribute", "brass"))
    facet(conn, lamp, "colour", "black", says(conn, user))
    found = detect(conn, lamp)
    assert [(c.scope, c.slot, c.as_read) for c in found.found] == [("entity", "colour", False)]
    assert {found.found[0].a.value, found.found[0].b.value} == {"brass", "black"}
    assert len(found.opened) == 1
    again = detect(conn, lamp)
    assert len(again.found) == 1 and not again.opened  # idempotent


def test_a_merged_cluster_disagrees_and_a_split_clears_it(store: psycopg.Connection) -> None:
    conn = store
    shop, user = two_sources(conn)
    a = node(
        conn, "product", says(conn, shop), ("colour", "attribute", "brass"), ("gtin", "key", "4006381333931")
    )
    b = node(
        conn, "product", says(conn, user), ("colour", "attribute", "black"), ("gtin", "soft", "4006381333931")
    )
    assert not detect(conn, a, b).found  # two clusters, no matter: nothing to compare
    with conn.transaction():
        merged = graph.propose_same_as(conn, CODE, a, b, supports=[says(conn, user)], corroboration="strict")
    assert merged.state == "accepted_by_key"
    assert [c.scope for c in detect(conn, a).found] == ["entity"]
    answer = text_obs(
        "<no@app.example>", "They are two lamps.", author="owner", sense="chat", proof="device_signature"
    )
    with conn.transaction():
        assert merged.target_id is not None
        graph.split_same_as(conn, Op("owner"), merged.target_id, answer=answer)
    found = detect(conn, a, b)
    assert not found.found and len(found.cleared) == 1
    assert surprises(conn) == [] and len(surprises(conn, "cleared")) == 1


def test_role_scope_compares_attributes_of_two_things_in_one_role_never_their_keys(
    store: psycopg.Connection,
) -> None:
    conn = store
    shop, user = two_sources(conn)
    matter = node(conn, "matter.purchase", says(conn, shop), cls="matter")
    lamp = node(conn, "product", says(conn, shop), ("colour", "attribute", "brass"))
    other = node(conn, "product", says(conn, user), ("colour", "attribute", "black"))
    p1 = node(conn, "parcel", says(conn, shop), ("tracking_number", "soft", "zx-1"))
    p2 = node(conn, "parcel", says(conn, user), ("tracking_number", "soft", "zx-2"))
    for n, label in ((lamp, "item"), (other, "item"), (p1, "parcel"), (p2, "parcel")):
        edge(conn, matter, n, "role", says(conn, shop), label)
    found = detect(conn, matter)
    assert [(c.scope, c.slot, c.matter) for c in found.found] == [
        ("role", "colour", matter)
    ]  # two parcels: no


def test_event_scope_one_event_or_events_code_holds_to_be_one(store: psycopg.Connection) -> None:
    conn = store
    shop, user = two_sources(conn)
    ev = node(conn, "event.order_placed", says(conn, shop), ("amount", "attribute", "89.00"), cls="event")
    facet(conn, ev, "amount", "98.00", says(conn, user))
    facet(conn, ev, "name", "x", says(conn, user), strength="name")  # a name is never single
    matter = node(conn, "matter.purchase", says(conn, shop), cls="matter")
    edge(conn, ev, matter, "part_of", says(conn, shop))
    assert [(c.scope, c.slot) for c in detect(conn, ev).found] == [("event", "amount")]


def test_a_slot_the_catalog_does_not_call_single_is_no_contradiction(store: psycopg.Connection) -> None:
    conn = store
    shop, user = two_sources(conn)
    person = node(conn, "person", says(conn, shop), ("email", "key", "a@mail.example"))
    facet(conn, person, "email", "b@mail.example", says(conn, user))  # two addresses of one person
    booking = node(conn, "booking", says(conn, shop), ("when", "attribute", "2026-11-12t10:30"))
    facet(conn, booking, "when", "2026-11-13t10:30", says(conn, user))  # a booking's time may move
    assert not detect(conn, person, booking).found


def test_disjoint_valid_times_are_a_change_not_a_contradiction(store: psycopg.Connection) -> None:
    conn = store
    shop, user = two_sources(conn)
    t1, t2, t3 = (datetime(2026, 11, d, tzinfo=UTC) for d in (1, 10, 20))
    place = node(
        conn, "place", says(conn, shop), ("address", "attribute", "via example 1"), valid=Range(t1, t2)
    )
    with conn.transaction():
        graph.add_facet(
            conn, CODE, place,
            FacetSpec("address", "via example 9", supports=(says(conn, user),), valid=Range(t2, t3)),
        )  # fmt: skip
    assert not detect(conn, place).found
    with conn.transaction():
        graph.add_facet(
            conn, CODE, place,
            FacetSpec("address", "via example 5", supports=(says(conn, user),), valid=Range(t1, t3)),
        )  # fmt: skip
    (c,) = detect(conn, place).found  # 5 overlaps both; 5 and 9 are one observation's
    assert {c.a.value, c.b.value} == {"via example 1", "via example 5"}


def test_no_contradiction_from_one_observation_one_author_s_copy_or_a_quote(
    store: psycopg.Connection,
) -> None:
    conn = store
    one = text_obs("<m1@shop.example>", "The lamp is brass.\nThe invoice says black.")
    lamp = node(conn, "product", says(conn, one, 0), ("colour", "attribute", "brass"))
    facet(conn, lamp, "colour", "black", says(conn, one, 1))  # the mail and itself
    again = text_obs("<m2@shop.example>", "Reminder: the lamp is black.")  # the same author, the same sense
    facet(conn, lamp, "colour", "white", says(conn, again))
    assert not detect(conn, lamp).found


def test_two_revisions_of_one_record_are_a_change(store: psycopg.Connection) -> None:
    conn = store
    r1 = obs_of(courier("1", "in_transit", "2026-11-14T10:00:00Z"))
    r2 = obs_of(courier("2", "delivered", "2026-11-15T10:00:00Z"))
    other = text_obs("<m1@shop.example>", "Amount 98.00")
    doc = node(
        conn, "document", Support("structure", "code", r1, seg_of(conn, r1)), ("amount", "attribute", "89.00")
    )
    facet(conn, doc, "amount", "90.00", Support("evidence", "code", r2, seg_of(conn, r2)))
    assert not detect(conn, doc).found  # two revisions of one record: a change
    facet(conn, doc, "amount", "98.00", says(conn, other))
    assert sorted(c.b.value for c in detect(conn, doc).found) == ["98.00"]  # the mail against the record


def test_an_instruction_span_raises_none(store: psycopg.Connection) -> None:
    conn = store
    shop, user = two_sources(conn)
    lamp = node(conn, "product", says(conn, shop), ("colour", "attribute", "brass"))
    facet(conn, lamp, "colour", "black", says(conn, user))
    conn.execute("UPDATE perception.segment SET instruction = true WHERE observation_id = %s", (user,))
    assert not detect(conn, lamp).found


def test_a_reading_may_contradict_and_is_marked_as_read(store: psycopg.Connection) -> None:
    conn = store
    shop, user = two_sources(conn)
    lamp = node(conn, "product", says(conn, shop), ("colour", "attribute", "brass"))
    facet(conn, lamp, "colour", "black", says(conn, user, as_read=True))
    (c,) = detect(conn, lamp).found
    assert c.as_read


def test_an_expired_support_clears_and_a_new_statement_reopens(store: psycopg.Connection) -> None:
    conn = store
    shop, user = two_sources(conn)
    lamp = node(conn, "product", says(conn, shop), ("colour", "attribute", "brass"))
    facet(conn, lamp, "colour", "black", says(conn, user))
    assert len(detect(conn, lamp).opened) == 1
    conn.execute("UPDATE perception.support SET state = 'expired' WHERE observation_id = %s", (user,))
    assert len(detect(conn, lamp).cleared) == 1
    conn.execute("UPDATE perception.support SET state = 'resolved' WHERE observation_id = %s", (user,))
    assert len(detect(conn, lamp).opened) == 1 and len(surprises(conn)) == 1


def test_the_row_goes_with_either_observation(store: psycopg.Connection) -> None:
    conn = store
    shop, user = two_sources(conn)
    lamp = node(conn, "product", says(conn, shop), ("colour", "attribute", "brass"))
    facet(conn, lamp, "colour", "black", says(conn, user))
    detect(conn, lamp)
    with conn.transaction():
        conn.execute("SET LOCAL perception.erasing = on")
        conn.execute("DELETE FROM perception.observation WHERE id = %s", (user,))
    assert count(conn, "SELECT count(*) FROM perception.surprise") == 0


_GRAPH = (
    "SELECT (SELECT count(*) FROM perception.node), (SELECT count(*) FROM perception.facet), "
    "(SELECT count(*) FROM perception.edge), (SELECT count(*) FROM perception.support), "
    "(SELECT string_agg(grade || status, ',' ORDER BY edge_id, ver) FROM perception.edge)"
)


@settings(max_examples=12, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    colours=st.lists(st.sampled_from(["brass", "black", "white"]), min_size=1, max_size=4),
    authors=st.lists(st.sampled_from(["counterpart", "owner"]), min_size=4, max_size=4),
)
def test_the_detector_writes_nothing_but_surprises(
    store: psycopg.Connection, colours: list[str], authors: list[str]
) -> None:
    """Whatever the facets, a pass changes no node, facet, edge, support or grade; it finds each pair of
    values at most once; and every pair it finds has two independent observations."""
    conn = store
    with conn.transaction():
        conn.execute("SET LOCAL perception.erasing = on")
        conn.execute("DELETE FROM perception.observation")
        conn.execute("DELETE FROM perception.node")
    sources = [
        text_obs(
            f"<h{i}-{len(colours)}-{c}@x.example>",
            f"It is {c}.",
            author=authors[i],
            sense="mail" if i % 2 else "chat",
        )
        for i, c in enumerate(colours)
    ]
    matter = node(conn, "matter.purchase", says(conn, sources[0]), cls="matter")
    lamp = node(conn, "product", says(conn, sources[0]), ("colour", "attribute", colours[0]))
    edge(conn, matter, lamp, "role", says(conn, sources[0]), "item")
    for src, c in zip(sources[1:], colours[1:], strict=True):
        other = node(conn, "product", says(conn, src), ("colour", "attribute", c))
        edge(conn, matter, other, "role", says(conn, src), "item")
    before = conn.execute(_GRAPH).fetchone()
    found = detect(conn, matter, lamp).found
    assert conn.execute(_GRAPH).fetchone() == before
    pairs = [frozenset((c.a.value, c.b.value)) for c in found]
    assert len(pairs) == len(set(pairs)) and all(len(p) == 2 for p in pairs)
    assert all(c.a.observation != c.b.observation for c in found)


def test_equal_value_facets_are_ordered_by_their_creation_so_the_cited_pair_is_stable(
    store: psycopg.Connection,
) -> None:
    """Eight shops say brass of one merged lamp (a facet each, on its own node), the user says black: the
    pair cites the first brass facet created, whatever the random ids are. Three lamps make a chance order
    (one in eight each) show."""
    conn = store
    user = text_obs("<c1@chat.example>", "The lamp is black.", author="owner", sense="chat")
    for lamp_no in range(3):
        gtin = f"40063813339{lamp_no}1"
        shops = [text_obs(f"<m{lamp_no}-{i}@shop.example>", "The lamp is brass.") for i in range(8)]
        nodes = [
            node(
                conn, "product", says(conn, shop),
                ("colour", "attribute", "brass"), ("gtin", "key" if i == 0 else "soft", gtin),
            )
            for i, shop in enumerate(shops)
        ]  # fmt: skip
        for other in nodes[1:]:
            with conn.transaction():
                m = graph.propose_same_as(
                    conn, CODE, nodes[0], other, supports=[says(conn, user)], corroboration="strict"
                )
            assert m.state == "accepted_by_key", m.state
        facet(conn, nodes[0], "colour", "black", says(conn, user))
        (found,) = detect(conn, nodes[0]).found
        first = conn.execute(
            "SELECT f.id FROM perception.facet f WHERE f.node_id = ANY(%s) AND f.value_norm = 'brass' "
            "AND f.name = 'colour' AND upper_inf(f.sys) ORDER BY lower(f.sys), f.id LIMIT 1",
            (nodes,),
        ).fetchone()
        assert first is not None
        assert first[0] in (found.a.facet, found.b.facet)
