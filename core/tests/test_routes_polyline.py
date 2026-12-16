"""Legs from Routes API computeRoutes: minutes, distance and the polyline, from Google and never the model.
Walking and transit go one leg per call. Offered through PlacesService only (no tool). A fake transport: no
network."""

import asyncio
import contextlib
import itertools
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from pisa.connectors.google_maps import GoogleMaps
from pisa.domain.errors import PisaError
from pisa.ports.places import Leg, PlaceProviderError, Usage
from pisa.ports.places import Meter as Record
from tests.places_env import PlaceEnv, place_calls, run_places
from tests.places_fake import ROUTE_POLYLINE, FakePlaces

NOW = datetime(2026, 10, 20, 11, 0, tzinfo=UTC)
DUOMO = (45.464, 9.192)
SFORZA = (45.471, 9.18)  # about 1.2 km away


class Meter:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bool]] = []

    async def __call__(self, usage: Usage, ok: bool) -> None:
        self.calls.append((usage.sku, ok))


def connector(fake: FakePlaces) -> tuple[GoogleMaps, Meter]:
    meter = Meter()
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    return GoogleMaps(http, "test-server-key", meter, clock=lambda: NOW), meter


def test_a_walking_leg_has_minutes_distance_and_the_polyline() -> None:
    fake = FakePlaces()
    google, meter = connector(fake)
    leg = asyncio.run(google.route(DUOMO, SFORZA, "walk", None))
    assert isinstance(leg, Leg)
    assert leg.polyline == ROUTE_POLYLINE
    assert leg.distance_m and 1_000 < leg.distance_m < 1_500
    assert leg.minutes == -(
        -round(leg.distance_m / 80 * 60) // 60
    )  # the fake walks 80 m a minute, rounded up
    [(route, request)] = fake.requests
    assert route == "google.routes"
    assert str(request.url) == "https://routes.googleapis.com/directions/v2:computeRoutes"
    assert (
        request.headers["x-goog-fieldmask"]
        == "routes.duration,routes.distanceMeters,routes.polyline.encodedPolyline"
    )
    assert request.headers["x-goog-api-key"] == "test-server-key"
    body = json.loads(request.content)
    assert body["travelMode"] == "WALK" and "intermediates" not in body and "routingPreference" not in body
    assert body["origin"]["location"]["latLng"] == {"latitude": DUOMO[0], "longitude": DUOMO[1]}
    assert body["destination"]["location"]["latLng"] == {"latitude": SFORZA[0], "longitude": SFORZA[1]}
    assert meter.calls == [("google.compute_routes_essentials", True)]


def test_transit_and_walking_are_one_leg_per_call_and_a_departure_is_sent_when_it_is_ahead() -> None:
    fake = FakePlaces()
    google, meter = connector(fake)
    later = NOW + timedelta(hours=2)

    async def legs() -> list[Leg | None]:
        return [
            await google.route(DUOMO, SFORZA, "transit", later),
            await google.route(SFORZA, DUOMO, "walk", NOW - timedelta(hours=1)),  # in the past: not sent
        ]

    first, second = asyncio.run(legs())
    assert first is not None and second is not None
    assert len(fake.requests) == 2  # two legs, two calls
    transit, walk = (json.loads(r.content) for _, r in fake.requests)
    assert transit["travelMode"] == "TRANSIT" and transit["departureTime"] == "2026-10-20T13:00:00Z"
    assert "routingPreference" not in transit  # not allowed with transit
    assert walk["travelMode"] == "WALK" and "departureTime" not in walk
    assert [sku for sku, _ in meter.calls] == ["google.compute_routes_essentials"] * 2


def test_driving_is_traffic_aware_and_billed_pro() -> None:
    fake = FakePlaces()
    google, meter = connector(fake)
    asyncio.run(google.route(DUOMO, SFORZA, "drive", NOW + timedelta(hours=1)))
    body = json.loads(fake.requests[0][1].content)
    assert body["travelMode"] == "DRIVE" and body["routingPreference"] == "TRAFFIC_AWARE"
    assert meter.calls == [("google.compute_routes_pro", True)]


