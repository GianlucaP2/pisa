"""Google's field tiers (D-183): each call asks the mask of its own SKU, and nothing more.

- map_search (Text Search): the Pro mask. No rating, price, open now or attributes: the model asks
  `place_details` for those.
- place_details and the card without reviews: Details Enterprise.
- the sheet he opens (with reviews): Details Enterprise + Atmosphere, and only then.
- a photo: asked one at a time, when the app wants it (a photos-only Details call, then getMedia); no photo
name
  is kept after the request.
- legs: computeRoutes with its own three fields; a walk with waypoints asks the same three of each leg.

The masks below are written out in full on purpose: a change to any of them fails here, and the person who
changes one names the new SKU in this file.
"""

import asyncio
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import psycopg

from pisa.connectors import google_maps
from pisa.connectors.google_maps import GoogleMaps
from pisa.ports.places import Usage
from tests.places_env import PlaceEnv, place_calls, run_places
from tests.places_fake import FakePlaces
from tests.research_world import ResearchWorld

NOW = datetime(2026, 10, 20, 11, 0, tzinfo=UTC)

SEARCH_PRO = "places.id,places.displayName,places.formattedAddress,places.location,places.primaryType"
FIND = "places.id,places.location"
IDS_ONLY = "places.id"
DETAILS_ENTERPRISE = (
    "id,displayName,formattedAddress,location,primaryType,googleMapsUri,nationalPhoneNumber,"
    "internationalPhoneNumber,websiteUri,regularOpeningHours,currentOpeningHours,rating,userRatingCount,priceLevel"
)
DETAILS_ENTERPRISE_ATMOSPHERE = (
    DETAILS_ENTERPRISE + ",reviews,editorialSummary,photos,reviewSummary,generativeSummary,"
    "outdoorSeating,servesCoffee,servesBreakfast,servesBrunch,servesLunch,servesDinner,"
    "servesVegetarianFood,servesDessert,servesBeer,servesWine,servesCocktails,liveMusic,goodForGroups,"
    "goodForChildren,allowsDogs,reservable,takeout,dineIn,delivery"
)
PHOTOS_ONLY = "photos"
COMPUTE_ROUTES = "routes.duration,routes.distanceMeters,routes.polyline.encodedPolyline"
WALK_LEGS = "routes.legs.duration,routes.legs.distanceMeters,routes.legs.polyline.encodedPolyline"
MATRIX = "originIndex,destinationIndex,status,condition,distanceMeters,duration,staticDuration"

MILAN = (45.465, 9.092)
MARIO = (45.466, 9.094)


class Meter:
    def __init__(self) -> None:
        self.skus: list[str] = []

    async def __call__(self, usage: Usage, ok: bool) -> None:
        self.skus.append(usage.sku)


def test_every_connector_call_sends_the_mask_of_its_own_sku() -> None:
    fake = FakePlaces()
    meter = Meter()
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    client = GoogleMaps(http, "test-server-key", meter, clock=lambda: NOW)

    async def every_call() -> None:
        await client.test()
        await client.search("trattoria", near=MILAN, open_now=False, limit=5, lang="it-IT")
        await client.find_id("Trattoria da Mario", near=MARIO, lang="it-IT")
        await client.details("ChIJmarioTrattoria0001", reviews=False, lang="it-IT")
        await client.details("ChIJmarioTrattoria0001", reviews=True, lang="it-IT")
        await client.photos("ChIJmarioTrattoria0001")
        await client.route(MILAN, MARIO, "walk", None)
        await client.walk_legs([MILAN, MARIO, MILAN])
        await client.travel(MILAN, [MARIO], "walk")

    asyncio.run(every_call())
    masks = [(route, req.headers["x-goog-fieldmask"]) for route, req in fake.requests]
    assert masks == [
        ("google.search", IDS_ONLY),
        ("google.search", SEARCH_PRO),
        ("google.search", FIND),
        ("google.details", DETAILS_ENTERPRISE),
        ("google.details", DETAILS_ENTERPRISE_ATMOSPHERE),
        ("google.details", PHOTOS_ONLY),
        ("google.routes", COMPUTE_ROUTES),
        ("google.routes", WALK_LEGS),
        ("google.matrix", MATRIX),
    ]
    assert meter.skus == [
        "google.text_search_ids",
        "google.text_search_pro",
        "google.text_search_pro",
        "google.place_details_enterprise",
        "google.place_details_enterprise_atmosphere",
        "google.place_details_pro",
        "google.compute_routes_essentials",
        "google.compute_routes_essentials",
        "google.route_matrix_essentials",
    ]


def test_a_photo_is_a_getmedia_call_with_no_mask() -> None:
    fake = FakePlaces()
    meter = Meter()
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    client = GoogleMaps(http, "test-server-key", meter)
    name = "places/ChIJpontenaviglio01/photos/ph1abcd"
    asyncio.run(client.photo_uri(name, max_width=800))
    [(route, request)] = fake.requests
    assert route == "google.media" and "x-goog-fieldmask" not in request.headers
    assert meter.skus == ["google.place_photo"]


