"""Matters the user opens in their own words (spec 7, M4 row, T4.4) on a real store: a chat turn and a voice
note open a provisional matter through the same tools and plan contract (the plan stands in for the
model's); a later mail from the other side finds that matter through the store's candidate search (the key
route) and joins it; the user's own statements never confirm by themselves what someone else must do (V9's
key match needs another author's statement), while the other side's statement confirms both; a spoken
number is never a key; the opener keeps its sense's retention class."""

import hashlib
from collections.abc import Iterator, Mapping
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
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.gate import GateCatalog, check
from pisa.perception.store.migrate import migrate
from pisa.perception.store.resolve import Refusal, resolve
from pisa.perception.tools import cards as cardsmod
from pisa.perception.tools import words as wordmod
from pisa.perception.tools.executor import Executed, execute
from pisa.perception.tools.prompt import Card
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET
from tests.test_perception_party_address import anchors_the_shop

CATALOG = load()
TYPES = CATALOG.graph
GATE = GateCatalog(CATALOG)
ZONE = "Europe/Rome"
ORDER = "LO-48455"
MAIL_CONTEXT = {"account": "acct-1", "owner_addresses": ["luca@mail.example"], "folder": "inbox"}


class ValidatesAll:
    """A key guard that takes every catalog key as validated (the upper bound of the product's guard, which
    stores an order number `soft`): what the author rule must hold against."""

    def check_key(self, shown: Any, pointer: Any, facet: str, issuer: str, *, text: str | None) -> str | None:
        return None

    def validated(self, facet: str, issuer: str) -> bool:
        return True


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_owner_open"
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


# -- synthetic items through the real adapters ------------------------------------------------------------


def chat(turn: str, text: str, when: str) -> dict[str, Any]:
    raw = {"turn_id": turn, "conversation": "conv-7", "said_at": when, "text": text, "lang": "en"}
    return observe("chat", {**raw, "device": "iphone-1", "op_id": f"op-{turn}"}, {}, CATALOG)


AUDIO = b"RIFF" + bytes(60)  # a silent stand-in: the words are the transcript, a reading


def voice(capture: str, text: str, when: str) -> dict[str, Any]:
    raw = {
        "capture_id": capture,
        "device": "iphone-1",
        "op_id": f"op-{capture}",
        "started": "2026-11-10T07:45:00Z",
        "ended": when,
        "audio": {
            "file": "blobs/" + hashlib.sha256(AUDIO).hexdigest(),
            "media_type": "audio/wav",
            "size": 64,
        },
        "speech": [0.2, 5.8],
        "transcript": {
            "text": text,
            "lang": "en",
            "align": [[0, 1, 0.2, 0.3]],
            "engine": {"name": "edge.transcribe", "version": "0"},
        },
    }
    return observe("voice", raw, {}, CATALOG)


def mail(body: str, mid: str) -> dict[str, Any]:
    msg = EmailMessage()
    msg["From"] = "Lumen & Oak <orders@lumen-oak.example>"
    msg["To"] = "Luca <luca@mail.example>"
    msg["Subject"] = f"Order {ORDER}"
    msg["Date"] = "Wed, 11 Nov 2026 08:14:09 +0000"
    msg["Message-ID"] = f"<{mid}@lumen-oak.example>"
    msg.set_content(body)
    return observe("mail", msg.as_bytes(), MAIL_CONTEXT, CATALOG)


def body_segment(obs: Mapping[str, Any]) -> str:
    """The first segment of the user's or the sender's new words that states the order number."""
    for s in obs["data"]["segments"]:
        found = resolve(obs, {"segment": s["id"]})
        if s["origin"] == "new" and not isinstance(found, Refusal) and ORDER in (found.text or ""):
            return s["id"]
    raise AssertionError("no segment states the order")


def words_of(obs: Mapping[str, Any], local: str, value: str) -> dict[str, Any]:
    """A pointer to the words of `value` in a text segment, by word ids (never offsets)."""
    seg = next(s for s in obs["data"]["segments"] if s["id"] == local)
    part = next(p for p in obs["data"]["parts"] if p["id"] == seg["part"])
    sel = seg["selector"][0] if isinstance(seg["selector"], list) else seg["selector"]
    text = part["text"][sel["start"] : sel["end"]]
    at = text.index(value)
    hit = [
        (n, w)
        for n, sentence in enumerate(wordmod.split(text), 1)
        for w, (a, b) in enumerate(sentence, 1)
        if at <= a and b <= at + len(value)
    ]
    (fs, fw), (ls, lw) = hit[0], hit[-1]
    return {"segment": local, "from": wordmod.word_id(local, fs, fw), "to": wordmod.word_id(local, ls, lw)}


