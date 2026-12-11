"""One adapter a provider: `search(query, centre, radius_m) -> list[Result]`. A provider that cannot run says
why in `skip_reason` and is never called."""

import httpx

from bench.places.cost import SKU, OverBudget
from bench.places.queries import Query
from bench.places.scoring import Result
from pisa.connectors import osm
from pisa.connectors.google_maps import PLACES, GoogleMaps, _place  # pyright: ignore[reportPrivateUsage]
from pisa.ports.places import Coord, ProviderPlace, Usage

# What the completeness score needs, and no more: hours, phone, website, photos, rating count (and the id, the
# name and the point, to match places). Phone, hours, website and the rating count are Enterprise fields, so
# the call is billed as Text Search Enterprise ($0.035). No reviews, editorial text or attributes (Atmosphere,
# $0.040), and no address.
GOOGLE_MASK = ",".join(
    f"places.{f}"
    for f in (
        "id", "displayName", "location", "regularOpeningHours", "nationalPhoneNumber",
        "internationalPhoneNumber", "websiteUri", "photos", "userRatingCount",
    )
)  # fmt: skip
PAGE_SIZE = 10
GOOGLE_MAX_RADIUS_M = 50_000


def to_result(place: ProviderPlace) -> Result:
    return Result(
        provider_id=place.provider_id,
        name=place.name,
        lat=place.lat,
        lon=place.lon,
        hours=bool(place.weekly or place.current),
        phone=bool(place.phone),
        website=bool(place.website),
        photos=bool(place.photos),
        reviews=bool(place.rating_count or place.reviews),
    )


async def _no_meter(usage: Usage, ok: bool) -> None:
    del usage, ok


class GoogleProvider:
    """The reference: pisa's own connector (key header, errors) with the benchmark's field mask. Nothing is
    cached, and it refuses a call past `max_calls`."""

    id = "google"
    skip_reason: str | None = None

    def __init__(self, http: httpx.AsyncClient, api_key: str, *, max_calls: int) -> None:
        self._maps = GoogleMaps(http, api_key, _no_meter)
        self.max_calls = max_calls
        self.calls = 0

    async def search(self, query: Query, centre: Coord, radius_m: int) -> list[Result]:
        if self.calls >= self.max_calls:
            raise OverBudget(f"refused: the {self.max_calls} Google calls of this run are used")
        self.calls += 1
        body = {
            "textQuery": query.text,
            "pageSize": PAGE_SIZE,
            "languageCode": query.lang,
            "locationBias": {
                "circle": {
                    "center": {"latitude": centre[0], "longitude": centre[1]},
                    "radius": float(min(radius_m, GOOGLE_MAX_RADIUS_M)),
                }
            },
        }
        data = await self._maps._call(  # pyright: ignore[reportPrivateUsage]
            "POST", f"{PLACES}/places:searchText", GOOGLE_MASK, Usage(f"google.{SKU}"), body=body
        )
        return [to_result(_place(p)) for p in data.get("places") or [] if isinstance(p, dict)]


class OsmProvider:
    """pisa's Photon connector, bounded to the radius around the centre. Photon's public answer has a name, a
    point and an address, and no hours, phone, website, photos or ratings: its completeness is expected to
    be near zero, and the benchmark shows it. Data: © OpenStreetMap contributors (ODbL)."""

    id = "osm"
    skip_reason: str | None = None

    def __init__(self, http: httpx.AsyncClient) -> None:
        self._osm = osm.OsmPlaces(http, _no_meter, config=osm.OsmConfig())

    async def search(self, query: Query, centre: Coord, radius_m: int) -> list[Result]:
        places = await self._osm.search(
            query.text, near=centre, open_now=False, limit=PAGE_SIZE, lang=query.lang, within_m=radius_m
        )
        return [to_result(p) for p in places]


class OvertureProvider:
    """Overture Maps places: no search service, only GeoParquet files. Querying the public release needs
    DuckDB (or pyarrow) reading the parquet from S3 with a bounding-box filter, and a category match instead
    of a text search; neither is a pisa dependency, and it was not tried here. So: a stub.

    A local extract would need: the `places` theme of a pinned release, cut to the three cities' bounding
    boxes (the `overturemaps download --type=place --bbox=...` tool, or DuckDB `COPY ... TO` parquet), with
    names.primary, categories.primary, geometry, phones, websites and confidence; and a local category map
    from the seven kinds. Overture's places carry no opening hours, photos or ratings, so the
    completeness score would only have phone and website. Terms: CDLA Permissive 2.0 for places."""

    id = "overture"
    REASON = "skipped: needs a local extract"
    skip_reason: str | None = REASON

    async def search(self, query: Query, centre: Coord, radius_m: int) -> list[Result]:
        raise NotImplementedError(self.REASON)


class FoursquareProvider:
    """Foursquare's free tier. OFF by default, behind --enable-foursquare.

    TODO(D-185): Foursquare's terms must be read and approved before any use. Until then this adapter has no
    key, no URL and makes no call: even with the flag it only reports that it is not written."""

    id = "foursquare"
    OFF = "skipped: off by default; terms not yet read and approved (D-185)"
    NOT_WRITTEN = "skipped: adapter not written until the terms are approved (D-185)"

    def __init__(self, enabled: bool) -> None:
        self.skip_reason: str | None = self.NOT_WRITTEN if enabled else self.OFF

    async def search(self, query: Query, centre: Coord, radius_m: int) -> list[Result]:
        raise NotImplementedError(self.skip_reason)
