"""A space's route legs, filled by code from Google's Routes API (computeRoutes), never by the model.

A leg is `{from, to, mode, minutes, distance_m, polyline}`, `from` and `to` being Google place ids. Whatever
the model put in `minutes`, `distance_m` and `polyline` is dropped: they come from Google or stay empty.

- Transit, driving and cycling: one leg a call.
- Walking: legs that join (one's `to` is the next one's `from`) go as one walk with waypoints, one call with
  at most 10 intermediates; a lone walking leg is one call of its own.
- The coordinates are used for the call only: no leg carries them, nothing here is stored.
- A failure leaves the leg's three fields empty with a `code`; nothing is made up.
- Google is called only while it is his provider for routes (`PlaceProviderService.google_key`); otherwise
  every leg is `route_provider_off` and no call is made.
"""

from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from typing import Any

import httpx

from pisa.connectors.google_maps import KEY_REJECTED, TRAVEL_MODE, WALK_INTERMEDIATES_MAX, GoogleMaps
from pisa.domain.errors import PisaError
from pisa.domain.places import Mode
from pisa.logging import get_logger
from pisa.ports.places import Coord, Leg, Meter, PlaceProviderError, Usage

_log = get_logger(__name__)

FIELDS = ("minutes", "distance_m", "polyline")
NO_COORDS = "route_no_coords"  # a place of the leg has no coordinates at hand
MODE_UNKNOWN = "route_mode_unknown"
NOT_FOUND = "route_not_found"  # Google has no such route
KEY_REFUSED = "route_key_refused"  # Google refused the server key (restricted, or not valid)
QUOTA = "route_quota"  # Google's quota, or the owner's monthly cap (then no call is made)
FAILED = "route_failed"
PROVIDER_OFF = "route_provider_off"  # Google isn't the provider his routes order would use: no call
# (provider, what the call bills) → a hold under the monthly cap that yields the meter recording the call
# (`PlaceProviderService.held`); it raises `places_cap_reached` past the cap.
CapHold = Callable[[str, Usage], AbstractAsyncContextManager[Meter]]


def _code(err: PlaceProviderError) -> str:
    if err.quota:
        return QUOTA
    if err.status == 403 or err.message.startswith(KEY_REJECTED):  # a 403 is a key not allowed this API
        return KEY_REFUSED
    return FAILED


def _filled(leg: Mapping[str, Any], found: Leg | None, code: str | None = None) -> dict[str, Any]:
    out = {k: v for k, v in leg.items() if k not in (*FIELDS, "code")}
    if found is None:
        return {**out, "minutes": None, "distance_m": None, "polyline": None, "code": code or NOT_FOUND}
    return {**out, "minutes": found.minutes, "distance_m": found.distance_m, "polyline": found.polyline}


def provider_off(legs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The legs with their three fields empty and `route_provider_off`: Google isn't his routes provider."""
    return [_filled(leg, None, PROVIDER_OFF) for leg in legs]


class _Forward:
    """The connector's meter: forwards each call to the meter of the hold it runs under."""

    def __init__(self) -> None:
        self.to: Meter | None = None

    async def __call__(self, usage: Usage, ok: bool) -> None:
        if self.to is not None:
            await self.to(usage, ok)


async def fill_legs(
    legs: list[dict[str, Any]],
    coords: Mapping[str, Coord],
    *,
    http: httpx.AsyncClient,
    key: str,
    meter: CapHold,
) -> list[dict[str, Any]]:
    """`legs` with their minutes, distance and polyline from Google, in order; `coords` maps a place id to
    its coordinates, for the calls only. A leg Google can't give is returned empty with its `code`. Each
    call is held under the monthly cap first and recorded by `meter`: past the cap it is not made."""
    forward = _Forward()
    google = GoogleMaps(http, key, forward)

    async def held[T](mode: Mode, call: Callable[[], Awaitable[T]]) -> tuple[T | None, str | None]:
        """(the call's answer, None) or (None, the code of why there is none)."""
        try:
            async with meter("google", google.usage_for_route(mode)) as record:
                forward.to = record
                return await call(), None
        except PisaError as err:  # the monthly cap or the hard limit: no call was made
            return None, QUOTA if err.code == "places_cap_reached" else FAILED
        except PlaceProviderError as err:
            return None, _code(err)
        finally:
            forward.to = None

    out: list[dict[str, Any] | None] = [None] * len(legs)
    walks: list[list[int]] = []  # runs of joined walking legs
    for i, leg in enumerate(legs):
        mode = leg.get("mode")
        a, b = coords.get(str(leg.get("from"))), coords.get(str(leg.get("to")))
        if mode not in TRAVEL_MODE:
            out[i] = _filled(leg, None, MODE_UNKNOWN)
        elif a is None or b is None:
            out[i] = _filled(leg, None, NO_COORDS)
        elif mode == "walk":
            run = walks[-1] if walks else None
            if run and run[-1] == i - 1 and legs[i - 1].get("to") == leg.get("from"):
                if len(run) <= WALK_INTERMEDIATES_MAX:
                    run.append(i)
                    continue
            walks.append([i])
        else:
            found, code = await held(mode, lambda a=a, b=b, mode=mode: google.route(a, b, mode, None))
            out[i] = _filled(leg, found, code)
    for run in walks:
        stops = [coords[str(legs[run[0]]["from"])], *(coords[str(legs[j]["to"])] for j in run)]
        if len(run) == 1:
            one, code = await held("walk", lambda stops=stops: google.route(stops[0], stops[1], "walk", None))
            walked = [one] if one is not None else None
        else:
            walked, code = await held("walk", lambda stops=stops: google.walk_legs(stops))
        for n, j in enumerate(run):
            out[j] = _filled(legs[j], walked[n] if walked else None, code)
    filled = [leg for leg in out if leg is not None]
    failed = [leg["code"] for leg in filled if "code" in leg]
    if failed:
        _log.info("space_legs_unfilled", count=len(failed), codes=sorted(set(failed)))
    return filled