def opener_plan(obs: Mapping[str, Any], *, key: bool = True) -> list[dict[str, Any]]:
    """The plan a reader emits for the user's opener: the order (its number pointed at), the matter, the
    event that opens it, its `part_of`, and the order's role."""
    seg = body_segment(obs)
    order: dict[str, Any] = {"type": "order", "evidence": [{"segment": seg}], "reason": "the order"}
    if key:
        order["facets"] = [{"name": "order_number", "value": {**words_of(obs, seg, ORDER), "slot": "key"}}]
    return [
        {"ref": "n1", "tool": "graph.create_node", "arguments": order},
        {
            "ref": "n2",
            "tool": "graph.create_node",
            "arguments": {
                "type": "matter.purchase",
                "evidence": [{"segment": seg, "slot": "kind"}],
                "reason": "r",
            },
        },
        {
            "ref": "n3",
            "tool": "graph.create_node",
            "arguments": {
                "type": "event.order_placed",
                "evidence": [{"segment": seg, "slot": "kind"}],
                "attrs": {"relation": "opens"},
                "reason": "the user says they ordered",
            },
        },
        {
            "ref": "n4",
            "tool": "graph.create_edge",
            "arguments": {
                "from": "$n3",
                "to": "$n2",
                "type": "part_of",
                "evidence": [{"segment": seg}],
                "reason": "r",
            },
        },
        {
            "ref": "n5",
            "tool": "graph.create_edge",
            "arguments": {
                "from": "$n2",
                "to": "$n1",
                "type": "role",
                "label": "order",
                "evidence": [{"segment": seg}],
                "reason": "r",
            },
        },
    ]


def join_plan(obs: Mapping[str, Any], matter: str, relation: str = "advances") -> list[dict[str, Any]]:
    """The plan of a later item that joins the matter it was shown: its event and its `part_of`."""
    seg = body_segment(obs)
    return [
        {
            "ref": "n1",
            "tool": "graph.create_node",
            "arguments": {
                "type": "event.order_placed",
                "evidence": [{"segment": seg, "slot": "kind"}],
                "attrs": {"relation": relation},
                "reason": "r",
            },
        },
        {
            "ref": "n2",
            "tool": "graph.create_edge",
            "arguments": {
                "from": "$n1",
                "to": matter,
                "type": "part_of",
                "evidence": [{"segment": seg}],
                "reason": "r",
            },
        },
    ]


def run(
    conn: psycopg.Connection,
    blobs: BlobStore,
    obs: Mapping[str, Any],
    plan: list[dict[str, Any]],
    *,
    cards: list[Card] | None = None,
    keys: Any = None,
    media: Mapping[str, bytes] | None = None,
) -> Executed:
    ex = execute(
        conn,
        obs,
        plan,
        types=TYPES,
        gate=lambda o: check(o, GATE),
        blobs=blobs,
        owner_zone=ZONE,
        cards=cards or [],
        keys=keys,
        media=media,
    )
    assert ex.ingest.status != "refused", ex.ingest.codes
    assert all(not s.result.is_error for s in ex.steps), [(s.ref, s.result.code) for s in ex.steps]
    return ex


def grade(conn: psycopg.Connection, edge: UUID) -> str:
    row = conn.execute(
        "SELECT grade FROM perception.edge WHERE edge_id = %s AND upper_inf(sys)", (edge,)
    ).fetchone()
    assert row is not None
    return str(row[0])


def matters(conn: psycopg.Connection) -> int:
    row = conn.execute("SELECT count(*) FROM perception.node WHERE class = 'matter'").fetchone()
    return int(row[0]) if row else 0


OPENER = f"Ordered the brass lamp from Lumen & Oak, order {ORDER}. Expecting it by Friday."
AGAIN = f"Still waiting for the lamp, it is order {ORDER}."
SHOP = f"Your order {ORDER} is confirmed: Arco desk lamp, brass."


# -- the tests --------------------------------------------------------------------------------------------


