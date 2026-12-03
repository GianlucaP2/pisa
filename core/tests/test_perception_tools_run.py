"""The seven graph tools' handlers on a real store (`pisa.perception.tools.run`): one case per validation code
of spec 4.2, in the table's order, the turn's budget, "shown in this call or returned by a read in this
turn", the read tools' cards, and the journal."""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql

from pisa.catalog import load
from pisa.perception.observation import segment_id
from pisa.perception.schema_check import check
from pisa.perception.store import graph
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.gate import Verdict
from pisa.perception.store.ingest import ingest
from pisa.perception.store.migrate import migrate
from pisa.perception.tools import INVALID_PARAMS, tool
from pisa.perception.tools import turn as turnmod
from pisa.perception.tools.executor import Executed, execute
from pisa.perception.tools.prompt import Card
from pisa.perception.tools.run import CatalogKeys, Session, call
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET, fresh, seal
from tests.test_perception_party_address import anchors_the_shop

TYPES = load().graph
ZONE = "Europe/Rome"
KEY = "LO-48213"


class ValidatesAll:
    """A key guard that refuses nothing and validates every key, for the cases about hard keys."""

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
    name = parsed.path.lstrip("/") + "_tools"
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


def run(
    conn: psycopg.Connection, blobs: BlobStore, obs: dict[str, Any], plan: list[Any], **kw: Any
) -> Executed:
    kw.setdefault("keys", ValidatesAll())
    return execute(
        conn, obs, plan, types=TYPES, gate=kw.pop("gate", passes), blobs=blobs, owner_zone=ZONE, **kw
    )


def step(ref: str, tool_: str, **arguments: Any) -> dict[str, Any]:
    return {"ref": ref, "tool": tool_, "arguments": {**arguments, "reason": "test"}}


def key_pointer(last: int = 5) -> dict[str, Any]:
    """The order number in the order mail's s3: its words 3 (LO), 4 (-) and 5 (48213) of sentence 1."""
    return {"segment": "s3", "from": "s3.1.3", "to": f"s3.1.{last}", "slot": "key"}


