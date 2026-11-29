"""The extraction contract: the schema is the strict subset, the prompt is generated from the catalog and is
the same bytes for every item, the limits the schema cannot carry are checked again, and the open list is
built from structure."""

import asyncio
import json
import re
from pathlib import Path

import pytest

from pisa.brain import extraction as brain
from pisa.catalog import load
from pisa.domain.playbooks import CATALOG
from pisa.services import open_list
from tests.catalog_world import edit, kind, make
from tests.mail_world import EventsModel, add_mail, google_account, rows, run_intake
from tests.test_storylines import MARKET, SOLD, SOLD_EVENT, SOLD_TEXT


def label(cid: str = "c0") -> dict[str, str]:
    return {"id": cid, "label": "none", "origin": "new"}


def event(**more: object) -> dict[str, object]:
    base: dict[str, object] = {
        "chunk_ids": ["c0"], "quote": "Hello there", "kind": "shipped", "playbook": "purchase_delivery",
        "status": "done", "conditional": False, "refers_to": "new", "when": "", "keys": [],
        "confidence": "high", "alt_kind": "none", "basis": "",
    }  # fmt: skip
    return base | more


def answer(**more: object) -> dict[str, object]:
    return {"lang": "en", "labels": [label()], "events": [], "effects": []} | more


def test_extraction_schema_strict_subset() -> None:
    schema = brain.render(CATALOG).schema
    assert brain.schema_keywords(schema) <= brain.STRICT_KEYWORDS
    # every property is required, every object closed
    stack = [schema]
    while stack:
        node = stack.pop()
        if node.get("type") == "object":
            assert node["additionalProperties"] is False and node["required"] == list(node["properties"])
            stack += list(node["properties"].values())
        if "items" in node:
            stack.append(node["items"])
    event_props = schema["properties"]["events"]["items"]["properties"]
    assert event_props["kind"]["enum"] == sorted(CATALOG.kinds)
    assert event_props["refers_to"]["enum"] == ["new", *(f"o{i}" for i in range(1, 9))]
    assert event_props["alt_kind"]["enum"] == ["none", *sorted(CATALOG.kinds)]
    assert event_props["keys"]["items"]["properties"]["kind"]["enum"] == sorted(CATALOG.key_kinds)
    assert schema["properties"]["labels"]["items"]["properties"]["label"]["enum"][-1] == "instruction"
    # the server checks again what the schema cannot carry
    many = answer(
        lang="not a tag",
        events=[
            event(
                quote="x" * 300,
                basis="b" * 300,
                keys=[{"kind": "other", "value": f"K{i}-123"} for i in range(7)],
            )
        ]
        + [event() for _ in range(9)],
    )
    got = brain.check(many, CATALOG, ["c0"])
    assert len(got.events) == brain.EVENTS_MAX and got.lang == "und"
    assert len(got.events[0].quote) == brain.QUOTE_MAX and len(got.events[0].basis) == brain.BASIS_MAX
    assert len(got.events[0].keys) == brain.KEYS_PER_EVENT_MAX
    assert got.counts == {
        "lang_shape": 1,
        "over_limit": 2,
        "quote_cut": 1,
        "basis_cut": 1,
        "key_over_limit": 2,
    }
    with pytest.raises(brain.Invalid, match="labels_incomplete: no label for c1"):
        brain.check(answer(), CATALOG, ["c0", "c1"])
    for bad in (
        answer(events=[event(kind="not_a_kind")]),
        answer(extra=1),
        answer(events=[event(refers_to="o9")]),
    ):
        with pytest.raises(brain.Invalid):
            brain.check(bad, CATALOG, ["c0"])
    ignored = brain.check(answer(labels=[label(), label("c9"), label()]), CATALOG, ["c0"])
    assert ignored.counts == {"label_unknown_chunk": 1, "label_duplicate": 1}