def test_no_route_is_none_and_a_refusal_is_an_error() -> None:
    fake = FakePlaces()
    fake.no_route.add(SFORZA)
    google, _ = connector(fake)
    assert asyncio.run(google.route(DUOMO, SFORZA, "walk", None)) is None
    fake.fail["google.routes"] = (403, {"error": {"message": "API key not valid"}})
    with pytest.raises(PlaceProviderError):
        asyncio.run(google.route(DUOMO, DUOMO, "walk", None))


def test_places_service_gives_the_leg_through_the_provider_order(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    fake = FakePlaces()

    async def go(env: PlaceEnv) -> tuple[Leg, str]:
        return await env.places.route(DUOMO, SFORZA, "walk")

    leg, provider = run_places(db, secrets_key, fake, NOW, go, keys=("google",))
    assert provider == "google" and leg.polyline == ROUTE_POLYLINE and leg.minutes > 0
    assert [(p, sku) for p, sku, _, ok in place_calls(db) if ok] == [
        ("google", "google.compute_routes_essentials")
    ]


def test_places_service_says_when_there_is_no_route(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    fake = FakePlaces()
    fake.no_route.add(SFORZA)

    async def go(env: PlaceEnv) -> None:
        with pytest.raises(PisaError) as err:
            await env.places.route(DUOMO, SFORZA, "walk")
        assert err.value.code == "place_provider_error"

    run_places(db, secrets_key, fake, NOW, go, keys=("google",))


# --- a space's legs (services.space_routes.fill_legs) -------------------------------------------------------

BRERA = (45.472, 9.188)
CASTELLO = "ChIJcastello000001"
COORDS = {"ChIJduomo00000001": DUOMO, CASTELLO: SFORZA, "ChIJbrera00000001": BRERA}


def stops(n: int) -> dict[str, tuple[float, float]]:
    """`n` places a few hundred metres apart, east of the Duomo (offsets computed: 3 decimals in the file)."""
    return {f"ChIJstop{i:010d}": (DUOMO[0], round(DUOMO[1] + 0.004 * i, 3)) for i in range(n)}


class Held:
    """A stand-in for the providers' cap hold (`PlaceProviderService.held`): records what each call bills."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, bool]] = []

    @contextlib.asynccontextmanager
    async def __call__(self, provider: str, usage: Usage) -> AsyncIterator[Record]:
        async def record(billed: Usage, ok: bool) -> None:
            self.calls.append((provider, billed.sku, ok))

        yield record


def fill(
    legs: list[dict],  # type: ignore[type-arg]
    coords: dict[str, tuple[float, float]],
    fake: FakePlaces,
    held: Held | None = None,
) -> list[dict]:  # type: ignore[type-arg]
    from pisa.services.space_routes import fill_legs

    async def go() -> list[dict]:  # type: ignore[type-arg]
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as http:
            return await fill_legs(legs, coords, http=http, key="test-server-key", meter=held or Held())

    return asyncio.run(go())


def test_a_space_leg_is_filled_from_compute_routes_and_never_from_the_model() -> None:
    fake = FakePlaces()
    legs = [
        {"from": "ChIJduomo00000001", "to": CASTELLO, "mode": "transit",
         "minutes": 3, "distance_m": 10, "polyline": "made-up"},  # the model's numbers: thrown away
    ]  # fmt: skip
    [leg] = fill(legs, COORDS, fake)
    assert leg["polyline"] == ROUTE_POLYLINE and leg["minutes"] > 3 and 1_000 < leg["distance_m"] < 1_500
    assert leg["from"] == "ChIJduomo00000001" and leg["to"] == CASTELLO and "code" not in leg
    [(route, request)] = fake.requests
    assert route == "google.routes" and request.headers["x-goog-api-key"] == "test-server-key"
    assert json.loads(request.content)["travelMode"] == "TRANSIT"
    assert legs[0]["minutes"] == 3  # the caller's list is not changed in place


def test_transit_legs_go_one_per_call() -> None:
    fake = FakePlaces()
    legs = [
        {"from": "ChIJduomo00000001", "to": CASTELLO, "mode": "transit"},
        {"from": CASTELLO, "to": "ChIJbrera00000001", "mode": "transit"},
    ]
    filled = fill(legs, COORDS, fake)
    assert all(leg["polyline"] == ROUTE_POLYLINE for leg in filled)
    assert len(fake.requests) == 2
    assert all("intermediates" not in json.loads(r.content) for _, r in fake.requests)


def test_a_walk_with_waypoints_is_one_call_with_its_intermediates() -> None:
    fake = FakePlaces()
    places = stops(4)
    ids = list(places)
    legs = [{"from": a, "to": b, "mode": "walk"} for a, b in itertools.pairwise(ids)]
    filled = fill(legs, places, fake)
    [(route, request)] = fake.requests  # three walking legs, one call
    assert route == "google.routes"
    assert (
        request.headers["x-goog-fieldmask"]
        == "routes.legs.duration,routes.legs.distanceMeters,routes.legs.polyline.encodedPolyline"
    )
    body = json.loads(request.content)
    assert body["travelMode"] == "WALK" and len(body["intermediates"]) == 2
    assert [i["location"]["latLng"]["longitude"] for i in body["intermediates"]] == [
        places[ids[1]][1],
        places[ids[2]][1],
    ]
    assert [(leg["from"], leg["to"]) for leg in filled] == [(leg["from"], leg["to"]) for leg in legs]
    assert all(leg["polyline"] == ROUTE_POLYLINE and leg["minutes"] > 0 for leg in filled)
    assert all(200 < leg["distance_m"] < 400 for leg in filled)


def test_a_walk_has_at_most_ten_intermediates_a_call() -> None:
    fake = FakePlaces()
    places = stops(14)  # 13 walking legs: 11 in the first call (10 intermediates), 2 in the second
    ids = list(places)
    legs = [{"from": a, "to": b, "mode": "walk"} for a, b in itertools.pairwise(ids)]
    filled = fill(legs, places, fake)
    counts = [len(json.loads(r.content).get("intermediates", [])) for _, r in fake.requests]
    assert counts == [10, 1]
    assert all(leg["polyline"] == ROUTE_POLYLINE and "code" not in leg for leg in filled)


def test_walking_legs_that_do_not_join_are_separate_calls() -> None:
    fake = FakePlaces()
    legs = [
        {"from": "ChIJduomo00000001", "to": CASTELLO, "mode": "walk"},
        {"from": "ChIJbrera00000001", "to": "ChIJduomo00000001", "mode": "walk"},  # starts elsewhere
    ]
    fill(legs, COORDS, fake)
    assert len(fake.requests) == 2
    assert all("intermediates" not in json.loads(r.content) for _, r in fake.requests)


def test_a_failure_leaves_the_fields_empty_with_a_code() -> None:
    fake = FakePlaces()
    fake.no_route.add(SFORZA)
    legs = [
        {"from": "ChIJduomo00000001", "to": CASTELLO, "mode": "transit", "minutes": 7},
        {"from": "ChIJduomo00000001", "to": "ChIJunknown000001", "mode": "walk"},  # no coordinates
        {"from": "ChIJduomo00000001", "to": "ChIJbrera00000001", "mode": "boat"},
    ]
    filled = fill(legs, COORDS, fake)
    assert [leg["code"] for leg in filled] == ["route_not_found", "route_no_coords", "route_mode_unknown"]
    for leg in filled:
        assert leg["minutes"] is None and leg["distance_m"] is None and leg["polyline"] is None
    assert len(fake.requests) == 1  # only the leg that could be asked was


def test_a_refused_key_or_a_quota_is_a_code_and_the_key_is_never_in_the_leg() -> None:
    fake = FakePlaces()
    fake.fail["google.routes"] = (
        403,
        {"error": {"message": "API key not valid. Please pass a valid API key."}},
    )
    leg = {"from": "ChIJduomo00000001", "to": CASTELLO, "mode": "walk"}
    [refused] = fill([leg], COORDS, fake)
    assert refused["code"] == "route_key_refused" and refused["polyline"] is None
    assert "test-server-key" not in json.dumps(refused)
    fake.fail["google.routes"] = (429, {"error": {"message": "Quota exceeded"}})
    [quota] = fill([leg], COORDS, fake)
    assert quota["code"] == "route_quota"
    fake.fail["google.routes"] = (500, {"error": {"message": "Internal"}})
    [failed] = fill([leg], COORDS, fake)
    assert failed["code"] == "route_failed"


def test_a_failed_walk_with_waypoints_empties_each_of_its_legs() -> None:
    fake = FakePlaces()
    places = stops(3)
    ids = list(places)
    fake.no_route.add(places[ids[2]])
    legs = [{"from": a, "to": b, "mode": "walk"} for a, b in itertools.pairwise(ids)]
    filled = fill(legs, places, fake)
    assert [leg["code"] for leg in filled] == ["route_not_found"] * 2
    assert all(leg["minutes"] is None for leg in filled)


def test_the_coordinates_are_for_the_call_only() -> None:
    fake = FakePlaces()
    [leg] = fill([{"from": "ChIJduomo00000001", "to": CASTELLO, "mode": "walk"}], COORDS, fake)
    assert set(leg) == {"from", "to", "mode", "minutes", "distance_m", "polyline"}
    assert str(DUOMO[0]) not in json.dumps(leg) and str(SFORZA[1]) not in json.dumps(leg)


def test_every_leg_call_is_metered_by_its_sku() -> None:
    fake, held = FakePlaces(), Held()
    places = stops(3)
    ids = list(places)
    legs = [{"from": a, "to": b, "mode": "walk"} for a, b in itertools.pairwise(ids)]
    legs.append({"from": ids[-1], "to": ids[0], "mode": "transit"})
    fill(legs, places, fake, held)
    assert held.calls == [("google", "google.compute_routes_essentials", True)] * 2  # one walk, one transit


def test_the_calls_go_in_place_calls_and_count_against_the_cap(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    from pisa.services.space_routes import fill_legs

    fake = FakePlaces()

    async def go(env: PlaceEnv) -> list[dict]:  # type: ignore[type-arg]
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as http:
            legs = [{"from": "ChIJduomo00000001", "to": CASTELLO, "mode": "walk"}]
            return await fill_legs(legs, COORDS, http=http, key="test-server-key", meter=env.providers.held)

    [leg] = run_places(db, secrets_key, fake, NOW, go, keys=("google",))
    assert leg["polyline"] == ROUTE_POLYLINE
    assert place_calls(db) == [("google", "google.compute_routes_essentials", 1, True)]
    assert db.execute("SELECT count(*) FROM place_calls WHERE reserved").fetchone() == (0,)


def test_over_the_cap_a_leg_is_route_quota_and_no_call_is_made(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    from pisa.domain.place_prices import PRICES
    from pisa.services.space_routes import fill_legs
    from tests.assistant_env import set_settings

    set_settings(db, {"places": {"monthly_cap_eur": 0}})
    db.execute(  # the free computeRoutes allowance is used up this month
        "INSERT INTO place_calls (provider, sku, units, at, ok) VALUES ('google', "
        "'google.compute_routes_essentials', %s, %s, true)",
        (PRICES["google.compute_routes_essentials"].free_per_month, NOW),
    )
    fake = FakePlaces()

    async def go(env: PlaceEnv) -> list[dict]:  # type: ignore[type-arg]
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as http:
            legs = [
                {"from": "ChIJduomo00000001", "to": CASTELLO, "mode": "walk"},
                {"from": CASTELLO, "to": "ChIJbrera00000001", "mode": "walk"},
                {"from": "ChIJbrera00000001", "to": CASTELLO, "mode": "transit"},
            ]
            return await fill_legs(legs, COORDS, http=http, key="test-server-key", meter=env.providers.held)

    filled = run_places(db, secrets_key, fake, NOW, go, keys=("google",))
    assert [leg["code"] for leg in filled] == ["route_quota"] * 3
    assert all(leg["minutes"] is None and leg["polyline"] is None for leg in filled)
    assert fake.requests == []  # no HTTP call past the cap
    assert len(place_calls(db)) == 1  # only the allowance row put there above
