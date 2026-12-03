"""The extraction prompt from the catalog: a byte-stable system prompt and schema with nothing of an item in
them, and a data block that fences the item with a random marker, keeps every offset, shows candidates as
typed fields only, and yields the context the plan is checked against."""

import json
import re
import shutil
from pathlib import Path
from typing import Any

import pytest

from pisa.catalog import BUILTIN_ROOT, load
from pisa.perception.store.resolve import Resolved, resolve
from pisa.perception.tools import plan, words
from pisa.perception.tools.prompt import Card, data_block, new_nonce, render, shown_text
from tests.perception_examples import EXAMPLES

CATALOG = load()
TYPES = CATALOG.graph
NONCE = "0123456789abcdef"
TAG = f"item-{NONCE}"
ZONE = "Europe/Rome"


def block(name: str, **kw: Any) -> Any:
    return data_block(EXAMPLES[name](), TYPES, owner_zone=ZONE, nonce=NONCE, **kw)


def test_the_system_prompt_and_schema_are_byte_stable_and_hold_nothing_of_an_item() -> None:
    a, b = render(TYPES), render(load().graph)
    assert a.system == b.system and a.schema_text == b.schema_text
    assert a.schema == plan.plan_schema(extraction=True)
    assert "item-" not in a.prefix and not re.search(r"[0-9a-f]{16}", a.prefix)
    assert not re.search(r"\d{4}-\d{2}-\d{2}", a.system)


def test_the_system_prompt_is_built_from_the_catalog() -> None:
    system = render(TYPES).system
    for name, kind in TYPES.events.items():
        assert f"- {name} ({kind.act}, " in system and kind.guideline in system
        for example in kind.examples:
            assert example.text in system
    for name in TYPES.matters:
        assert f"\n- {name}: roles " in system
    for name in TYPES.edges:
        assert f"\n- {name}: " in system
    for name in TYPES.entity_types:
        assert f"\n- {name} (entity)" in system
    assert "- user_reports_sale (report_done, by the user)" in system
    assert "owner_reports" not in system


def test_a_catalog_edit_changes_the_prompt(tmp_path: Path) -> None:
    root = tmp_path / "c"
    shutil.copytree(BUILTIN_ROOT, root, ignore=shutil.ignore_patterns("*.py", "__pycache__"))
    path = root / "types" / "events" / "shipped.toml"
    path.write_text(path.read_text().replace("on their way", "in transit"))
    edited = load([root])
    assert render(edited.graph).system != render(TYPES).system
    assert edited.digest.types != CATALOG.digest.types and edited.digest.catalog != CATALOG.digest.catalog


def test_the_marker_fences_the_item_and_is_new_for_every_call() -> None:
    lines = block("a_order_mail").message.split("\n")
    assert lines[0] == f"marker: {TAG}" and lines[1] == f"<{TAG}>" and lines[-1] == f"</{TAG}>"
    assert len(lines) == 4 and json.loads(lines[2])["item"]["sense"] == "mail"
    one, two = new_nonce(), new_nonce()
    assert one != two and re.fullmatch(r"[0-9a-f]{16}", one)


def test_the_item_and_its_segments_are_typed_facts_and_text() -> None:
    b = block("a_order_mail")
    item = b.body["item"]
    assert item == {
        "sense": "mail",
        "record": "message",
        "captured": "2026-11-12T09:14+01:00",
        "weekday": 4,
        "zone": ZONE,
        "actor": item["actor"],
        "trust": "outside",
        "channel": item["channel"],
    }
    assert item["actor"]["role"] == "counterpart" and item["actor"]["name"] == "Lumen & Oak"
    assert [s["id"] for s in b.body["segments"]] == ["s1", "s2", "s3", "s4"]
    s3, s4 = b.body["segments"][2:]
    assert (s4["author"], s4["origin"], s4["outside"], s4["part"]) == ("owner", "quoted", True, "body")
    assert "sentences" not in s4 and s4["text"].startswith("On 11 Nov 2026 Luca wrote:\n> ")
    assert b.context.segments["s4"] == plan.Shown(
        local=True, author="owner", origin="quoted", trust="outside"
    )
    assert "text" not in s3 and s3["sentences"] == {
        "s3.1": "Your order LO - 48213 is confirmed : Arco desk lamp , brass , € 89.00 ."
    }
    assert b.context.segments["s3"].words is not None
    assert b.context.extraction and b.context.candidates == {}


