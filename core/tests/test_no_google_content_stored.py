"""D-183, Google Places terms: of a Google place pisa keeps its `google_place_id` and its coordinates
(30 days), nothing else of Google's. No name, address, rating, hours, reviews, summaries or photo names, in
`places` or in what a turn showed (`messages.shown`, migration 0049). A reader that needs the name reads it
again from Google (a Details call, under the cap); when nothing can be read, the place shows with pisa's own
label and its link to Google Maps, never with stale Google text. The 0048 amendment clears what a 0.1.17
server kept.

Synthetic data only (tests/research_world.py)."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from pisa.services import conversation_history
from tests.places_env import PlaceEnv, at_location, run_places
from tests.research_world import ResearchWorld
from tests.test_google_details_not_cached import everything_stored
from tests.test_migration_upgrade import _migrate_with, _through, own_url  # noqa: F401 (the fixture)

NOW = datetime(2026, 10, 20, 11, 0, tzinfo=UTC)
PONTE, ANSA = "Osteria sul Ponte", "Bistrot dell'Ansa"

# Google's content about the two places (tests/research_world.py): none of it may be stored
GOOGLE = (
    PONTE,
    ANSA,
    "Alzaia del Canale Finto",  # an address
    "Ripa della Porta Finta",
    "Terrazza proprio sul Naviglio",  # a review
    "La terrazza sul canale",  # Google's review summary
    "Riepilogo creato con Gemini",
    "ph0abcd",  # a photo's name
    "4.5 (820)",  # a rating, as a cell
    '"rating": 4.5',
    '"open_now": true',
    '"closes_at": "2026',
)


def _frames(ponte: dict[str, Any], ansa: dict[str, Any]) -> list[dict[str, Any]]:
    """What a research turn put on the phone, as its `present` frames sent it: the place, the places card,
    the comparison and the findings sheet (with its map, its table and one place left out)."""
    pid = ponte["id"]
    item = {
        "place_id": pid, "name": PONTE, "why": f"{PONTE}: la terrazza sull'acqua, come piace a te.",
        "checks": [{"requirement": "terrazza", "status": "verified", "source": "https://guida.example.it/x"}],
        "distance_m": 300, "travel_min": 4, "open_now": True, "rating": 4.5, "sources": [],
        "lat": ponte["lat"], "lon": ponte["lon"], "photo_count": 3, "rating_count": 820, "price_level": 2,
        "closes_at": "2026-10-20T23:00:00+02:00", "opens_at": None, "menu_url": None, "fits": ["terrazza"],
        "different": False,
    }  # fmt: skip
    compare = {
        "title": "A confronto", "criteria": ["voto", "distanza"],
        "rows": [
            {"place_id": p["id"], "name": name, "cells": [
                {"status": "verified", "value": f"{p['rating']} ({p['rating_count']})", "source": "Google"},
                {"status": "verified", "value": "300 m · 4 min", "source": "Google"},
            ]} for p, name in ((ponte, PONTE), (ansa, ANSA))
        ],
    }  # fmt: skip
    sheet = {
        "title": "Dove cenare",
        "blocks": [
            {"type": "section", "title": f"Scelta: {PONTE}"},
            {"type": "map", "pins": [{"id": "r1", "name": PONTE, "lat": ponte["lat"], "lon": ponte["lon"],
                                      "pick": True}]},
            {"type": "findings", "rows": [{
                "id": "r1", "kind": "place", "name": PONTE, "place_id": pid, "pick": True,
                "why": "La terrazza sull'acqua.", "walk": "4 min", "rating": "4.5 (820)", "price": "€€",
                "open_at_asked": {"ok": True, "source": "map", "hours": "aperto, fino alle 23:00"},
                "lat": ponte["lat"], "lon": ponte["lon"],
            }]},
            {"type": "table", "columns": ["Posto", "A piedi", "Voto", "Aperto", "Prezzo", "Citato da"],
             "rows": [[PONTE, "4 min", "4.5 (820)", "aperto, fino alle 23:00", "€€", "guida.example.it"]]},
            {"type": "text", "text": f"Perché per te ora: {PONTE} ha la terrazza."},
        ],
        "excluded": [{"name": ANSA, "why": "chiuso a quell'ora", "source": "map"}],
    }  # fmt: skip
    return [
        {"kind": "place", "object_id": f"place:{pid}", "revision": 1,
         "ref": {"place_id": pid, "detail": "card"}},
        {"kind": "places", "object_id": f"places:{uuid.uuid4()}", "revision": 2,
         "data": {"title": "Dove cenare", "request": "cena sul naviglio", "places": [item]}},
        {"kind": "compare", "object_id": f"compare:{uuid.uuid4()}", "revision": 3, "data": compare},
        {"kind": "sheet", "object_id": f"sheet:{uuid.uuid4()}", "revision": 4, "data": sheet},
    ]  # fmt: skip


def _a_turn_that_showed_them(
    db: psycopg.Connection, secrets_key: str, world: ResearchWorld
) -> dict[str, Any]:
    """Search (the two places), the card and the sheet, then a turn that showed them, kept as the server keeps
    a reply. Returns what the history needs to read it back, and what was sent."""
    device = at_location(db, (45.452, 9.081), NOW - timedelta(minutes=1))
    conversation = uuid.uuid4()
    db.execute(
        "INSERT INTO conversations (id, device_id, started_at, last_message_at) VALUES (%s, %s, %s, %s)",
        (conversation, device, NOW, NOW),
    )

    async def go(env: PlaceEnv) -> dict[str, Any]:
        [ponte] = await env.places.search("osteria naviglio", near=None, limit=1, provider="google")
        [ansa] = await env.places.search("bistrot ansa", near=None, limit=1, provider="google")
        assert ponte["name"] == PONTE and ansa["name"] == ANSA  # this turn's results, in memory
        place = uuid.UUID(ponte["id"])
        card = await env.places.card(place, reviews=True, travel=False)
        assert card["name"] == PONTE and card["address"].startswith("Alzaia")  # read from Google now
        assert card["reviews"] and all(r["author"] and r["author_uri"] for r in card["reviews"])
        sheet = await env.places.detail_sheet(place)
        assert sheet["name"] == PONTE and sheet["reviews"] and sheet["photos"]
        assert all(r["author"] and r["author_uri"] for r in sheet["reviews"])
        assert all(p["attribution"]["name"] and p["attribution"]["uri"] for p in sheet["photos"])
        assert await env.places.name(place) == PONTE  # from Google, under the cap
        sent = _frames(ponte, ansa)
        async with env.pool.connection() as conn:
            kept = await conversation_history.keepable(conn, sent, {ponte["id"]: PONTE, ansa["id"]: ANSA})
            await conn.execute(
                "INSERT INTO messages (conversation_id, role, content, lang, created_at, shown) "
                "VALUES (%s, 'assistant', 'Ecco i posti.', 'it-IT', %s, %s)",
                (conversation, NOW, Jsonb(kept)),
            )
        return {"device": uuid.UUID(device), "conversation": conversation, "sent": sent, "ponte": ponte,
                "ansa": ansa}  # fmt: skip

    return run_places(db, secrets_key, world, NOW, go, keys=("google",))


def _read_back(db: psycopg.Connection, secrets_key: str, world: ResearchWorld, turn: dict[str, Any]) -> Any:
    async def go(env: PlaceEnv) -> list[dict[str, Any]]:
        async with env.pool.connection() as conn:
            found = await conversation_history.turns(
                conn, turn["device"], turn["conversation"], 50, None, places=env.places
            )
        assert found is not None
        [reply] = found[0]
        return reply["shown"]

    return run_places(db, secrets_key, world, NOW, go, keys=("google",))


def test_a_google_place_leaves_only_its_id_and_its_coordinates(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    world = ResearchWorld()
    turn = _a_turn_that_showed_them(db, secrets_key, world)
    stored = everything_stored(db)
    for needle in GOOGLE:
        assert needle not in stored, needle
    rows = db.execute(
        "SELECT name, address, google_place_id, lat IS NOT NULL, coords_source, category FROM places "
        "ORDER BY google_place_id"
    ).fetchall()
    assert rows == [
        (None, None, "ChIJansanaviglio002", True, "google", rows[0][5]),
        (None, None, "ChIJpontenaviglio01", True, "google", "italian_restaurant"),
    ]  # the category is pisa's key for Google's type (`category_key`), not Google's text
    # the turn kept its place ids and pisa's own words
    kept = db.execute(
        "SELECT shown FROM messages WHERE conversation_id = %s", (turn["conversation"],)
    ).fetchone()
    assert kept is not None
    text = json.dumps(kept[0], ensure_ascii=False)
    assert turn["ponte"]["id"] in text and "la terrazza sull'acqua, come piace a te" in text
    assert "guida.example.it" in text and "terrazza" in text


def test_the_history_reads_the_places_again_from_google(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    world = ResearchWorld()
    turn = _a_turn_that_showed_them(db, secrets_key, world)
    before = len(world.routes("google.details"))
    shown = _read_back(db, secrets_key, world, turn)
    assert len(world.routes("google.details")) > before  # read again, not from a copy
    sent = turn["sent"]
    assert [(s["kind"], s["object_id"], s["revision"]) for s in shown] == [
        (s["kind"], s["object_id"], s["revision"]) for s in sent
    ]
    place, places, compare, sheet = shown
    assert place == {**sent[0], "data": None}  # by reference: unchanged
    [item] = places["data"]["places"]
    assert set(item) == set(sent[1]["data"]["places"][0])  # the same shape as sent
    assert item["name"] == PONTE and item["rating"] == 4.5 and item["rating_count"] == 820
    assert item["why"] == f"{PONTE}: la terrazza sull'acqua, come piace a te."
    assert item["lat"] is not None and item["open_now"] is not None
    assert item["checks"] == sent[1]["data"]["places"][0]["checks"] and item["fits"] == ["terrazza"]
    assert [r["name"] for r in compare["data"]["rows"]] == [PONTE, ANSA]
    assert compare["data"]["rows"][0]["cells"][0]["value"] == "4.5 (820)"
    assert compare["data"]["rows"][0]["cells"][1] == sent[2]["data"]["rows"][0]["cells"][1]  # pisa's own
    blocks = sheet["data"]["blocks"]
    assert blocks[0]["title"] == f"Scelta: {PONTE}" and blocks[1]["pins"][0]["name"] == PONTE
    assert blocks[2]["rows"][0]["name"] == PONTE and blocks[2]["rows"][0]["rating"] == "4.5 (820)"
    assert blocks[3]["rows"][0][0] == PONTE and blocks[3]["rows"][0][2] == "4.5 (820)"
    assert sheet["data"]["excluded"][0]["name"] == ANSA


def test_the_history_shows_the_maps_link_when_google_cannot_be_read(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    world = ResearchWorld()
    turn = _a_turn_that_showed_them(db, secrets_key, world)
    world.fail["google.details"] = (503, {"error": {"code": 503, "message": "unavailable"}})
    world.always.add("google.details")
    shown = _read_back(db, secrets_key, world, turn)
    text = json.dumps(shown, ensure_ascii=False)
    for needle in GOOGLE:
        assert needle not in text, needle
    _, places, compare, sheet = shown
    [item] = places["data"]["places"]
    assert set(item) == set(turn["sent"][1]["data"]["places"][0])  # the same shape as sent
    assert item["name"] and item["rating"] is None and item["open_now"] is None and item["lat"] is None
    link = "&query_place_id=ChIJpontenaviglio01"
    maps = "https://www.google.com/maps/search/?api=1&query="
    assert any(s["url"].startswith(maps) and s["url"].endswith(link) for s in item["sources"])
    assert item["why"].endswith(": la terrazza sull'acqua, come piace a te.")  # pisa's own words stay
    assert all(r["name"] for r in compare["data"]["rows"])
    assert compare["data"]["rows"][0]["cells"][0]["status"] == "unknown"
    assert sheet["data"]["blocks"][2]["rows"][0].get("rating") is None


def test_0048_clears_what_a_0_1_17_server_kept_of_google(
    own_url: str,  # noqa: F811 (the fixture, imported)
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _migrate_with(own_url, _through("0047_signed_undo.sql"), monkeypatch)
    google, apple, osm = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with psycopg.connect(own_url, autocommit=True) as conn:
        for pid, name, address, apple_id, google_id, osm_id in (
            (google, PONTE, "Alzaia del Canale Finto 8, Milano", None, "ChIJpontenaviglio01", None),
            (apple, "Forno Esempio", "Via Esempio 1, Roma", "I1234", "ChIJfornoesempio01", None),
            (osm, "Fontana Esempio", "Piazza Esempio, Roma", None, None, "node/1"),
        ):
            conn.execute(
                "INSERT INTO places (id, name, category, address, lat, lon, coords_source, coords_at, "
                "apple_id, google_place_id, osm_id, created_at, updated_at) VALUES (%s, %s, 'restaurant', "
                "%s, 45.4, 9.1, 'google', %s, %s, %s, %s, %s, %s)",
                (pid, name, address, datetime.now(UTC), apple_id, google_id, osm_id, NOW, NOW),
            )
    # that step alone: 0051 later takes Apple's name out too (its own test)
    applied = _migrate_with(own_url, _through("0048_places_google_retention.sql"), monkeypatch)
    assert applied == ["0048_places_google_retention.sql"]
    with psycopg.connect(own_url, autocommit=True) as conn:
        rows = {
            r[0]: r[1:]
            for r in conn.execute("SELECT id, name, address, google_place_id, lat FROM places").fetchall()
        }
    assert rows[google] == (None, None, "ChIJpontenaviglio01", 45.4)  # the id and the coordinates
    # Apple's place keeps Apple's name; its address may be Google's (the first provider's): cleared
    assert rows[apple] == ("Forno Esempio", None, "ChIJfornoesempio01", 45.4)
    assert rows[osm] == ("Fontana Esempio", "Piazza Esempio, Roma", None, 45.4)  # no Google in it
