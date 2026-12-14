"""The cards an extraction call is shown (`pisa.perception.tools.cards`, `store.candidates.rank`) on a
real store: matters are ranked directly by the evidence that reaches them, ahead of the entities to bind
roles to. One case per cause of the recall gap measured before: a matter reached only by a hop from the entity
that holds its key; the thread route flooding every node of a conversation; the user's own node ranked first
because every mail states the user's address; and ties broken by a random node id. Also the sender and name
routes, and the ranking file."""

from collections.abc import Iterator
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import UUID

import psycopg
import pytest
from psycopg import sql

from pisa.catalog import load
from pisa.perception.adapters import observe
from pisa.perception.store import candidates as cand
from pisa.perception.store import identity
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.gate import Verdict
from pisa.perception.store.migrate import migrate
from pisa.perception.store.resolve import Refusal, resolve
from pisa.perception.tools import cards as cardsmod
from pisa.perception.tools.importer import import_card
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET
from tests.test_perception_owner_open import ORDER, chat, opener_plan, run, words_of

CATALOG = load()
TYPES = CATALOG.graph
ZONE = "Europe/Rome"
USER = "luca@mail.example"
CONTEXT = {"account": "acct-1", "owner_addresses": [USER], "folder": "inbox"}


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_cards"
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


def mail(sender: str, body: str, mid: str, date: str = "Wed, 11 Nov 2026 08:14:09 +0000") -> dict[str, Any]:
    msg = EmailMessage()
    msg["From"] = f"Shop <{sender}>"
    msg["To"] = f"Luca <{USER}>"
    msg["Subject"] = "Your order"
    msg["Date"] = date
    msg["Message-ID"] = f"<{mid}@shop.example>"
    msg.set_content(body)
    return observe("mail", msg.as_bytes(), CONTEXT, CATALOG)


def segment_with(obs: dict[str, Any], text: str) -> str:
    """The first segment of new words whose text holds `text`."""
    for s in obs["data"]["segments"]:
        found = resolve(obs, {"segment": s["id"]})
        if s["origin"] == "new" and not isinstance(found, Refusal) and text in (found.text or ""):
            return s["id"]
    raise AssertionError("no segment holds the text")


def opener_without_key(obs: dict[str, Any]) -> list[dict[str, Any]]:
    """A matter, its opening event and the `part_of`, on the observation's first segment."""
    seg = obs["data"]["segments"][0]["id"]
    return [
        {
            "ref": "n1",
            "tool": "graph.create_node",
            "arguments": {
                "type": "matter.purchase",
                "evidence": [{"segment": seg, "slot": "kind"}],
                "reason": "r",
            },
        },
        {
            "ref": "n2",
            "tool": "graph.create_node",
            "arguments": {
                "type": "event.order_placed",
                "evidence": [{"segment": seg, "slot": "kind"}],
                "attrs": {"relation": "opens"},
                "reason": "r",
            },
        },
        {
            "ref": "n3",
            "tool": "graph.create_edge",
            "arguments": {
                "from": "$n2",
                "to": "$n1",
                "type": "part_of",
                "evidence": [{"segment": seg}],
                "reason": "r",
            },
        },
    ]


def ranked(conn: psycopg.Connection, obs: dict[str, Any]) -> cand.Ranked:
    return cardsmod.rank_for_text(conn, obs, TYPES)


def levels(r: cand.Ranked, matter: UUID) -> dict[str, str]:
    return dict(code.split(":", 1) for code in r.features[matter])  # type: ignore[misc]