def test_no_mask_is_left_that_nothing_names() -> None:
    """The connector's own constants are the ones above: a mask added without a test is caught here."""
    assert google_maps.SEARCH_MASK == SEARCH_PRO
    assert google_maps.FIND_MASK == FIND
    assert google_maps.IDS_MASK == IDS_ONLY
    assert google_maps.DETAILS_MASK == DETAILS_ENTERPRISE
    assert google_maps.DETAILS_REVIEWS_MASK == DETAILS_ENTERPRISE_ATMOSPHERE
    assert google_maps.PHOTOS_MASK == PHOTOS_ONLY
    assert google_maps.ROUTE_MASK == COMPUTE_ROUTES
    assert google_maps.MATRIX_MASK == MATRIX
    assert google_maps.LEGS_MASK == WALK_LEGS
    masks = {n for n in dir(google_maps) if n.endswith("_MASK")}
    assert masks == {
        "SEARCH_MASK", "FIND_MASK", "IDS_MASK", "DETAILS_MASK", "DETAILS_REVIEWS_MASK", "PHOTOS_MASK",
        "ROUTE_MASK", "MATRIX_MASK", "LEGS_MASK",
    }  # fmt: skip


def google_requests(world: ResearchWorld) -> list[str]:
    return [route for route, _ in world.requests if route.startswith("google")]


def on(db: psycopg.Connection, secrets_key: str, action: Any, world: ResearchWorld | None = None) -> Any:
    return run_places(db, secrets_key, world or ResearchWorld(), NOW, action, keys=("google",))


def test_map_search_asks_the_pro_mask_and_nothing_richer(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    world = ResearchWorld()

    async def go(env: PlaceEnv) -> list[dict[str, Any]]:
        return await env.assistant.map_search(
            "osteria naviglio", near=None, radius_m=None, open_now=False, provider="google"
        )

    found = on(db, secrets_key, go, world)
    assert found and google_requests(world) == ["google.search"]
    assert world.last("google.search").headers["x-goog-fieldmask"] == SEARCH_PRO
    assert [sku for _, sku, _, _ in place_calls(db)] == ["google.text_search_pro"]
    assert all(r.get("rating") is None and not r.get("attributes") for r in found)  # not asked, not known


def test_the_card_without_reviews_is_enterprise_and_the_sheet_is_atmosphere_only_when_opened(  # type: ignore[no-untyped-def]
    db, secrets_key
) -> None:
    world = ResearchWorld()

    async def go(env: PlaceEnv) -> None:
        [first] = await env.places.search("osteria naviglio", near=None, limit=1, provider="google")
        place = uuid.UUID(first["id"])
        await env.places.card(place, reviews=False, travel=False)
        assert google_requests(world) == ["google.search", "google.details"]
        assert world.last("google.details").headers["x-goog-fieldmask"] == DETAILS_ENTERPRISE
        await env.places.detail_sheet(place)  # he opens the place
        assert google_requests(world)[-1] == "google.details"
        assert world.last("google.details").headers["x-goog-fieldmask"] == DETAILS_ENTERPRISE_ATMOSPHERE

    on(db, secrets_key, go, world)
    assert [sku for _, sku, _, _ in place_calls(db)] == [
        "google.text_search_pro",
        "google.place_details_enterprise",
        "google.place_details_enterprise_atmosphere",
    ]
    assert "google.media" not in google_requests(world)  # opening the sheet fetches no photo


def test_photos_are_fetched_one_at_a_time_and_no_name_is_kept(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    world = ResearchWorld()

    async def go(env: PlaceEnv) -> tuple[uuid.UUID, dict[str, Any]]:
        [first] = await env.places.search("osteria naviglio", near=None, limit=1, provider="google")
        place = uuid.UUID(first["id"])
        sheet = await env.places.detail_sheet(place)
        assert sheet["attribution"] == "Google Maps" and sheet["place_id"] == "ChIJpontenaviglio01"
        assert sheet["rating"] == 4.5 and sheet["rating_count"] == 820
        assert sheet["google_maps_uri"] == "https://maps.google.com/?cid=ChIJpontenaviglio01"
        assert sheet["reservable"] is None  # Google didn't say
        assert [p["index"] for p in sheet["photos"]] == [0, 1, 2]  # attributions, no names
        assert "/photos/" not in json.dumps(sheet)
        before = len(world.requests)
        photo = await env.places.photo(place, 1, 800)
        assert [r for r, _ in world.requests[before:]] == ["google.details", "google.media"]
        assert world.requests[before][1].headers["x-goog-fieldmask"] == PHOTOS_ONLY
        again = await env.places.photo(place, 1, 800)  # the same URL, in its short life: not paid twice
        assert again["url"] == photo["url"] and len(world.requests) == before + 2
        await env.places.photo(place, 2, 800)  # another photo is another ask
        assert [r for r, _ in world.requests[before + 2 :]] == ["google.details", "google.media"]
        for attribute, value in vars(env.places).items():  # nothing in memory holds a photo name
            if attribute != "_photo_urls":  # (the URLs it holds are short-lived and say nothing of the name)
                assert "/photos/" not in repr(value), attribute
        assert all(isinstance(k[0], uuid.UUID) for k in env.places._photo_urls)
        return place, photo

    _place, photo = on(db, secrets_key, go, world)
    assert photo["url"].startswith("https://lh3.googleusercontent.com/")
    assert db.execute("SELECT count(*) FROM place_cache").fetchone() == (
        0,
    )  # no photo name outlives the request
    skus = [sku for _, sku, _, _ in place_calls(db)]
    assert skus.count("google.place_details_pro") == 2 and skus.count("google.place_photo") == 2