@pytest.mark.parametrize("name", sorted(EXAMPLES))
def test_every_word_shown_is_the_source_s_own_at_its_span(name: str) -> None:
    obs = EXAMPLES[name]()
    b = data_block(obs, TYPES, owner_zone=ZONE, nonce=NONCE)
    for row in b.body["segments"]:
        found = resolve(obs, {"segment": row["id"]})
        assert isinstance(found, Resolved)
        shown = b.context.segments[row["id"]]
        if "sentences" not in row:
            assert shown.words is None
            if "text" in row:
                assert found.text is not None and row["text"] == shown_text(found.text, TAG)
            continue
        assert found.text is not None and shown.words is not None and "text" not in row
        assert list(row["sentences"]) == [f"{row['id']}.{n}" for n in range(1, len(shown.words) + 1)]
        for (key, line), sentence in zip(row["sentences"].items(), shown.words, strict=True):
            listed = line.split(" ")
            assert len(listed) == len(sentence)
            for m, word in enumerate(listed, 1):
                at = plan.span(shown, {"segment": row["id"], "from": f"{key}.{m}", "to": f"{key}.{m}"})
                assert not isinstance(at, plan.Refusal) and at[0] is not None and at[1] is not None
                assert found.text[at[0] : at[1]] == word
                if found.as_read:
                    continue  # a reading's offsets map through its `align` (the resolver's own tests)
                narrowed = resolve(obs, {"segment": row["id"], "start": at[0], "end": at[1]})
                assert isinstance(narrowed, Resolved) and narrowed.text == word


def test_readings_and_decoded_codes_are_shown_as_such() -> None:
    b = block("d_photo_glance")
    rows = {r["id"]: r for r in b.body["segments"]}
    assert (
        rows["s2"]["as_read"] is True
        and rows["s2"]["reading"] == "d1"
        and rows["s2"]["fidelity"] == "reading"
    )
    assert rows["s3"]["value"]["value"] == "ZX-7731-204" and rows["s3"]["fidelity"] == "decoded"
    assert "as_read" not in rows["s3"]
    assert b.context.segments["s2"].descriptions == ("d1",)
    assert b.body["item"]["trust"] == "owner_proven"


def test_hidden_characters_and_a_copy_of_the_marker_are_replaced_one_for_one() -> None:
    text = f"pay {TAG} now\u200b\u202e ok  twice \u02c6"
    shown = shown_text(text, TAG)
    assert len(shown) == len(text) and TAG not in shown
    assert shown == "pay " + "\ufffd" * len(TAG) + " now\ufffd\ufffd ok  twice \u02c6"
    obs = EXAMPLES["b_chat_turn"]()
    part = obs["data"]["parts"][0]
    part["text"] = TAG + part["text"][len(TAG) :]
    b = data_block(obs, TYPES, owner_zone=ZONE, nonce=NONCE)
    assert b.message.count(TAG) == 3
    assert next(iter(b.body["segments"][0]["sentences"].values())).startswith("\ufffd")


def test_no_data_mark_is_added_the_fence_and_the_outside_flags_spotlight() -> None:
    b = block("a_order_mail")
    assert "\u02c6" not in b.message and "\u02c6" not in render(TYPES).system
    assert all(isinstance(row["outside"], bool) for row in b.body["segments"])
    system = render(TYPES).system
    assert '"outside" (true: not the user\'s own proven words)' in system
    assert '"sentences"' in system and "s3.2.4" in system


