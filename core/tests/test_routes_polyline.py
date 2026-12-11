"""Legs from Routes API computeRoutes: minutes, distance and the polyline, from Google and never the model.
Walking and transit go one leg per call. Offered through PlacesService only (no tool). A fake transport: no
network."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from pisa.connectors.google_maps import GoogleMaps
from pisa.domain.errors import PisaError
from pisa.ports.places import Leg, PlaceProviderError, Usage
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
