"""Google places reach a client's map only from contract 2.11 (E1 B2, A1's rule).

Build 77 (contract 2.10) draws the places frame's `lat`/`lon` on Apple's MapKit and shows Google's facts
with no "Google Maps" credit. So Google's coordinates and the places frame go only to a client whose contract
is 2.11 or later (`X-Pisa-Contract` on REST, the negotiated contract on `/v2/live`, a talk and an HTTP run).
An older client, or one that names none, gets a plain list credited "Google Maps", with no map and no
coordinates. Apple's and OpenStreetMap's places are unchanged for every client.
"""

import asyncio
import json
import uuid
from datetime import UTC, date, datetime
from typing import Any

import psycopg
import pytest

from pisa.brain.present_tools import Presenter
from pisa.domain import decisions
from pisa.domain.places import OSM_ATTRIBUTION
from tests.assistant_env import set_settings
from tests.places_fake import FakePlaces
from tests.research_world import ids
from tests.test_places import auth  # noqa: F401 (the fixture: every provider configured)
from tests.test_research_eval import Returns, research

GOOGLE = "Google Maps"
NOW = datetime(2026, 10, 20, 11, 0, tzinfo=UTC)  # the client fixture's clock


# --- the WebSocket frames: the presenter, with the phone's contract -----------------------------------------


class Phone:
    """A phone's screen (`present_tools.Device`) that speaks `contract` (None: it named none)."""

    def __init__(self, contract: str | None, kinds: frozenset[str] = frozenset({"places", "note", "sheet"})):
        self.contract = contract
        self.kinds = kinds
        self.blocks = frozenset({"findings", "map"})
        self.presents: list[dict[str, Any]] = []
        self.cards: list[tuple[str, str, list[str]]] = []

    async def present(self, message: dict[str, Any]) -> tuple[str, ...] | None:
        self.presents.append(message)
        return ("shown", "phone")

    async def focus(self, present_id: str, object_id: str, highlight: str | None) -> None:
        return None

    async def close(self, object_id: str) -> bool:
        return True

    async def card(self, kind: str, title: str, lines: list[str]) -> bool:
        self.cards.append((kind, title, lines))
        return True

    def sent(self) -> str:
        return json.dumps([self.presents, self.cards])


G1, G2 = "00000000-0000-4000-8000-0000000000a1", "00000000-0000-4000-8000-0000000000a2"
APPLE, OSM = "00000000-0000-4000-8000-0000000000b1", "00000000-0000-4000-8000-0000000000c1"
FACTS: dict[str, dict[str, Any]] = {
    G1: {"name": "Osteria Uno", "lat": 45.461, "lon": 9.181, "attribution": GOOGLE},
    G2: {"name": "Osteria Due", "lat": 45.462, "lon": 9.182, "attribution": GOOGLE},
    APPLE: {"name": "Bar Mela", "lat": 45.463, "lon": 9.183},
    OSM: {"name": "Farmacia Libera", "lat": 45.464, "lon": 9.184, "attribution": OSM_ATTRIBUTION},
}


def shown_place(pid: str) -> dict[str, Any]:
    f = FACTS[pid]
    return {"place_id": pid, "name": f["name"], "why": f"Perché {f['name']}", "checks": [], "distance_m": 300,
            "travel_min": 4, "open_now": True, "rating": 4.5, "sources": [], "lat": f["lat"],
            "lon": f["lon"]}  # fmt: skip


def places_data(*pids: str) -> dict[str, Any]:
    return {"title": "Tre posti", "request": "tre posti qui vicino", "places": [shown_place(p) for p in pids]}


def show(phone: Phone | None, kind: str, data: dict[str, Any], fallback: Any = None) -> Any:
    p = Presenter(device=phone, words="", lang="it-IT", today=date(2026, 10, 20), objects={},
                  facts=lambda: FACTS)  # fmt: skip
    p.cards.note = (lambda title, lines, k: phone.card(k, title, lines)) if phone is not None else None

    async def go() -> Any:
        with decisions.collecting():
            return await p.show("show_places", kind, f"{kind}:x", "", "take", data=data, fallback=fallback)

    return asyncio.run(go())