def test_candidates_are_cards_of_typed_fields_only() -> None:
    cards = [
        Card(node="m-1", type="matter.purchase", state="ordered", roles=(("seller", "o-1"),)),
        Card(node="o-1", type="org", facets=(("name", "Lumen & Oak"), ("domain", "lumen-oak.example"))),
        Card(node="e-1", type="event.order_placed", facets=(("order_number", "LO-48213"),), t="2026-11-12"),
    ]
    b = block("a_order_mail", cards=cards)
    assert b.body["candidates"] == [
        {"node": "m-1", "type": "matter.purchase", "state": "ordered", "roles": {"seller": "o-1"}},
        {"node": "o-1", "type": "org", "facets": {"name": "Lumen & Oak", "domain": "lumen-oak.example"}},
        {
            "node": "e-1",
            "type": "event.order_placed",
            "facets": {"order_number": "LO-48213"},
            "t": "2026-11-12",
        },
    ]
    assert b.context.candidates == {"m-1": "matter.purchase", "o-1": "org", "e-1": "event.order_placed"}
    for bad, code in (
        (Card(node="x", type="lamp"), "card_unknown_type"),
        (Card(node="x", type="org", facets=(("tracking_number", "1"),)), "card_unknown_facet"),
        (Card(node="x", type="matter.purchase", roles=(("venue", "o-1"),)), "card_unknown_role"),
        (Card(node="x", type="matter.purchase", state="booked"), "card_unknown_state"),
        (Card(node="x", type="org", state="ordered"), "card_unknown_state"),
    ):
        with pytest.raises(ValueError, match=code):
            block("a_order_mail", cards=[bad])


def test_an_instruction_segment_is_marked_and_supports_nothing() -> None:
    b = block("a_order_mail", instruction=frozenset({"s2"}))
    assert b.body["segments"][1]["instruction"] is True and b.context.segments["s2"].instruction
    p = [
        {
            "ref": "n1",
            "tool": "graph.create_node",
            "arguments": {"type": "org", "evidence": [{"segment": "s2"}], "reason": "r"},
        }
    ]
    assert plan.validate(p, TYPES, b.context).refusals[0].detail == "instruction"


def test_the_spec_s_parcel_plan_validates_against_the_order_mail_s_block() -> None:
    b = block("a_order_mail", cards=[Card(node="o-1", type="org")])
    assert b.body["segments"][2]["sentences"]["s3.1"].startswith("Your order LO - 48213 ")
    key = {"segment": "s3", "from": "s3.1.3", "to": "s3.1.5", "slot": "key"}
    p = [
        {
            "ref": "n1",
            "tool": "graph.create_node",
            "arguments": {
                "type": "matter.purchase",
                "evidence": [{"segment": "s3", "slot": "kind"}],
                "reason": "r",
            },
        },
        {
            "ref": "n2",
            "tool": "graph.create_node",
            "arguments": {
                "type": "event.order_placed",
                "evidence": [{"segment": "s3", "slot": "kind"}],
                "attrs": {"status": "done", "relation": "opens"},
                "facets": [{"name": "order_number", "value": key}],
                "reason": "The shop confirms an order with a number.",
            },
        },
        {
            "ref": "n3",
            "tool": "graph.create_edge",
            "arguments": {
                "from": "$n2",
                "to": "$n1",
                "type": "part_of",
                "evidence": [{"segment": "s3"}],
                "reason": "r",
            },
        },
        {
            "ref": "n4",
            "tool": "graph.create_edge",
            "arguments": {
                "from": "$n1",
                "to": "o-1",
                "type": "role",
                "label": "seller",
                "evidence": [{"segment": "s1"}],
                "reason": "r",
            },
        },
        {
            "ref": "n5",
            "tool": "graph.create_node",
            "arguments": {
                "type": "event.order_placed",
                "evidence": [{"segment": "s4"}],
                "attrs": {"relation": "restates"},
                "reason": "r",
            },
        },
    ]
    assert plan.validate(p, TYPES, b.context).ok
    got = plan.span(b.context.segments["s3"], key)
    assert not isinstance(got, plan.Refusal)
    start, end = got
    found = resolve(EXAMPLES["a_order_mail"](), {"segment": "s3", "start": start, "end": end})
    assert isinstance(found, Resolved) and found.text == "LO-48213"
    assert words.parse(key["from"]) == ("s3", 1, 3)