def test_prompt_generated_from_catalog(tmp_path: Path) -> None:
    root = make(tmp_path)
    before = brain.render(load([root]))
    edit(
        root, "playbooks/sale.toml", '[[rules]]\nevent = "order_placed"',
        '[[rules]]\nevent = "gift_wrapped"\nfrom = ["sold"]\nto = "sold"\nrepeatable = true\n'
        '[[rules]]\nevent = "order_placed"',
    )  # fmt: skip
    edit(
        root, "playbooks/sale.toml", "[[rules]]\nevent",
        kind("gift_wrapped", "report_done", "any", "notification").replace(
            "What gift_wrapped is.", "A box was wrapped."
        )
        + "[[rules]]\nevent",
    )  # fmt: skip
    after = brain.render(load([root]))
    assert "gift_wrapped" not in before.system and "gift_wrapped" in after.system
    assert "A box was wrapped." in after.system
    assert "gift_wrapped" in after.schema["properties"]["events"]["items"]["properties"]["kind"]["enum"]
    assert before.prefix != after.prefix
    # a playbook file is all it takes: the prompt lists every playbook of the catalog, the fallback last
    for name, pb in CATALOG.playbooks.items():
        assert f"- {name}" in brain.render(CATALOG).system and pb.guideline in brain.render(CATALOG).system
    # no kind, playbook or label name is written in the code that makes the prompt
    source = Path(brain.__file__).read_text()
    for name in (*CATALOG.kinds, *CATALOG.playbooks):
        assert not re.search(rf"[\"']{name}[\"']", source), name