def test_a_chat_turn_of_the_user_opens_a_provisional_matter(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    obs = chat("t-1", OPENER, "2026-11-09T19:00:00Z")
    ex = run(conn, blobs, obs, opener_plan(obs))
    matter, event_edge = ex.made["n2"], ex.made["n4"]
    row = conn.execute(
        "SELECT n.status, n.made_by FROM perception.node n WHERE n.id = %s", (matter,)
    ).fetchone()
    assert row == ("provisional", "model")  # a hypothesis may open a provisional matter, never more
    assert grade(conn, event_edge) == "hypothesis"
    trust, retention = conn.execute(
        "SELECT trust, retention_class FROM perception.observation WHERE id = %s",
        (bytes.fromhex(obs["id"].removeprefix("sha256:")),),
    ).fetchone() or ("", "")
    assert (trust, retention) == ("owner_proven", "owner_statement")
    author, origin = conn.execute(
        "SELECT g.author, g.origin FROM perception.support s "
        "JOIN perception.segment g ON g.id = s.segment_id WHERE s.target_kind = 'node' AND s.target_id = %s",
        (matter,),
    ).fetchone() or ("", "")
    assert (author, origin) == ("owner", "new")
    strength = conn.execute(
        "SELECT strength FROM perception.facet WHERE name = 'order_number' AND upper_inf(sys)"
    ).fetchone()
    assert strength == ("soft",)  # the product's guard: an order number confirms nothing until the user's yes


def test_a_voice_note_opens_a_matter_and_its_spoken_number_is_never_a_key(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    obs = voice("v-1", f"so I ordered a lamp from Lumen and Oak today, order {ORDER}", "2026-11-10T07:46:00Z")
    media = {"sha256:" + hashlib.sha256(AUDIO).hexdigest(): AUDIO}
    seg = obs["data"]["segments"][0]["id"]
    plan = opener_plan(obs, key=False)
    plan[0]["arguments"]["facets"] = [
        {"name": "order_number", "value": {"segment": seg, "slot": "key"}}
    ]  # the whole span: a reading
    ex = run(conn, blobs, obs, plan, keys=ValidatesAll(), media=media)
    codes = [r.code for s in ex.steps for r in s.result.refusals]
    assert "key_demoted" in codes
    assert conn.execute(
        "SELECT count(*) FROM perception.facet WHERE strength IN ('key', 'soft')"
    ).fetchone() == (0,)
    assert grade(conn, ex.made["n4"]) == "hypothesis"
    retention = conn.execute(
        "SELECT retention_class FROM perception.observation WHERE id = %s",
        (bytes.fromhex(obs["id"].removeprefix("sha256:")),),
    ).fetchone()
    assert retention == ("audio_short",)  # spec 3.4: a voice note's class, whatever it opens


def test_the_shop_s_later_mail_finds_the_user_s_matter_by_its_key_and_joins_it(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """The shop is the matter's anchored party (the user's own mail to it, which states no key): its mail
    finds the user's matter by the key and joins it, and its statement of the key confirms both links."""
    opener = chat("t-1", OPENER, "2026-11-09T19:00:00Z")
    first = run(conn, blobs, opener, opener_plan(opener), keys=ValidatesAll())
    matter = str(first.made["n2"])
    anchors_the_shop(conn, blobs, matter, "2026-11-10T09:00:00Z")
    shop = mail(SHOP, "m1")
    shown, found = cardsmod.find_cards(conn, shop, TYPES)
    hit = next(f for f in found if str(f.node) == matter)
    assert "key" in hit.routes and all("key" in f.routes for f in found if f.type == "order")
    assert shown[0].node == matter  # the key reaches the matter itself, ranked first
    joined = run(conn, blobs, shop, join_plan(shop, matter), cards=shown, keys=ValidatesAll())
    assert matters(conn) == 1  # the mail joined the user's matter: no second one
    # the other side states the key: the shop's step and the user's opener are both confirmed by key
    assert grade(conn, joined.made["n2"]) == "confirmed"
    assert grade(conn, first.made["n4"]) == "confirmed"


def test_the_user_s_own_words_alone_never_confirm_what_the_shop_must_do(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """Two of the user's own statements of the key leave the shop's step a hypothesis, even with the shop
    anchored (the user's own mail to it); the anchored shop's own statement confirms."""
    opener = chat("t-1", OPENER, "2026-11-09T19:00:00Z")
    first = run(conn, blobs, opener, opener_plan(opener), keys=ValidatesAll())
    matter = str(first.made["n2"])
    anchors_the_shop(conn, blobs, matter, "2026-11-10T09:00:00Z")
    again = chat("t-2", AGAIN, "2026-11-10T08:30:00Z")
    shown, _ = cardsmod.find_cards(conn, again, TYPES)
    second = run(conn, blobs, again, join_plan(again, matter, "restates"), cards=shown, keys=ValidatesAll())
    # two of the user's own statements of a validated key: the shop's step stays a hypothesis
    assert grade(conn, first.made["n4"]) == "hypothesis"
    assert grade(conn, second.made["n2"]) == "hypothesis"
    assert conn.execute("SELECT count(*) FROM perception.support WHERE kind = 'key_match'").fetchone() == (0,)
    shop = mail(SHOP, "m1")
    shown, _ = cardsmod.find_cards(conn, shop, TYPES)
    third = run(conn, blobs, shop, join_plan(shop, matter), cards=shown, keys=ValidatesAll())
    for edge in (first.made["n4"], second.made["n2"], third.made["n2"]):
        assert grade(conn, edge) == "confirmed"  # the shop's word, not the user's, confirms
    assert matters(conn) == 1


def test_the_rule_binds_only_kinds_the_user_does_not_author(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """The user's report of their own sale (`user_reports_sale`, author `owner`) is the user's own act: two of
    their statements of its key confirm it, as V9 always has."""
    text = "Sold the turntable on Swapshelf, order SW-30588."
    one = chat("t-1", text, "2026-11-05T17:50:00Z")
    seg = one["data"]["segments"][0]["id"]
    pointer = {**words_of(one, seg, "SW-30588"), "slot": "key"}
    plan = [
        {
            "ref": "n1",
            "tool": "graph.create_node",
            "arguments": {
                "type": "order",
                "evidence": [{"segment": seg}],
                "facets": [{"name": "order_number", "value": pointer}],
                "reason": "r",
            },
        },
        {
            "ref": "n2",
            "tool": "graph.create_node",
            "arguments": {
                "type": "matter.sale",
                "evidence": [{"segment": seg, "slot": "kind"}],
                "reason": "r",
            },
        },
        {
            "ref": "n3",
            "tool": "graph.create_node",
            "arguments": {
                "type": "event.user_reports_sale",
                "evidence": [{"segment": seg, "slot": "kind"}],
                "attrs": {"relation": "opens"},
                "reason": "r",
            },
        },
        {
            "ref": "n4",
            "tool": "graph.create_edge",
            "arguments": {
                "from": "$n3",
                "to": "$n2",
                "type": "part_of",
                "evidence": [{"segment": seg}],
                "reason": "r",
            },
        },
        {
            "ref": "n5",
            "tool": "graph.create_edge",
            "arguments": {
                "from": "$n2",
                "to": "$n1",
                "type": "role",
                "label": "order",
                "evidence": [{"segment": seg}],
                "reason": "r",
            },
        },
    ]
    first = run(conn, blobs, one, plan, keys=ValidatesAll())
    two = chat("t-2", "The turntable buyer paid, order SW-30588.", "2026-11-06T09:00:00Z")
    seg2 = two["data"]["segments"][0]["id"]
    again = [
        {
            "ref": "n1",
            "tool": "graph.create_node",
            "arguments": {
                "type": "event.user_reports_sale",
                "evidence": [{"segment": seg2, "slot": "kind"}],
                "attrs": {"relation": "restates"},
                "reason": "r",
            },
        },
        {
            "ref": "n2",
            "tool": "graph.create_edge",
            "arguments": {
                "from": "$n1",
                "to": str(first.made["n2"]),
                "type": "part_of",
                "evidence": [{"segment": seg2}],
                "reason": "r",
            },
        },
    ]
    shown, _ = cardsmod.find_cards(conn, two, TYPES)
    run(conn, blobs, two, again, cards=shown, keys=ValidatesAll())
    assert grade(conn, first.made["n4"]) == "confirmed"


def test_a_value_inside_a_longer_token_is_not_stated(conn: psycopg.Connection, blobs: BlobStore) -> None:
    opener = chat("t-1", OPENER, "2026-11-09T19:00:00Z")
    run(conn, blobs, opener, opener_plan(opener))
    assert cardsmod.stated_keys(conn, [f"order {ORDER.lower()}"]) == (("order_number", ORDER.lower()),)
    assert cardsmod.stated_keys(conn, [f"order {ORDER.lower()}7"]) == ()
    assert cardsmod.stated_keys(conn, [f"order x{ORDER.lower()}"]) == ()
    assert cardsmod.stated_keys(conn, []) == ()