def test_a_google_place_to_a_2_11_client_is_the_places_frame_with_its_coordinates() -> None:
    phone = Phone("2.11")
    ack = show(phone, "places", places_data(G1, G2))
    assert ack.status == "shown"
    [sent] = phone.presents
    assert sent["object"]["kind"] == "places"
    coords = [(p["lat"], p["lon"]) for p in sent["object"]["data"]["places"]]
    assert coords == [(45.461, 9.181), (45.462, 9.182)]


@pytest.mark.parametrize("contract", ["2.10", None, "2.9"])
def test_a_google_place_to_an_older_client_is_a_plain_list_credited_google_maps(contract: str | None) -> None:
    phone = Phone(contract)
    ack = show(phone, "places", places_data(G1, G2))
    assert ack.status == "shown"
    [sent] = phone.presents
    obj = sent["object"]
    assert obj["kind"] == "note"  # no map: the places frame never goes
    assert obj["data"]["lines"][-1] == GOOGLE  # Google's credit, exactly
    assert "Osteria Uno" in obj["data"]["lines"][0] and "Osteria Due" in obj["data"]["lines"][1]
    assert '"lat"' not in phone.sent() and '"lon"' not in phone.sent()
    assert "45.460" not in phone.sent()


def test_a_card_with_one_google_place_among_others_is_a_plain_list_for_an_older_client() -> None:
    phone = Phone("2.10")
    show(phone, "places", places_data(APPLE, G1))
    [sent] = phone.presents
    assert sent["object"]["kind"] == "note" and sent["object"]["data"]["lines"][-1] == GOOGLE
    assert "45.460" not in phone.sent()


@pytest.mark.parametrize("contract", ["2.10", None])
@pytest.mark.parametrize("pid", [APPLE, OSM])
def test_apple_and_osm_places_are_unchanged_for_an_older_client(contract: str | None, pid: str) -> None:
    phone = Phone(contract)
    data = places_data(pid)
    show(phone, "places", data)
    [sent] = phone.presents
    assert sent["object"]["kind"] == "places"
    assert sent["object"]["data"] == data  # as today, coordinates included


def test_an_app_without_present_gets_the_plain_list_card_not_the_places_card() -> None:
    phone = Phone("2.10", kinds=frozenset())
    places_cards: list[str] = []

    async def fallback() -> bool:  # today's places card (with coordinates): never for a Google place
        places_cards.append("places")
        return True

    ack = show(phone, "places", places_data(G1), fallback)
    assert ack.status == "shown" and places_cards == []
    [(kind, _, lines)] = phone.cards
    assert kind == "info" and lines[-1] == GOOGLE


def sheet(*pids: str) -> dict[str, Any]:
    rows = [{"id": f"r{n}", "kind": "place", "name": FACTS[p]["name"], "place_id": p, "lat": FACTS[p]["lat"],
             "lon": FACTS[p]["lon"]} for n, p in enumerate(pids, start=1)]  # fmt: skip
    pins = [{"id": r["id"], "name": r["name"], "lat": r["lat"], "lon": r["lon"]} for r in rows]
    return {"title": "Posti", "blocks": [{"type": "map", "pins": pins}, {"type": "findings", "rows": rows}]}