def test_a_matter_ranks_first_by_the_key_its_role_entity_holds(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """The earlier search reached the matter only by a 0.5 hop from the order that holds the key, behind
    the order (1.0): now the key reaches the matter itself, and the matter's card comes first."""
    opener = chat(
        "t-1", f"Ordered the brass lamp, order {ORDER}. Expecting it by Friday.", "2026-11-09T19:00:00Z"
    )
    matter = run(conn, blobs, opener, opener_plan(opener)).made["n2"]
    other = chat("t-2", "Booked a haircut for Saturday.", "2026-11-09T20:00:00Z")
    run(conn, blobs, other, opener_without_key(other))
    shop = mail("orders@shop.example", f"Your order {ORDER} is confirmed.", "m1")
    shown, found = cardsmod.find_cards(conn, shop, TYPES)
    assert found[0].node == matter and shown[0].node == str(matter)
    assert "key" in found[0].routes and levels(ranked(conn, shop), matter)["key"] == "sole"
    # the order that holds the key follows, as an entity to bind a role to
    order = next(f for f in found if f.type == "order")
    assert found.index(order) > 0 and "key" in order.routes


def test_the_thread_scores_its_matter_not_every_node_of_the_conversation(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """The earlier thread route gave every node a conversation's turns supported 0.8 (the chat flood): now it
    reaches only the matters the thread's items made or joined, and no event is a candidate."""
    first = chat("t-1", f"Ordered the brass lamp, order {ORDER}.", "2026-11-09T19:00:00Z")
    matter = run(conn, blobs, first, opener_plan(first)).made["n2"]
    later = chat("t-2", "It still has not come.", "2026-11-12T19:00:00Z")
    r = ranked(conn, later)
    assert r.matters[0].node == matter and levels(r, matter)["thread"] == "sole"
    assert {f.node_class for f in r.matters} == {"matter"}
    assert {f.node_class for f in r.entities} <= {"entity"}
    # a second matter in the same conversation: the thread is shared by both
    second = chat("t-3", "Booked a haircut for Saturday.", "2026-11-12T19:30:00Z")
    other = run(conn, blobs, second, opener_without_key(second)).made["n1"]
    r = ranked(conn, chat("t-4", "And the other thing?", "2026-11-12T20:00:00Z"))
    assert levels(r, matter)["thread"] == levels(r, other)["thread"] == "shared"


def test_the_users_own_node_is_never_a_candidate(conn: psycopg.Connection, blobs: BlobStore) -> None:
    """Every mail states the user's address: the earlier search ranked the user's node first (a key). The
    user is known to the reader as the user, never a card, and the address reaches no matter."""
    raw = "\r\n".join(
        ["BEGIN:VCARD", "VERSION:4.0", "UID:urn:uuid:00000000-0000-4000-8000-000000000001", "FN:Luca Example",
         f"EMAIL;TYPE=home:{USER}", "REV:20261101T120000Z", "END:VCARD"]
    ) + "\r\n"  # fmt: skip
    own = observe(
        "contacts", raw.encode(), {"book": "b-1", "device": "iphone-1", "op_id": "op-1", "own": True}, CATALOG
    )
    import_card(
        conn, own, types=TYPES, gate=lambda _o: Verdict(True, (), {}, ()), blobs=blobs, owner_zone=ZONE
    )
    with conn.transaction():
        me = set(identity.user_nodes(conn))
    assert me
    opener = chat("t-1", f"Ordered the brass lamp, order {ORDER}.", "2026-11-09T19:00:00Z")
    matter = run(conn, blobs, opener, opener_plan(opener)).made["n2"]
    shop = mail("orders@shop.example", f"Your order {ORDER} is confirmed. We write to {USER}.", "m1")
    shown, found = cardsmod.find_cards(conn, shop, TYPES)
    assert not me & {f.node for f in found} and not me & {UUID(c.node) for c in shown}
    assert found[0].node == matter
    # the user's address alone: no key reaches any matter
    bare = mail("news@other.example", f"A note to {USER}.", "m2", "Sat, 21 Nov 2026 08:00:00 +0000")
    r = ranked(conn, bare)
    assert all(levels(r, m.node)["key"] == "no" for m in r.matters)
    assert not me & {e.node for e in r.entities}


def test_ties_are_broken_by_structure_and_the_same_store_gives_the_same_order(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """Two matters with the same evidence: the one with the nearer item first, then the earlier first item,
    never a random node id; and the same store ranks the same way every time."""
    one = chat("t-1", "Booked a haircut for Saturday.", "2026-11-09T19:00:00Z")
    early = run(conn, blobs, one, opener_without_key(one)).made["n1"]
    two = chat("t-2", "Booked a dentist for Monday.", "2026-11-10T19:00:00Z")
    late = run(conn, blobs, two, opener_without_key(two)).made["n1"]
    # an item from another conversation: no route but time (both within the playbook's window, both a day
    # to three away); equal features, the nearer matter first
    near_late = mail("news@other.example", "A note.", "m1", "Thu, 12 Nov 2026 18:00:00 +0000")
    r = ranked(conn, near_late)
    assert levels(r, early) == levels(r, late)
    assert [m.node for m in r.matters] == [late, early]
    assert [m.node for m in ranked(conn, near_late).matters] == [late, early]
    near_early = mail("news@other.example", "A note.", "m2", "Sat, 07 Nov 2026 20:00:00 +0000")
    r = ranked(conn, near_early)
    assert levels(r, early) == levels(r, late)
    assert [m.node for m in r.matters] == [early, late]


def test_the_open_sweep_is_bounded_by_the_window_and_what_is_awaited(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """A matter no route reaches is a candidate only while it is not closed and its nearest item lies within
    the widest window of the playbooks that expect the item's sense (mail: ten days, W7-1: the generic matter
    awaits what its counterpart does for the user one to ten days on, gold's window), or it awaits an event
    of that sense (an open expectation whose window holds the item's time), or it is overdue (a missed
    expectation) and its playbook expects the sense: an old open matter is no candidate of every later
    item."""
    one = chat("t-1", "Booked a haircut for Saturday.", "2026-11-09T19:00:00Z")
    matter = run(conn, blobs, one, opener_without_key(one)).made["n1"]
    widest = max(cand.windows(TYPES, "mail").values())
    # eight days on: past the purchase's own mail window (seven days: a parcel waits that long at a pickup
    # point, D-188), within the widest (ten): swept
    inside = ranked(conn, mail("news@other.example", "A note.", "m1", "Tue, 17 Nov 2026 19:00:00 +0000"))
    assert widest.days == 10 and [m.node for m in inside.matters] == [matter]
    assert levels(inside, matter)["window"] == "no" and inside.matters[0].routes == ()
    # eleven days on: no route, no item near, nothing awaited: no candidate
    late = mail("news@other.example", "A note.", "m2", "Fri, 20 Nov 2026 19:00:00 +0000")
    assert ranked(conn, late).matters == ()
    # an expectation of a mail, open over that day, brings it back; missed, it stays awaited after its window
    with conn.transaction():
        conn.execute(
            "INSERT INTO perception.expectation (id, matter_id, rule_ref, event_type, time_window, senses, "
            "cues, on_miss, opened_by, moves_state) SELECT gen_random_uuid(), %s, 'expect.0', 'shipped', "
            "tstzrange('2026-11-18', '2026-11-22'), '{mail}', '[]', 'ask', e.from_id, true "
            "FROM perception.edge e WHERE e.to_id = %s AND e.type = 'part_of' LIMIT 1",
            (matter, matter),
        )
    assert [m.node for m in ranked(conn, late).matters] == [matter]
    later = mail("news@other.example", "A note.", "m3", "Mon, 30 Nov 2026 19:00:00 +0000")
    assert ranked(conn, later).matters == ()
    # a chat in another conversation: the open expectation lists mail only, the matter's items are three weeks
    # back
    raw = {"turn_id": "t-2", "conversation": "conv-8", "said_at": "2026-11-30T19:00:00Z", "text": "Hello."}
    other = observe("chat", {**raw, "lang": "en", "device": "iphone-1", "op_id": "op-t-2"}, {}, CATALOG)
    assert ranked(conn, other).matters == ()
    # overdue: the late mail finds it, and so does the chat, a sense the purchase's playbook expects (its late
    # news may come by any of them)
    with conn.transaction():
        conn.execute(
            "UPDATE perception.expectation SET state = 'missed', missed_at = '2026-11-22' "
            "WHERE matter_id = %s",
            (matter,),
        )
    assert [m.node for m in ranked(conn, later).matters] == [matter]
    assert "matter.purchase" in cand.windows(TYPES, "chat")
    assert [m.node for m in ranked(conn, other).matters] == [matter]
    # met, it is awaited no more
    with conn.transaction():
        conn.execute(
            "UPDATE perception.expectation SET state = 'met', missed_at = NULL WHERE matter_id = %s",
            (matter,),
        )
    assert ranked(conn, later).matters == () and ranked(conn, other).matters == ()


def test_the_sender_and_name_routes(conn: psycopg.Connection, blobs: BlobStore) -> None:
    """A later mail from the sender of a matter's item reaches that matter (`sender:address`); a stated name
    of one of its role entities reaches it (`name:sole`); neither reaches another matter."""
    first = mail("orders@lumen-oak.example", "Lumen Oak thanks you for your order.", "m1")
    seg = segment_with(first, "Lumen Oak")
    plan = opener_without_key(first)
    for step in plan:
        for pointer in step["arguments"]["evidence"]:
            pointer["segment"] = seg
    plan.append(
        {"ref": "n4", "tool": "graph.create_node", "arguments": {"type": "org",
         "evidence": [{"segment": seg}],
         "facets": [{"name": "name", "value": {**words_of(first, seg, "Lumen Oak"), "slot": "name"}}],
         "reason": "r"}}
    )  # fmt: skip
    plan.append(
        {"ref": "n5", "tool": "graph.create_edge", "arguments": {"from": "$n1", "to": "$n4", "type": "role",
         "label": "seller", "evidence": [{"segment": seg}], "reason": "r"}}
    )  # fmt: skip
    matter = run(conn, blobs, first, plan).made["n1"]
    other = chat("t-1", "Booked a haircut for Saturday.", "2026-11-10T19:00:00Z")
    elsewhere = run(conn, blobs, other, opener_without_key(other)).made["n1"]
    again = mail("orders@lumen-oak.example", "It has left our shop.", "m2", "Fri, 13 Nov 2026 08:00:00 +0000")
    r = ranked(conn, again)
    assert levels(r, matter)["sender"] == "address" and levels(r, elsewhere)["sender"] == "none"
    assert r.matters[0].node == matter
    spoken = chat("t-2", "The lamp from Lumen Oak is lovely.", "2026-11-14T19:00:00Z")
    r = ranked(conn, spoken)
    assert levels(r, matter)["name"] == "sole" and levels(r, elsewhere)["name"] == "no"


def test_the_ranking_file_loads_and_names_every_problem() -> None:
    ranking = cand.load_ranking()
    assert set(ranking.weights) == set(cand.FEATURES) and 1 <= ranking.matters <= 20
    for name, levels_ in cand.FEATURES.items():
        assert set(ranking.weights[name]) == set(levels_)
    with pytest.raises(cand.RankingFileError) as bad:
        cand.ranking_from(
            {"format": "ranking-1", "matters": 5, "weights": {"colour": {"x": 1.0}, "dt": {"x": 1}}}
        )
    assert bad.value.problems == ("weights.colour: unknown_feature", "weights.dt.x: unknown_level")
    with pytest.raises(cand.RankingFileError):
        cand.ranking_from({"format": "ranking-2", "matters": 5, "weights": {}})