def test_prompt_prefix_stable(db, secrets_key, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    asked: list[object] = []
    real = brain.prefix_cached
    monkeypatch.setattr(brain, "prefix_cached", lambda s: asked.append(1) or real(s))
    first, second = brain.render(CATALOG), brain.render(CATALOG)
    assert first.prefix.encode() == second.prefix.encode()
    google_account(db)
    add_mail(db, "m1", sender=MARKET, subject=SOLD, text=SOLD_TEXT)
    add_mail(
        db,
        "m2",
        sender="claims@brivio-sport.example.com",
        subject="Other subject",
        text="A different mail.",
        minutes=3,
    )
    model = EventsModel()
    model.say(SOLD, [SOLD_EVENT])
    run_intake(db, secrets_key, model)
    one, two = model.seen
    assert one["prompt"] != two["prompt"] and one["prompt"].split("\n")[0] != two["prompt"].split("\n")[0]
    assert one["instructions"] == two["instructions"] == first.system  # the same bytes for every item
    assert one["schema"] == two["schema"]
    marker = one["prompt"].split("\n")[0].split("item-")[1]
    assert marker not in one["instructions"] and marker not in json.dumps(one["schema"])
    assert not re.search(r"\d{4}-\d{2}-\d{2}", one["instructions"])  # no date, no item value
    assert len(asked) == 2  # the provider is asked to cache the prefix, on every call
    from pydantic_ai.settings import ModelSettings

    from pisa.brain.call import prefix_cached

    assert prefix_cached(ModelSettings(max_tokens=1)).get("cache") == {
        "messages": False
    }  # the prefix, not the item


def test_the_input_is_one_object_with_marked_text_and_no_marker_inside() -> None:
    nonce = "abc123"
    from datetime import UTC, datetime

    item = brain.InItem(
        "mail",
        datetime(2026, 3, 12, 8, 41, tzinfo=UTC),
        "Europe/Rome",
        "counterpart",
        "A",
        "a@example.com",
        "known",
        "s",
    )
    chunks = [brain.InChunk("c0", "counterpart", "new", f"Hello {nonce} there​ friend")]
    body = brain.payload(item, chunks, nonce=nonce)
    assert body["item"]["sent"] == "2026-03-12T09:41+01:00" and body["item"]["sent_weekday"] == 4
    assert body["chunks"][0]["text"] == "Helloˆthereˆfriend".replace("Helloˆthere", "Hello" + "ˆ" + "there")
    message = brain.user_message(body, nonce)
    lines = message.split("\n")
    assert lines[0] == f"marker: item-{nonce}" and lines[-1] == f"</item-{nonce}>"
    assert json.loads("\n".join(lines[2:-1])) == body
    kept = brain.fit([brain.InChunk(f"c{i}", "owner", "quoted", "q" * 900) for i in range(4)])
    assert len(kept.chunks) == 2 and kept.over_budget == 2


def test_the_open_list_names_the_threads_storylines_and_the_known_keys(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    add_mail(db, "m1", sender=MARKET, subject=SOLD, text=SOLD_TEXT)
    model = EventsModel()
    model.say(SOLD, [SOLD_EVENT])
    run_intake(db, secrets_key, model)
    add_mail(
        db,
        "m2",
        sender=MARKET,
        subject="Re: " + SOLD,
        text="Order ORD-12345 has shipped.",
        minutes=5,
        thread="t-m1",
    )
    add_mail(db, "m3", sender="x@example.com", subject="Other", text="About ORD-12345 again.", minutes=6)
    add_mail(db, "m4", sender="x@example.com", subject="Unrelated", text="Nothing here.", minutes=7)

    async def build(ref: str) -> open_list.Opened:
        from pisa.db.pool import open_pool
        from tests.conftest import dsn

        pool = await open_pool(dsn(db), max_size=2)
        try:
            async with pool.connection() as conn:
                row = await (
                    await conn.execute(
                        "SELECT id::text, thread_ref, occurred_at FROM source_item WHERE source_ref = %s",
                        (ref,),
                    )
                ).fetchone()
                assert row is not None
                text = {
                    "m2": "Order ORD-12345 has shipped.",
                    "m3": "About ORD-12345 again.",
                    "m4": "Nothing here.",
                }[ref]
                return await open_list.build(
                    conn, item=row[0], source="mail", thread=row[1], sent=row[2], text=text
                )
        finally:
            await pool.close()

    same, by_key, none = (asyncio.run(build(r)) for r in ("m2", "m3", "m4"))
    assert [e.id for e in same.entries] == ["o1"] and same.entries[0].playbook == "marketplace_sale"
    assert same.entries[0].who_owes in ("owner", "other") and same.entries[0].source_item
    assert [e.id for e in by_key.entries] == ["o1"] and by_key.storylines == same.storylines
    assert none.entries == ()
    assert rows(db, "SELECT count(*) FROM storyline") == [(1,)]
    assert open_list.commitment_kind(["request_to_owner", "owner_replied"]) == "owner_replied"
    assert open_list.commitment_kind(["request_to_owner", "acknowledged"]) in (
        "request_to_owner",
        "acknowledged",
    )


DOC = Path(__file__).resolve().parents[2] / "docs" / "pisa" / "V017-PROMPT.md"
TODAY_CHARS = 4_243  # the v0.1.6 events prompt, rendered


def prompt_doc() -> str:
    r = brain.render(CATALOG)
    sys_chars, schema_chars = len(r.system), len(r.schema_text)
    return (
        "# The extraction prompt, as generated for the shipped catalog\n\n"
        "Generated by `pisa.brain.extraction.render(catalog)`; `test_prompt_doc_in_sync` keeps this file "
        "equal to it (`PISA_WRITE_PROMPT_DOC=1` rewrites it). It is model input: change it only through the "
        "catalog or the kernel text in `brain/extraction.py`.\n\n"
        f"- System prompt: {sys_chars:,} characters, about {sys_chars // 4:,} tokens "
        "(four characters a token).\n"
        f"- Output schema: {schema_chars:,} characters, about {schema_chars // 4:,} tokens.\n"
        f"- Stable prefix: {sys_chars + schema_chars:,} characters. "
        f"Today's prompt: {TODAY_CHARS:,} characters.\n\n"
        "## System prompt\n\n````text\n" + r.system + "\n````\n\n"
        "## Output schema\n\n````json\n" + r.schema_text + "\n````\n"
    )


def test_prompt_doc_in_sync() -> None:
    import os

    if os.environ.get("PISA_WRITE_PROMPT_DOC"):
        DOC.write_text(prompt_doc(), encoding="utf-8")
    assert DOC.read_text(encoding="utf-8") == prompt_doc()
