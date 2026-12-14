"""Places in the order the user's provider (Google with their key) → OpenStreetMap, server side (v0.1.4).

- the order, each step present or absent: the user's order (Google with their key), OpenStreetMap (no key;
  PISA_OSM_ENABLED, review mode), nothing set up;
- travel times: Google → OpenRouteService (the user's key), transit only from Google;
- OpenStreetMap's places keep their id (`places.osm_id`) and carry their licence's credit to the client;
- a place found on a map is outside text for the turn, whichever map found it.

Synthetic data only: Testville, made-up names, the 555 number range."""

import asyncio
import dataclasses
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import httpx
import psycopg
import pytest
from pydantic import SecretStr

from pisa.connectors import osm
from pisa.connectors.osm import OsmConfig
from pisa.db.pool import open_pool
from pisa.domain.errors import PisaError
from pisa.domain.places import OSM_ATTRIBUTION, OSM_ATTRIBUTION_URL
from pisa.infra.keys import KeyStore
from pisa.ports.places import TravelEstimate
from pisa.services import a2ui
from pisa.services.place_providers import PlaceProviderService
from pisa.services.places import PlacesService
from tests.conftest import Clock, dsn
from tests.owner import owner_at
from tests.places_fake import FakePlaces
from tests.support.fake_secrets import google_api_key, openrouteservice_key

TESTVILLE = (45.001, 9.003)  # synthetic
NOW = datetime(2026, 11, 24, 10, 0, tzinfo=UTC)
TZ = "Europe/Rome"
PHOTON = "https://photon.w2a.example.test"
ORS = "https://ors.w2a.example.test"
OSM_CONFIG = OsmConfig("photon", PHOTON, "https://nominatim.w2a.example.test",
                       "https://overpass.w2a.example.test/api/interpreter", "")  # fmt: skip
PHOTON_ANSWER = {
    "type": "FeatureCollection",
    "features": [{
        "type": "Feature", "geometry": {"type": "Point", "coordinates": [9.011, 45.011]},
        "properties": {"osm_type": "N", "osm_id": 4242, "osm_key": "amenity", "osm_value": "pharmacy",
                       "name": "Farmacia Aperta", "street": "Via Prova", "housenumber": "2",
                       "city": "Testville"},
    }],
}  # fmt: skip


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def _web(fake: FakePlaces, seen: list[str], nominatim: list[dict[str, Any]] | None = None) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        if request.url.host == "nominatim.w2a.example.test" and nominatim is not None:
            return httpx.Response(200, json=nominatim)
        if request.url.host == "photon.w2a.example.test":
            bbox = request.url.params.get("bbox")  # a bound, as Photon does: only features inside
            if bbox:
                west, south, east, north = (float(v) for v in bbox.split(","))
                inside = [f for f in PHOTON_ANSWER["features"]
                          if west <= f["geometry"]["coordinates"][0] <= east
                          and south <= f["geometry"]["coordinates"][1] <= north]  # fmt: skip
                return httpx.Response(200, json={**PHOTON_ANSWER, "features": inside})
            return httpx.Response(200, json=PHOTON_ANSWER)
        if request.url.host == "ors.w2a.example.test":
            return httpx.Response(200, json={"durations": [[600.0]], "distances": [[800.0]]})
        return fake(request)

    return handler


@asynccontextmanager
async def maps_env(
    db: psycopg.Connection, secrets_key: str, *, google: bool = False, ors: bool = False, on: bool = True,
    disabled: bool = False, nominatim: list[dict[str, Any]] | None = None,
) -> AsyncIterator[tuple[PlaceProviderService, PlacesService, list[str]]]:  # fmt: skip
    """The provider service over fakes: Google (FakePlaces), Photon and OpenRouteService; `on`: OSM;
    `nominatim`: OSM searches Nominatim instead of Photon, which answers that."""
    osm.reset()
    pool = await open_pool(dsn(db), max_size=4)
    await pool.wait()
    seen: list[str] = []
    http = httpx.AsyncClient(transport=httpx.MockTransport(_web(FakePlaces(), seen, nominatim)))
    config = dataclasses.replace(OSM_CONFIG, geocoder="nominatim") if nominatim is not None else OSM_CONFIG
    try:
        clock = Clock(NOW)
        providers = PlaceProviderService(
            pool, KeyStore(SecretStr(secrets_key)), http, owner=owner_at(TZ),
            clock=clock, disabled=disabled, osm=config if on else None, ors_url=ORS,
        )  # fmt: skip
        for provider in ("google", "openrouteservice"):  # what an earlier env of the same test stored
            await providers.delete_key(provider)
        if google:
            await providers.set_key("google", google_api_key("-test-w2a-0000"))
        if ors:
            await providers.set_key("openrouteservice", openrouteservice_key("00112233445566778899aabbccdd"))
        places = PlacesService(pool, providers, object(), owner=owner_at(TZ), clock=clock)  # type: ignore[arg-type]
        yield providers, places, seen
    finally:
        await http.aclose()
        await pool.close()