def test_the_research_sheet_with_a_google_row_is_the_credited_list_below_2_11() -> None:
    new = Phone("2.11")
    show(new, "sheet", sheet(G1, APPLE))
    assert "45.461" in new.sent() and new.presents[0]["object"]["kind"] == "sheet"  # as today
    for contract in ("2.10", None):
        old = Phone(contract)
        show(old, "sheet", sheet(G1, APPLE))
        obj = old.presents[0]["object"]
        assert obj["kind"] == "note" and obj["data"]["lines"][-1] == GOOGLE
        assert "Osteria Uno" in obj["data"]["lines"][0]
        assert "45.461" not in old.sent() and '"lat"' not in old.sent()
    plain = Phone("2.10")  # no Google row: the sheet as today, Apple's coordinates included
    show(plain, "sheet", sheet(APPLE))
    assert plain.presents[0]["object"]["kind"] == "sheet" and "45.463" in plain.sent()


def compare(*pids: str) -> dict[str, Any]:
    rows = [{"place_id": p, "name": FACTS[p]["name"], "cells": [{"value": "4,5", "status": "checked"}]}
            for p in pids]  # fmt: skip
    return {"title": "Confronto", "criteria": ["voto"], "rows": rows}


def test_a_compare_with_a_google_place_is_the_credited_list_below_2_11() -> None:
    new = Phone("2.11", kinds=frozenset({"compare", "note"}))
    show(new, "compare", compare(G1, APPLE))
    assert new.presents[0]["object"]["kind"] == "compare"  # as today
    for contract in ("2.10", None):
        old = Phone(contract, kinds=frozenset({"compare", "note"}))
        show(old, "compare", compare(G1, APPLE))
        obj = old.presents[0]["object"]
        assert obj["kind"] == "note" and obj["data"]["lines"][-1] == GOOGLE
        assert "Osteria Uno" in obj["data"]["lines"][0] and "Bar Mela" in obj["data"]["lines"][1]
    apple = Phone("2.10", kinds=frozenset({"compare", "note"}))
    show(apple, "compare", compare(APPLE, OSM))
    assert apple.presents[0]["object"]["kind"] == "compare"


# --- the same through a whole turn: show_places in the conversation -----------------------------------------


def _show(r: Returns) -> dict[str, Any]:
    found = ids([text for name, text in r if name == "map_search"][-1])[:2]
    return {"title": "Osterie sul Naviglio", "request": "due osterie sul naviglio",
            "places": [{"place_id": p, "why": "Cucina lombarda, vicina."} for p in found]}  # fmt: skip


def turn(db: psycopg.Connection, secrets_key: str, contract: str | None) -> Phone:
    phone = Phone(contract, kinds=frozenset({"places", "note", "sheet", "compare"}))
    steps = [("map_search", {"query": "osteria naviglio", "provider": "google"}), ("show_places", _show)]
    research(db, secrets_key, "Due osterie sul Naviglio?", steps, screen=phone)
    return phone