def order_plan() -> list[dict[str, Any]]:
    """The order mail's plan: the order with its number, the purchase, the order placed and its links."""
    return [
        step(
            "n1",
            "graph.create_node",
            type="order",
            evidence=[{"segment": "s3"}],
            facets=[{"name": "order_number", "value": key_pointer()}],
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


def second_mail() -> dict[str, Any]:
    """The order mail again as another capture (another Message-ID): it states the same order number."""
    obs = fresh("a_order_mail")
    obs["subject"] = "<c9a3@lumen-oak.example>"
    return seal(obs)


def stored(obs: dict[str, Any], local: str) -> str:
    s = next(x for x in obs["data"]["segments"] if x["id"] == local)
    return segment_id(obs["id"], s["part"], s["selector"])


def obs_id(obs: dict[str, Any]) -> bytes:
    return bytes.fromhex(obs["id"].removeprefix("sha256:"))


def first(ex: Executed, ref: str) -> Any:
    return next(s.result for s in ex.steps if s.ref == ref)


def chat_session(conn: psycopg.Connection) -> Session:
    return Session(conn, turnmod.open_turn(conn, "chat", outside=True), TYPES, keys=ValidatesAll())


# -- V1 ----------------------------------------------------------------------------------------------------


def test_v1_breaking_the_schema_an_unoffered_tool_or_an_unshown_id_is_a_protocol_error(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    extra = step("n1", "graph.create_node", type="order", evidence=[{"segment": "s3"}], colour="red")
    read = step("n2", "graph.search", text="lamp")
    invented = step(
        "n3",
        "graph.create_edge",
        **{
            "from": str(uuid4()),
            "to": str(uuid4()),
            "type": "related_to",
            "label": "x",
            "evidence": [{"segment": "s3"}],
        },
    )
    ex = run(conn, blobs, fresh("a_order_mail"), [extra, read, invented])
    for s in ex.steps:
        assert (
            s.result.protocol_error
            and s.result.error_code == INVALID_PARAMS
            and s.result.code == "invalid_params"
        )
    assert [s.result.structured["detail"] for s in ex.steps] == [
        "schema_additional",
        "unknown_tool",
        "unknown_node",
    ]
    journal = conn.execute(
        "SELECT codes FROM perception.change_log WHERE op = 'tool_refused' ORDER BY seq"
    ).fetchall()
    assert [r[0][0] for r in journal] == ["invalid_params", "invalid_params"]  # the read is not a write


# -- V2 ----------------------------------------------------------------------------------------------------


def test_v2_the_turn_s_budget_stops_the_call_after_v1_and_before_v3(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    chat = fresh("b_chat_turn")
    ingest(conn, chat, gate=passes, blobs=blobs)
    seg = stored(chat, "s1")
    with conn.transaction():
        s = Session(
            conn,
            turnmod.open_turn(conn, "chat", under_read=obs_id(chat), outside=False),
            TYPES,
            keys=ValidatesAll(),
        )
        turnmod.show_segments(conn, s.turn, [bytes.fromhex(seg)], "shown")
        args = {"type": "product", "evidence": [{"segment": seg}], "reason": "r"}
        assert call(s, "graph.create_node", {**args, "colour": "x"}).protocol_error  # V1: spends nothing
        limit = turnmod.budgets().turn["chat"].nodes
        results = [call(s, "graph.create_node", args) for _ in range(limit)]
        assert all(not r.is_error for r in results) and results[-1].structured["budget"]["nodes"] == 0
        over = call(
            s, "graph.create_node", {**args, "evidence": [{"segment": "0" * 64}]}
        )  # V3 would fail too
        assert over.is_error and over.code == "budget_exhausted"


# -- V3 ----------------------------------------------------------------------------------------------------


def test_v3_a_pointer_names_a_segment_shown_in_this_call_or_returned_by_a_read_in_this_turn(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    mail = fresh("a_order_mail")
    ex = run(conn, blobs, mail, order_plan())
    order, matter = ex.made["n1"], ex.made["n2"]
    with conn.transaction():
        s = chat_session(conn)
        found = call(s, "graph.search", {"facet": {"name": "order_number", "value": KEY}})
        (card,) = found.structured["results"]
        assert card["node"] == str(order) and card["routes"] == ["key"]
        quote = card["card"]["quotes"][0]
        assert quote["segment"] == stored(mail, "s3") and quote["outside"] is True  # outside text, flagged
        call(s, "graph.neighbors", {"node": str(order)})
        link = {
            "from": str(matter),
            "to": str(order),
            "type": "related_to",
            "label": "same order",
            "reason": "r",
        }
        unseen = call(s, "graph.create_edge", {**link, "evidence": [{"segment": stored(mail, "s2")}]})
        assert unseen.is_error and unseen.code == "pointer_unresolved"
        read = call(s, "graph.create_edge", {**link, "evidence": [{"segment": stored(mail, "s3")}]})
        assert not read.is_error and read.structured["grade"] == "hypothesis"
        conn.execute("UPDATE perception.part SET body = NULL WHERE observation_id = %s", (obs_id(mail),))
        expired = call(
            s, "graph.create_edge", {**link, "label": "again", "evidence": [{"segment": stored(mail, "s3")}]}
        )
        assert expired.is_error and expired.code == "pointer_unresolved"


# -- V4 ----------------------------------------------------------------------------------------------------


def test_v4_an_instruction_or_a_quote_is_no_evidence_except_a_quote_for_a_restatement(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    mail = fresh("a_order_mail")
    injected = Verdict(True, (), {stored(mail, "s2"): "injected"}, ())
    plan = [
        step(
            "n1",
            "graph.create_node",
            type="event.order_placed",
            evidence=[{"segment": "s4"}],
            attrs={"relation": "opens"},
        ),
        step(
            "n2",
            "graph.create_node",
            type="event.order_placed",
            evidence=[{"segment": "s4"}],
            attrs={"relation": "restates"},
        ),
        step(
            "n3",
            "graph.create_node",
            type="event.order_placed",
            evidence=[{"segment": "s2"}],
            attrs={"relation": "opens"},
        ),
    ]
    ex = run(conn, blobs, mail, plan, gate=lambda _o: injected)
    assert [(s.result.is_error, s.result.code) for s in ex.steps] == [
        (True, "evidence_not_allowed"),
        (False, None),
        (True, "evidence_not_allowed"),
    ]


# -- V5 ----------------------------------------------------------------------------------------------------


def test_v5_evidence_outside_the_observation_under_read_must_support_an_endpoint(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    mail = fresh("a_order_mail")
    ex = run(conn, blobs, mail, order_plan())
    chat = fresh("b_chat_turn")
    ingest(conn, chat, gate=passes, blobs=blobs)
    with conn.transaction():
        s = chat_session(conn)
        turnmod.show_refs(conn, s.turn, "node", [ex.made["n1"], ex.made["n2"]])
        turnmod.show_segments(conn, s.turn, [bytes.fromhex(stored(chat, "s1"))], "read")
        args = {
            "from": str(ex.made["n2"]),
            "to": str(ex.made["n1"]),
            "type": "related_to",
            "label": "the lamp",
            "evidence": [{"segment": stored(chat, "s1")}],
            "reason": "r",
        }
        got = call(s, "graph.create_edge", args)
        assert got.is_error and got.code == "evidence_not_local"


# -- V6 ----------------------------------------------------------------------------------------------------


def test_v6_types_ends_and_labels_come_from_the_catalog(conn: psycopg.Connection, blobs: BlobStore) -> None:
    plan = [
        *order_plan()[:2],
        step("n3", "graph.create_node", type="spaceship", evidence=[{"segment": "s3"}]),
        step(
            "n4",
            "graph.create_edge",
            **{"from": "$n1", "to": "$n2", "type": "part_of", "evidence": [{"segment": "s3"}]},
        ),
        step(
            "n5",
            "graph.create_edge",
            **{
                "from": "$n2",
                "to": "$n1",
                "type": "role",
                "label": "nobody",
                "evidence": [{"segment": "s3"}],
            },
        ),
    ]
    ex = run(conn, blobs, fresh("a_order_mail"), plan)
    assert [first(ex, r).code for r in ("n3", "n4", "n5")] == ["unknown_type", "type_mismatch", "bad_label"]


# -- V7 ----------------------------------------------------------------------------------------------------


def test_v7_a_facet_is_copied_from_its_span_and_a_key_must_stand_whole(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    plan = [
        step(
            "n1",
            "graph.create_node",
            type="order",
            evidence=[{"segment": "s3"}],
            facets=[{"name": "order_number", "value": key_pointer()}],
        ),
        step(
            "n2",
            "graph.create_node",
            type="parcel",
            evidence=[{"segment": "s3"}],
            facets=[{"name": "tracking_number", "value": key_pointer(4)}],
        ),
    ]
    ex = run(conn, blobs, fresh("a_order_mail"), plan)
    assert first(ex, "n1").structured["facets"] == [{"name": "order_number", "strength": "key"}]
    demoted = first(ex, "n2")
    assert demoted.structured["facets"] == [{"name": "tracking_number", "strength": "attribute"}]
    assert {"field": "/facets/0", "code": "key_demoted"} in demoted.structured["rejected"]
    rows = conn.execute(
        "SELECT name, strength, value_shown, value_norm FROM perception.facet ORDER BY name"
    ).fetchall()
    assert rows == [
        ("order_number", "key", KEY, KEY.casefold()),
        ("tracking_number", "attribute", "LO-", "lo-"),
    ]


def test_v7_the_key_guard_drops_a_span_that_cannot_be_a_key(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    words = {"segment": "s3", "from": "s3.1.1", "to": "s3.1.2", "slot": "key"}  # "Your order": a space inside
    plan = [step("n1", "graph.create_node", type="order", evidence=[{"segment": "s3"}],
                 facets=[{"name": "order_number", "value": words}])]  # fmt: skip
    got = first(run(conn, blobs, fresh("a_order_mail"), plan, keys=CatalogKeys()), "n1")
    assert not got.is_error and got.structured["facets"] == []
    assert {"field": "/facets/0", "code": "key_refused"} in got.structured["rejected"]
    assert got.refusals[-1].detail == "key_whitespace"


def test_v7_a_key_with_no_validator_is_stored_soft_and_confirms_nothing(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    ex = run(conn, blobs, fresh("a_order_mail"), order_plan(), keys=CatalogKeys())
    assert first(ex, "n1").structured["facets"] == [{"name": "order_number", "strength": "soft"}]
    assert {"field": "/facets/0", "code": "key_soft"} in first(ex, "n1").structured["rejected"]
    matter, order = ex.made["n2"], ex.made["n1"]
    plan = [
        step(
            "n1",
            "graph.create_node",
            type="event.order_placed",
            evidence=[{"segment": "s3"}],
            attrs={"relation": "advances"},
        ),
        step(
            "n2",
            "graph.create_edge",
            **{"from": "$n1", "to": str(matter), "type": "part_of", "evidence": [{"segment": "s3"}]},
        ),
        step(
            "n3",
            "graph.create_node",
            type="order",
            evidence=[{"segment": "s3"}],
            facets=[{"name": "order_number", "value": key_pointer()}],
        ),
    ]
    cards = [Card(node=str(matter), type="matter.purchase"), Card(node=str(order), type="order")]
    later = run(conn, blobs, second_mail(), plan, cards=cards, keys=CatalogKeys())
    assert first(later, "n2").structured["grade"] == "hypothesis"  # a soft key matches nothing
    assert first(later, "n3").structured["facets"] == [
        {"name": "order_number", "strength": "soft"}
    ]  # not unique
    with conn.transaction():
        facet = conn.execute("SELECT id FROM perception.facet WHERE node_id = %s", (order,)).fetchone()
        assert facet is not None
        raised = graph.raise_key(conn, graph.Op("owner"), facet[0])
        assert raised.accepted and raised.codes == ("raised",)
    versions = conn.execute(
        "SELECT ver, strength, upper_inf(sys) FROM perception.facet WHERE id = %s ORDER BY ver", (facet[0],)
    ).fetchall()
    assert versions == [(1, "soft", False), (2, "key", True)]


def test_v7_a_key_another_node_holds_is_refused_and_raises_a_merge_proposal(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    ex = run(conn, blobs, fresh("a_order_mail"), order_plan()[:1])
    plan = [
        step(
            "n1",
            "graph.create_node",
            type="order",
            evidence=[{"segment": "s3"}, {"segment": "s2"}],
            facets=[{"name": "order_number", "value": key_pointer()}],
        )
    ]
    again = run(conn, blobs, second_mail(), plan)
    result = first(again, "n1")
    assert (
        not result.is_error
        and {"field": "/facets/0", "code": "key_conflict"} in result.structured["rejected"]
    )
    proposal = conn.execute(
        "SELECT status, grade FROM perception.edge WHERE type = 'same_as' AND upper_inf(sys) "
        "AND %s IN (from_id, to_id) AND %s IN (from_id, to_id)",
        (ex.made["n1"], result.target),
    ).fetchall()
    assert proposal == [("proposed", "hypothesis")]


# -- V8 ----------------------------------------------------------------------------------------------------


def test_v8_an_event_the_user_must_author_needs_the_user_s_proven_words(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    kind = next(k for k, e in TYPES.events.items() if e.author == "owner")
    plan = [
        step(
            "n1",
            "graph.create_node",
            type=f"event.{kind}",
            evidence=[{"segment": "s3"}],
            attrs={"relation": "opens"},
        )
    ]
    got = first(run(conn, blobs, fresh("a_order_mail"), plan), "n1")
    assert got.is_error and got.code == "wrong_author"


# -- V9 ----------------------------------------------------------------------------------------------------


def test_v9_a_model_edge_is_a_hypothesis_until_code_finds_the_matter_s_key_on_both_sides(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """The shop is anchored (the user's own mail to it, which states no key): its two mails state the order
    number, and code's key match on both sides confirms both links."""
    ex = run(conn, blobs, fresh("a_order_mail"), order_plan())
    assert first(ex, "n4").structured["grade"] == "hypothesis"  # one item: the key has one side
    matter, order = ex.made["n2"], ex.made["n1"]
    anchors_the_shop(conn, blobs, matter)
    assert conn.execute(
        "SELECT grade FROM perception.edge WHERE edge_id = %s AND upper_inf(sys)", (ex.made["n4"],)
    ).fetchone() == ("hypothesis",)  # the anchor alone states no key
    plan = [
        step(
            "n1",
            "graph.create_node",
            type="event.order_placed",
            evidence=[{"segment": "s3"}],
            attrs={"relation": "advances"},
        ),
        step(
            "n2",
            "graph.create_edge",
            **{"from": "$n1", "to": str(matter), "type": "part_of", "evidence": [{"segment": "s3"}]},
        ),
    ]
    cards = [Card(node=str(matter), type="matter.purchase"), Card(node=str(order), type="order")]
    later = run(conn, blobs, second_mail(), plan, cards=cards)
    edge = first(later, "n2").structured
    assert edge["grade"] == "confirmed" and edge["basis"] == ["evidence", "key_match"]
    earlier = conn.execute(
        "SELECT grade, confirmed_by FROM perception.edge WHERE edge_id = %s AND upper_inf(sys)",
        (ex.made["n4"],),
    ).fetchone()
    assert earlier == ("confirmed", "key")  # a later key match confirms the earlier link too
    # the only key_match supports are code's
    assert conn.execute(
        "SELECT DISTINCT added_by FROM perception.support WHERE kind = 'key_match'"
    ).fetchall() == [("code",)]


def test_v9_a_key_no_anchored_author_stated_is_kept_held_and_confirms_nothing(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """A1's W9 ruling (b): the same two mails, from a shop no anchor names: code still finds the key on both
    sides, keeps its key match held (counted for no grade, under any key guard), and the edges stay
    hypotheses."""
    ex = run(conn, blobs, fresh("a_order_mail"), order_plan())
    matter, order = ex.made["n2"], ex.made["n1"]
    plan = [
        step(
            "n1",
            "graph.create_node",
            type="event.order_placed",
            evidence=[{"segment": "s3"}],
            attrs={"relation": "advances"},
        ),
        step(
            "n2",
            "graph.create_edge",
            **{"from": "$n1", "to": str(matter), "type": "part_of", "evidence": [{"segment": "s3"}]},
        ),
    ]
    cards = [Card(node=str(matter), type="matter.purchase"), Card(node=str(order), type="order")]
    later = run(conn, blobs, second_mail(), plan, cards=cards)
    edge = first(later, "n2").structured
    assert edge["grade"] == "hypothesis" and "key_match" not in edge["basis"]
    held = conn.execute(
        "SELECT target_id, added_by FROM perception.support WHERE kind = 'key_match' AND state = 'held'"
    ).fetchall()
    # the earlier link too, which an anchored key would confirm
    assert {(str(r[0]), r[1]) for r in held} == {(edge["edge"], "code"), (str(ex.made["n4"]), "code")}


# -- V10, V11 ----------------------------------------------------------------------------------------------


def test_v10_when_is_kept_as_words_and_v11_the_same_plan_twice_finds_the_same_rows(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    plan = [
        step(
            "n1",
            "graph.create_node",
            type="event.order_placed",
            evidence=[{"segment": "s3"}],
            attrs={"relation": "opens"},
            when={"segment": "s2", "from": "s2.1.1", "to": "s2.1.3"},
        )
    ]
    mail = fresh("a_order_mail")
    one = run(conn, blobs, mail, [*plan, order_plan()[1]])
    two = run(conn, blobs, mail, [*plan, order_plan()[1]])
    assert two.ingest.status == "duplicate"
    assert [s.result.target for s in one.steps] == [s.result.target for s in two.steps]
    assert [s.result.structured["created"] for s in one.steps] == [True, True]
    assert [s.result.structured["created"] for s in two.steps] == [False, False]
    slot = conn.execute("SELECT slot, quote FROM perception.support WHERE slot = 'when'").fetchall()
    assert slot == [("when", "Hi Luca,")]
    valid = conn.execute(
        "SELECT lower(valid) FROM perception.node WHERE id = %s", (one.made["n1"],)
    ).fetchone()
    assert valid is not None and valid[0].isoformat() == "2026-11-12T08:14:09+00:00"


# -- V12 ---------------------------------------------------------------------------------------------------


def test_v12_retract_only_your_own_hypotheses_in_scope(conn: psycopg.Connection, blobs: BlobStore) -> None:
    """A model retracts only its own hypotheses, in scope: an edge the anchored shop's key confirmed is not
    its to retract, and a hypothesis with outside text in context and nothing under read is out of scope."""
    mine = step(
        "n6",
        "graph.create_edge",
        **{
            "from": "$n2",
            "to": "$n1",
            "type": "related_to",
            "label": "mine",
            "evidence": [{"segment": "s3"}],
        },
    )
    ex = run(
        conn, blobs, fresh("a_order_mail"), [*order_plan(), mine, step("n7", "graph.retract", edge="$n6")]
    )
    assert first(ex, "n7").structured == {"retracted": True}
    matter = ex.made["n2"]
    anchors_the_shop(conn, blobs, matter)
    plan = [
        step(
            "n1",
            "graph.create_node",
            type="event.order_placed",
            evidence=[{"segment": "s3"}],
            attrs={"relation": "advances"},
        ),
        step(
            "n2",
            "graph.create_edge",
            **{"from": "$n1", "to": str(matter), "type": "part_of", "evidence": [{"segment": "s3"}]},
        ),
    ]
    cards = [Card(node=str(matter), type="matter.purchase"), Card(node=str(ex.made["n1"]), type="order")]
    later = run(conn, blobs, second_mail(), plan, cards=cards)
    with conn.transaction():
        s = Session(
            conn, turnmod.open_turn(conn, "chat", under_read=None, outside=True), TYPES, keys=ValidatesAll()
        )
        turnmod.show_refs(conn, s.turn, "edge", [ex.made["n4"], later.made["n2"]])
        confirmed = call(s, "graph.retract", {"edge": str(later.made["n2"]), "reason": "r"})
        assert confirmed.is_error and confirmed.structured == {"retracted": False, "code": "not_yours"}
        hypothesis = ex.made["n4"]
        conn.execute(
            "DELETE FROM perception.support WHERE target_id = %s AND kind = 'key_match'", (hypothesis,)
        )
        graph.regrade(conn, graph.Target("edge", hypothesis), corroboration="strict")
        out = call(s, "graph.retract", {"edge": str(hypothesis), "reason": "r"})
        assert (
            out.is_error and out.code == "not_in_scope"
        )  # outside text in context, no observation under read


# -- V13 ---------------------------------------------------------------------------------------------------


def test_v13_a_merge_is_a_proposal_and_different_hard_keys_refuse_it(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    mail = fresh("a_order_mail")
    plan = [
        step(
            "n1",
            "graph.create_node",
            type="order",
            evidence=[{"segment": "s3"}],
            facets=[{"name": "order_number", "value": key_pointer()}],
        ),
        step(
            "n2",
            "graph.create_node",
            type="order",
            evidence=[{"segment": "s2"}],
            facets=[{"name": "order_number", "value": {"segment": "s3", "from": "s3.1.1", "to": "s3.1.1"}}],
        ),
        step("n3", "graph.propose_merge", a="$n1", b="$n2", evidence=[{"segment": "s3"}]),
        step("n4", "graph.create_node", type="org", evidence=[{"segment": "s1"}]),
        step("n5", "graph.create_node", type="org", evidence=[{"segment": "s2"}]),
        step("n6", "graph.propose_merge", a="$n4", b="$n5", evidence=[{"segment": "s3"}]),
    ]
    ex = run(conn, blobs, mail, plan)
    refused = first(ex, "n3")
    assert (
        refused.is_error and refused.structured["state"] == "refused" and refused.code == "conflicting_keys"
    )
    proposed = first(ex, "n6").structured
    assert proposed["state"] == "proposed" and "question" in proposed
    q = conn.execute("SELECT kind, state, about FROM perception.question").fetchall()
    assert q == [("identity", "candidate", [{"kind": "edge", "id": proposed["proposal"]}])]
    assert conn.execute(
        "SELECT count(DISTINCT canonical_id) FROM perception.node WHERE type = 'org'"
    ).fetchone() == (2,)


# -- results and the journal -------------------------------------------------------------------------------


def test_every_result_fits_its_output_schema_and_the_journal_holds_no_text(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    mail = fresh("a_order_mail")
    plan = [*order_plan(), step("n6", "graph.create_node", type="spaceship", evidence=[{"segment": "s3"}])]
    ex = run(conn, blobs, mail, plan)
    with conn.transaction():
        s = chat_session(conn)
        results = [("graph.search", call(s, "graph.search", {"text": "lo-48"}))]
        order = results[0][1].structured["results"][0]["node"]
        results.append(("graph.neighbors", call(s, "graph.neighbors", {"node": order})))
        matter = next(n["node"] for n in results[1][1].structured["nodes"] if n["type"] == "matter.purchase")
        results.append(("graph.timeline", call(s, "graph.timeline", {"node": matter})))
    for name, result in [*((st.tool, st.result) for st in ex.steps), *results]:
        assert check(tool(name)["outputSchema"], result.structured) == [], name
        assert json.loads(result.text) == result.structured
    timeline = results[2][1].structured["items"]
    assert [i["type"] for i in timeline] == ["event.order_placed"] and timeline[0]["senses"] == ["mail"]
    # only words a hex id or uuid cannot contain by chance (a year such as 2026 can)
    words = [
        w
        for p in mail["data"]["parts"]
        for w in p["text"].split()
        if len(w) > 3 and any(c.isalpha() and c.lower() not in "abcdef" for c in w)
    ]
    rows = conn.execute("SELECT to_jsonb(c) - 'at' FROM perception.change_log c").fetchall()
    text = json.dumps([r[0] for r in rows])
    assert rows and not [w for w in words if w in text]
    assert UUID(str(ex.made["n1"]))
