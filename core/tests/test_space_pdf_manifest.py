"""The PDF manifest (`GET /v1/spaces/{id}/pdf`), the data the app typesets on the phone: his words and
times, one Google Maps link a place built from its place id, and no Places name or address: a place is named
only by a label he typed or confirmed (`label_by_owner`), an item at a place has no title of pisa's, and no
image, review or map goes. Synthetic data only."""

import json
from typing import Any

import psycopg

from pisa.api import spaces_schemas
from pisa.services.spaces import PDF_QUERY_WORD, SpaceService, maps_link
from tests.conftest import PROTOCOL_DIR, pair
from tests.spaces_support import place, run


def test_the_manifest_names_places_only_by_his_labels_and_links_them_by_id(
    client: Any, db: psycopg.Connection
) -> None:
    gino, museum = place(db), place(db)
    google = dict(db.execute("SELECT id::text, google_place_id FROM places").fetchall())

    async def body(s: SpaceService) -> str:
        sid = (await s.create("Firenze, sabato", "it-IT"))["space_id"]
        items = [
            {"start": "2026-12-12T09:00", "title": "Colazione da Caffè Fittizio", "place_id": gino,
             "label": "il bar di Gino", "label_by_owner": True},
            {"start": "2026-12-12T10:00", "title": "Museo Fittizio degli Uffizi", "place_id": museum,
             "label": "Museo Fittizio", "label_by_owner": False},
            {"start": "2026-12-12T15:00", "title": "Passeggiata sul fiume"},
        ]  # fmt: skip
        await s.change(sid, 0, [
            {"op": "add", "block": {"type": "schedule", "items": items}},
            {"op": "add", "block": {"type": "image", "url": "https://example.com/f.jpg", "alt": "foto"}},
            {"op": "add", "block": {"type": "map", "pins": [{"place_id": gino, "n": 1}]}},
            {"op": "add", "block": {"type": "places", "place_ids": [gino, museum]}},
            {"op": "add", "block": {"type": "checklist", "items": [{"text": "biglietti"}]}},
        ], actor="owner")  # fmt: skip
        return str(sid)

    sid = run(db, body)
    _, token = pair(db)
    got = client.get(f"/v1/spaces/{sid}/pdf", headers={"Authorization": f"Bearer {token}"})
    assert got.status_code == 200, got.text
    doc = got.json()
    spaces_schemas.SpacePdfManifest.model_validate(doc)
    assert [b["type"] for b in doc["blocks"]] == ["schedule", "places", "checklist"]  # no image, no map
    gino_slot, museum_slot, walk = doc["blocks"][0]["items"]
    assert gino_slot == {"start": "2026-12-12T09:00", "label": "il bar di Gino",
                         "link": maps_link(google[gino], "il bar di Gino")}  # fmt: skip
    assert museum_slot == {"start": "2026-12-12T10:00", "link": maps_link(google[museum], None)}
    assert f"query={PDF_QUERY_WORD}&query_place_id={google[museum]}" in museum_slot["link"]
    assert walk == {"start": "2026-12-12T15:00", "title": "Passeggiata sul fiume"}  # no place: his words
    text = json.dumps(doc, ensure_ascii=False)
    assert "Fittizio" not in text and "review" not in text and "photo" not in text and "lat" not in text


def test_the_rest_fixtures_match_the_api_models_and_the_vocabulary() -> None:
    from pisa.domain import spaces as rules

    def load(name: str) -> Any:
        return json.loads((PROTOCOL_DIR / "fixtures" / "rest" / name).read_text())

    for name in ("space_florence_day.json", "space_project.json", "space_weekend_events.json"):
        doc = load(name)
        space = spaces_schemas.Space.model_validate(doc)
        for block in doc["blocks"]:  # as stored: what code fills on read left out
            stored = {k: v for k, v in block.items() if k not in ("block_id", "group")}
            if stored["type"] == "events":
                stored["items"] = [{"tm_event_id": i["tm_event_id"]} for i in stored["items"]]
            rules.check_block(stored)
        assert space.ai_label
    manifest = spaces_schemas.SpacePdfManifest.model_validate(load("space_pdf_manifest.json"))
    slots = manifest.blocks[1].model_extra["items"]  # type: ignore[index]
    assert all("title" not in s for s in slots if "link" in s)


def test_a_mark_in_pisa_s_text_is_his_label_or_the_fixed_word_never_a_places_name(
    db: psycopg.Connection,
) -> None:
    from tests.test_spaces_grounding import add, in_turn, turn_tools

    gino, museum = place(db), place(db)
    found = {gino: {"provider": "google", "name": "Caffè Fittizio"},
             museum: {"provider": "google", "name": "Museo Fittizio"}}  # fmt: skip

    async def body(s: SpaceService) -> dict[str, Any]:
        sid = (await s.create("Firenze", "it-IT"))["space_id"]
        tools = turn_tools(s, "colazione dal bar di Gino, poi un museo", found)
        text = {"type": "text", "text": "Colazione al Caffè Fittizio, poi il Museo Fittizio"}
        items = [{"start": "2026-12-12T09:00", "title": "x", "place_id": gino, "label": "bar di Gino",
                  "label_by_owner": True}]  # fmt: skip
        await tools["change_space"](
            space_id=sid, base_revision=0, ops=[*add(text), *add({"type": "schedule", "items": items})]
        )
        return await s.pdf_manifest(sid)

    doc = in_turn(db, body)
    text = json.dumps(doc, ensure_ascii=False)
    assert "Fittizio" not in text and "⟦" not in text
    assert doc["blocks"][0]["text"] == "Colazione al bar di Gino, poi il Posto su Google Maps"