def test_a_turn_shows_google_places_on_a_map_to_a_2_11_client(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    phone = turn(db, secrets_key, "2.11")
    [sent] = [m for m in phone.presents if m["object"]["kind"] == "places"]
    assert all(p["lat"] is not None and p["lon"] is not None for p in sent["object"]["data"]["places"])


@pytest.mark.parametrize("contract", ["2.10", None])
def test_a_turn_shows_google_places_as_a_credited_list_to_an_older_client(db, secrets_key, contract) -> None:  # type: ignore[no-untyped-def]
    phone = turn(db, secrets_key, contract)
    assert [m["object"]["kind"] for m in phone.presents] == ["note"]
    assert phone.presents[0]["object"]["data"]["lines"][-1] == GOOGLE
    assert '"lat"' not in phone.sent() and '"lon"' not in phone.sent()


# --- every screen knows its client's contract ----------------------------------------------------------


def test_the_live_session_s_screen_speaks_the_negotiated_contract() -> None:
    from pisa.services.agui import LiveSession
    from pisa.services.devices import Device
    from pisa.services.session import DeviceSession
    from tests.live_app import FULL

    device_id = "00000000-0000-4000-8000-0000000000d1"
    device = Device(uuid.UUID(device_id), "iPhone", "ios", datetime(2026, 10, 20, tzinfo=UTC), None, None)
    for contract in ("2.10", "2.11"):
        negotiated = type(FULL)(FULL.catalogs, FULL.rings, FULL.mcp_apps, FULL.extensions, contract=contract)
        session = DeviceSession(object(), device, object(), LiveSession(device_id), negotiated)  # type: ignore[arg-type]
        assert session.screen.contract == contract


def test_an_http_run_speaks_the_contract_its_header_names() -> None:
    from starlette.requests import Request

    from pisa.api.runs import negotiated_for

    def request(headers: dict[str, str]) -> Request:
        raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        return Request({"type": "http", "headers": raw})

    assert negotiated_for(request({"X-Pisa-Contract": "2.11"})).contract == "2.11"
    assert negotiated_for(request({"X-Pisa-Contract": "2.10"})).contract == "2.10"
    assert negotiated_for(request({})).contract is None


def test_a_talk_s_screen_speaks_the_phone_s_live_contract() -> None:
    from pisa.services.talk import TalkScreen
    from pisa.services.talk_turns import TalkTurns

    class Live:
        def __init__(self, contract: str) -> None:
            self.screen = Phone(contract)
            self.negotiated = type("N", (), {"catalogs": [], "contract": contract})()

    class Sessions:
        def __init__(self, live: Any) -> None:
            self.live = live

        def session(self, device_id: uuid.UUID) -> Any:
            return self.live

    device = uuid.uuid4()
    for contract in ("2.10", "2.11"):
        opening = TalkTurns(object(), Sessions(Live(contract)), device, "it-IT").opening(None, "", None)  # type: ignore[arg-type]
        assert opening.contract == contract
    assert TalkTurns(object(), Sessions(None), device, "it-IT").opening(None, "", None).contract is None  # type: ignore[arg-type]
    screen = TalkScreen(object(), frozenset(), "it-IT", contract="2.10")  # type: ignore[arg-type]
    assert screen.contract == "2.10"


# --- REST: the place search, the nearby list and the place card --------------------------------------------


@pytest.fixture
def fake(http_handler: dict[str, object]) -> FakePlaces:
    fake = FakePlaces()
    http_handler["handler"] = fake
    return fake


def get(client: Any, auth: dict[str, str], path: str, contract: str | None, **params: Any) -> Any:  # noqa: F811
    headers = auth | ({"X-Pisa-Contract": contract} if contract is not None else {})
    response = client.get(path, headers=headers, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def mario(client: Any, auth: dict[str, str], db: psycopg.Connection, provider: str) -> str:  # noqa: F811
    set_settings(db, {"places": {"search": [provider, "apple" if provider == "google" else "google"]}})
    found = get(client, auth, "/v1/places/search", "2.11", q="Trattoria da Mario")["results"][0]
    return str(found["id"])


def test_rest_google_to_2_11_has_coordinates_and_credit(client, auth, db, fake) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    set_settings(db, {"places": {"search": ["google", "apple"]}})
    [found] = get(client, auth, "/v1/places/search", "2.11", q="Trattoria da Mario", limit=1)["results"]
    assert found["lat"] is not None and found["lon"] is not None and found["attribution"] == GOOGLE
    card = get(client, auth, f"/v1/places/{found['id']}", "2.11")
    assert card["lat"] is not None and card["attribution"] == GOOGLE


@pytest.mark.parametrize("contract", ["2.10", None])
def test_rest_google_to_older_has_no_coordinates(client, auth, db, fake, contract) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    set_settings(db, {"places": {"search": ["google", "apple"]}})
    [found] = get(client, auth, "/v1/places/search", contract, q="Trattoria da Mario", limit=1)["results"]
    assert (found["lat"], found["lon"], found["attribution"]) == (None, None, GOOGLE)
    card = get(client, auth, f"/v1/places/{found['id']}", contract)
    assert (card["lat"], card["lon"], card["attribution"]) == (None, None, GOOGLE)
    assert "ll=" not in card["links"]["apple_maps"]  # no coordinates in a link either


def add_place(
    db: psycopg.Connection,
    name: str,
    lat: float,
    google_place_id: str | None = None,
    apple_id: str | None = None,
    osm_id: str | None = None,
) -> str:
    place = uuid.uuid4()
    source = "google" if google_place_id else "osm" if osm_id else "apple"
    db.execute(
        "INSERT INTO places (id, name, lat, lon, coords_source, coords_at, google_place_id, apple_id, "
        "osm_id, created_at, updated_at) VALUES (%s, %s, %s, 9.19, %s, %s, %s, %s, %s, %s, %s)",
        (place, name, lat, source, NOW, google_place_id, apple_id, osm_id, NOW, NOW),
    )
    return str(place)


@pytest.mark.parametrize("contract", ["2.10", None, "2.11"])
def test_rest_nearby_gates_google_coordinates(client, auth, db, fake, contract) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    google = add_place(db, "Posto Google", 45.461, google_place_id="ChIJnearby000001")
    apple = add_place(db, "Posto Apple", 45.462, apple_id="I0000000000APPLE")
    osm = add_place(db, "Posto OSM", 45.465, osm_id="node/12345")
    found = get(client, auth, "/v1/places/search", contract, near="45.46,9.19")["results"]
    results = {r["id"]: r for r in found}
    if contract == "2.11":
        assert results[google]["lat"] == 45.461
    else:
        assert (results[google]["lat"], results[google]["lon"]) == (None, None)
    assert results[google]["attribution"] == GOOGLE
    assert results[apple]["lat"] == 45.462 and results[apple].get("attribution") is None
    assert results[osm]["lat"] == 45.465  # as today


@pytest.mark.parametrize("contract", ["2.10", None])
def test_rest_apple_and_osm_are_unchanged(client, auth, db, fake, contract) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    apple = mario(client, auth, db, "apple")
    [found] = get(client, auth, "/v1/places/search", contract, q="Trattoria da Mario", limit=1)["results"]
    assert found["id"] == apple and found["lat"] is not None and found["attribution"] is None
    card = get(client, auth, f"/v1/places/{apple}", contract)
    assert card["lat"] is not None and card["attribution"] is None
    osm = add_place(db, "Farmacia Libera", 45.465, osm_id="node/12346")
    card = get(client, auth, f"/v1/places/{osm}", contract, reviews="false")
    assert card["lat"] == 45.465 and card["attribution"] == OSM_ATTRIBUTION


# --- the credit goes with any Google fact (A1, E1 B2 follow-up) -----------------------------------------

MIXED = "00000000-0000-4000-8000-0000000000e1"  # found by OpenStreetMap, with Google's details
MIXED_CREDIT = f"{OSM_ATTRIBUTION} · {GOOGLE}"


def test_an_osm_place_with_google_details_is_credited_google_maps(client, auth, db, fake) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    set_settings(db, {"places": {"details": ["google"]}})
    mixed = add_place(
        db, "Farmacia Mista", 45.466, google_place_id="ChIJmarioTrattoria0001", osm_id="node/777"
    )
    card = get(client, auth, f"/v1/places/{mixed}", "2.11", reviews="false")
    assert card["sources"]["details"] == "google" and card["rating"] is not None  # a Google fact is on it
    assert card["attribution"] == MIXED_CREDIT  # both credits, Google's among them
    old = get(client, auth, f"/v1/places/{mixed}", "2.10", reviews="false")
    assert old["attribution"] == MIXED_CREDIT


def test_the_frame_of_a_place_with_a_google_fact_carries_google_maps() -> None:
    from pisa.brain.research_tools import credits_of

    sources = credits_of(MIXED_CREDIT, [])
    assert [s["title"] for s in sources] == [OSM_ATTRIBUTION, GOOGLE]
    assert credits_of(OSM_ATTRIBUTION, []) == sources[:1] and credits_of(None, []) == []