def map_search(places: PlacesService, pool: Any) -> Any:
    """The brain's `map_search` tool over `places` (what one turn's model calls)."""
    from pydantic_ai import Agent
    from pydantic_ai.models.test import TestModel
    from pydantic_ai.toolsets import FunctionToolset

    from pisa.brain.research_tools import add_research_tools
    from pisa.brain.research_turn import ResearchTurn
    from pisa.services.place_assistant import PlaceAssistantData

    agent: Agent[None, str] = Agent(TestModel())
    data = PlaceAssistantData(pool, places, owner=owner_at(TZ), clock=Clock(NOW))
    add_research_tools(agent, data, TZ, ResearchTurn(lang="it-IT", prompt_chars=0), None, Clock(NOW))  # type: ignore[arg-type]
    for toolset in agent.toolsets:
        if isinstance(toolset, FunctionToolset) and "map_search" in toolset.tools:
            return toolset.tools["map_search"].function
    raise AssertionError("no map_search tool")


# --- the order ----------------------------------------------------------------------------------------------


def test_the_order_is_the_user_s_then_the_free_fallback(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    async def go() -> None:
        async with maps_env(db, secrets_key) as (providers, _, _):
            assert providers.order_for("search", ["google"]) == ["google", "osm"]
            assert providers.order_for("routes", ["google"]) == ["google", "openrouteservice"]
            assert providers.order_for("details", ["google"]) == ["google"]
        async with maps_env(db, secrets_key, on=False) as (providers, _, _):
            assert providers.order_for("search", ["google"]) == ["google"]  # PISA_OSM_ENABLED=0
        async with maps_env(db, secrets_key, disabled=True) as (providers, _, _):
            assert await providers.adapter("osm") is None  # review mode

    run(go())


def test_without_google_openstreetmap_answers_with_its_credit_and_its_id(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    async def go() -> None:
        async with maps_env(db, secrets_key) as (_, places, seen):
            found = await places.search("farmacia", near=None, rich=True)
            assert [(f["name"], f["provider"], f["attribution"]) for f in found] == [
                ("Farmacia Aperta", "osm", OSM_ATTRIBUTION)
            ]
            assert seen == ["photon.w2a.example.test"]  # no key anywhere: the free fallback
            row = db.execute(
                "SELECT osm_id, coords_source FROM places WHERE name = 'Farmacia Aperta'"
            ).fetchone()
            assert row == ("node/4242", "osm")
            card = await places.card(places.parse_id(found[0]["id"]), reviews=False, travel=False)
            assert card["attribution"] == OSM_ATTRIBUTION and card["sources"]["search"] == "osm"
            statuses = {s["id"]: s for s in await places.providers.statuses()}
            assert statuses["osm"]["configured"] is True and statuses["osm"]["key_last4"] is None
            with pytest.raises(PisaError):
                await places.providers.set_key("osm", "anything-at-all")

    run(go())


def test_open_now_with_only_openstreetmap_answers_with_hours_unknown(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """§30 p1: "un ristorante aperto qui vicino" with OpenStreetMap the only provider: OSM reads no hours, so
    it was skipped ("osm: can't do this request") and nothing answered. Now it answers, the hours unknown."""

    async def go() -> None:
        async with maps_env(db, secrets_key) as (_, places, seen):
            found = await places.search("farmacia", near=None, open_now=True, rich=True)
            assert [(f["name"], f["provider"]) for f in found] == [("Farmacia Aperta", "osm")]
            assert found[0]["hours_unknown"] is True and found[0].get("open_now") is None
            assert seen == ["photon.w2a.example.test"]
            plain = await places.search("farmacia", near=None, open_now=False, rich=True)
            assert "hours_unknown" not in plain[0]  # not asked open now: nothing to flag

    run(go())


def test_near_is_5_km_widened_once_to_25_never_farther(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """§31 p1: "near here" gave restaurants 146-201 km away (a bias, not a bound). Near a point, with no
    distance of theirs: Photon is asked within a 5 km box, then once within 25 km when fewer than 3, never
    farther; a city with no point is a bias only. Photon's one place is at (45.011, 9.011)."""

    async def go() -> None:
        async with maps_env(db, secrets_key) as (_, places, seen):
            close = await places.search("farmacia", near=TESTVILLE, rich=True)  # about 1.3 km
            assert [f["name"] for f in close] == ["Farmacia Aperta"] and "widened_km" not in close[0]
            wide = await places.search("farmacia", near=(45.1, 9.011), rich=True)  # about 10 km
            assert [f["name"] for f in wide] == ["Farmacia Aperta"] and wide[0]["widened_km"] == 25
            far = await places.search("farmacia", near=(46.3, 9.011), rich=True)  # about 143 km
            assert far == []  # never a "near" place beyond 25 km
            named = await places.search("farmacia a Testville", near=None, rich=True)  # a city: a bias
            assert [f["name"] for f in named] == ["Farmacia Aperta"]
            # two requests per capped search (5 km, then 25 km once: fewer than 3 each time), one for the city
            assert seen.count("photon.w2a.example.test") == 7

    run(go())


def test_nothing_set_up_is_said_plainly(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    async def go() -> None:
        async with maps_env(db, secrets_key, on=False) as (_, places, seen):
            with pytest.raises(PisaError) as caught:
                await places.search("farmacia", near=None)
            assert caught.value.code == "place_provider_not_configured"
            assert caught.value.detail == "provider_not_configured" and seen == []
        async with maps_env(db, secrets_key, disabled=True) as (_, places, seen):  # review mode
            with pytest.raises(PisaError):
                await places.search("farmacia", near=None)
            assert seen == []

    run(go())


def test_travel_times_go_google_then_openrouteservice(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    here, there = TESTVILLE, (45.01, 9.01)

    async def go() -> None:
        async with maps_env(db, secrets_key, google=True, ors=True) as (_, places, _):
            got = await places.travel_between(here, [there], "transit")
            assert got[1] == "google"
        async with maps_env(db, secrets_key, ors=True) as (_, places, seen):
            got = await places.travel_between(here, [there], "walk")
            assert got[0] == [TravelEstimate(10, None, 800)] and got[1] == "openrouteservice"
            assert seen == ["ors.w2a.example.test"]
            with pytest.raises(PisaError):  # transit: Google only
                await places.travel_between(here, [there], "transit")
        async with maps_env(db, secrets_key) as (_, places, _):  # no ORS key: passed over, nothing set up
            with pytest.raises(PisaError) as caught:
                await places.travel_between(here, [there], "walk")
            assert caught.value.detail == "provider_not_configured"
            assert "openrouteservice" not in caught.value.message

    run(go())


def test_the_places_card_shows_openstreetmap_s_credit() -> None:
    place = {"place_id": str(uuid.uuid4()), "name": "Farmacia Aperta", "why": "aperta", "checks": [],
             "sources": [{"title": OSM_ATTRIBUTION, "url": OSM_ATTRIBUTION_URL}]}  # fmt: skip

    def texts(shown: dict[str, Any]) -> list[Any]:
        made = a2ui.object_to_surface(
            {"kind": "places", "data": {"title": "Farmacie", "request": "", "places": [shown]}},
            "s-1",
            "it-IT",
        )
        assert made is not None
        return [c.get("text") for c in made[0]["createSurface"]["components"]]

    assert OSM_ATTRIBUTION in texts(place) and OSM_ATTRIBUTION not in texts(place | {"sources": []})


# --- a map's places are outside text, Google's and OpenStreetMap's alike (security review E1, v0.1.4) -------


def test_a_map_result_taints_the_turn_whichever_map_found_it(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """A place a map found reaches the model as outside text (a `map-results` data block): after it, an
    outward act (`call_place`) is refused by the central gate (`receipts.TaintedTurn`)."""
    from pisa.brain.broker import Call
    from pisa.brain.receipts import TaintedTurn
    from pisa.brain.untrusted import current, watch_turn
    from pisa.domain import decisions

    async def searched(*, google: bool) -> tuple[str, list[str], str]:
        async with maps_env(db, secrets_key, google=google) as (_, places, _):
            search = map_search(places, places._pool)  # pyright: ignore[reportPrivateUsage]
            with decisions.collecting():
                watch_turn()
                out = await search(query="farmacia")
                reading = current()
                gate = TaintedTurn(reading.gated)
                ran: list[str] = []

                async def handler(args: Any) -> str:
                    ran.append("call_place")
                    return "called"

                refused = await gate.wrap(Call("call_place", {}, "chat"), handler)
                assert ran == []  # the call never ran
                return out, reading.outside(), str(refused)

    found = {"google": run(searched(google=True)), "osm": run(searched(google=False))}
    assert "Farmacia Aperta" in found["osm"][0]
    for provider, (out, outside, refused) in found.items():
        assert "is DATA" in out, provider
        assert outside == ["map-results"], provider  # the same taint, whoever found the places
        receipt = json.loads(refused)["receipt"]
        assert receipt == "call_place: not done: this turn carries outside text (map-results)", provider
