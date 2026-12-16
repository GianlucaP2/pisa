"""A fake of the place providers' HTTP APIs (Google Places (New) + Routes, Tavily, OpenStreetMap's Photon),
served through httpx.MockTransport from the recorded responses in tests/data/places.

Like the real services it honours the request: Google returns only the fields in the field mask and answers
travel times for the coordinates asked (from a simple speed per mode). `fail[route] = (status, body)` makes a
route fail once (or `always`).
"""

import itertools
import json
import math
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

DATA = Path(__file__).parent / "data" / "places"
SPEED_M_PER_MIN = {"drive": 500, "transit": 300, "walk": 80, "bike": 250}
GOOGLE_MODE = {"DRIVE": "drive", "TRANSIT": "transit", "WALK": "walk", "BICYCLE": "bike"}
TRAFFIC_FACTOR = 1.25  # driving with traffic
OSM_HOST = "photon.example.test"
ROUTE_POLYLINE = "_p~iF~ps|U_ulLnnqC_mqNvxq`@"  # the line computeRoutes answers (Google's own example)


def osm_features() -> list[dict[str, Any]]:
    """OpenStreetMap's places near the tests' Milan (Photon features, synthetic)."""
    return [
        FakePlaces.photon(101, "Trattoria da Mario", 45.465, 9.094, osm_value="restaurant",
                          street="Via Immaginaria", housenumber="1", postcode="20121", city="Milano",
                          country="Italia"),
        FakePlaces.photon(102, "Farmacia Centrale", 45.468, 9.094, osm_value="pharmacy",
                          street="Piazza della Finzione", housenumber="21", postcode="20122", city="Milano",
                          country="Italia"),
        FakePlaces.photon(103, "", 45.462, 9.089, osm_value="house", street="Via Inventata",
                          housenumber="40", postcode="20123", city="Milano", country="Italia"),
        FakePlaces.photon(104, "Milano", 45.501, 9.051, osm_value="city", city="Milano", country="Italia"),
    ]  # fmt: skip


def load(name: str) -> Any:
    return json.loads((DATA / name).read_text())


def _metres(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6_371_000 * math.asin(math.sqrt(h))


def _matches(query: str, *texts: str) -> bool:
    """Every word of the query is in the name or the address (case and accents don't matter)."""
    from pisa.domain.places import text_key

    haystack = " ".join(text_key(t) for t in texts).split()
    return all(word in haystack for word in text_key(query).split() if len(word) > 2)


def _mask(data: dict[str, Any], mask: str, prefix: str = "") -> dict[str, Any]:
    """Keep only the masked fields (top level), like Google does."""
    fields = {f.removeprefix(prefix) for f in mask.split(",")}
    return {k: v for k, v in data.items() if k in fields}


class FakePlaces:
    def __init__(self) -> None:
        self.requests: list[tuple[str, httpx.Request]] = []
        self.fail: dict[str, tuple[int, Any]] = {}
        self.always: set[str] = set()
        self.google_search = load("google_text_search.json")
        self.tavily_search = load("tavily_search.json")
        self.tavily_extract = load("tavily_extract.json")
        self.no_route: set[tuple[float, float]] = set()
        self.osm_features = osm_features()

    def routes(self, name: str | None = None) -> list[str]:
        return [r for r, _ in self.requests if name is None or r == name]

    def last(self, name: str) -> httpx.Request:
        return [req for r, req in self.requests if r == name][-1]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        route = self._route(request)
        self.requests.append((route, request))
        if route in self.fail:
            status, body = self.fail[route] if route in self.always else self.fail.pop(route)
            return httpx.Response(status, json=body)
        return getattr(self, "_" + route.replace(".", "_"))(request)

    @staticmethod
    def _route(request: httpx.Request) -> str:
        host, path = request.url.host, request.url.path
        if host == "places.googleapis.com":
            if path.endswith(":searchText"):
                return "google.search"
            if path.endswith("/media"):
                return "google.media"
            return "google.details"
        if host == "routes.googleapis.com":
            return "google.routes" if path.endswith(":computeRoutes") else "google.matrix"
        if host == "api.tavily.com":
            return "tavily." + path.strip("/")
        if host == OSM_HOST:  # OpenStreetMap's Photon, as the tests' OsmConfig names it
            return {"/api": "osm.search", "/reverse": "osm.reverse"}[path]
        raise AssertionError(f"unexpected request to {request.url}")

    # --- OpenStreetMap (Photon) ---------------------------------------------------------------------------

    @staticmethod
    def photon(
        osm_id: int, name: str, lat: float, lon: float, **props: Any
    ) -> dict[str, Any]:  # a Photon feature
        return {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [lon, lat]},
            "properties": {"osm_type": "N", "osm_id": osm_id, "name": name, **props},
        }

    def _osm_search(self, request: httpx.Request) -> httpx.Response:
        """The features whose name or address has every word of the query."""
        q = request.url.params["q"]
        found = [
            f for f in self.osm_features
            if _matches(q, *(str(v) for k, v in f["properties"].items() if k not in ("osm_type", "osm_id")))
        ]  # fmt: skip
        return httpx.Response(200, json={"type": "FeatureCollection", "features": found})

    def _osm_reverse(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"type": "FeatureCollection", "features": [
            self.photon(901, "Piazza della Finzione", 45.465, 9.092, osm_value="square",
                        street="Piazza della Finzione", postcode="20122", city="Milano", country="Italia")
        ]})  # fmt: skip

    # --- Google --------------------------------------------------------------------------------------------

    def _google_search(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["x-goog-api-key"]
        mask = request.headers["x-goog-fieldmask"]
        body = json.loads(request.content)
        box = body.get("locationRestriction", {}).get("rectangle")
        if box is not None:  # a kind of place inside a box: the query is matched to the primary type
            low, high = box["low"], box["high"]
            found = [p for p in self.google_search["places"]
                     if _matches(body["textQuery"], p["primaryType"].replace("_", " "))
                     and low["latitude"] <= p["location"]["latitude"] <= high["latitude"]
                     and low["longitude"] <= p["location"]["longitude"] <= high["longitude"]]  # fmt: skip
        else:
            found = [
                p
                for p in self.google_search["places"]
                if _matches(body["textQuery"], p["displayName"]["text"], p["formattedAddress"])
            ]
        places = [_mask(p, mask, "places.") for p in found]
        size = body.get("pageSize", 20)
        return httpx.Response(200, json={"places": places[:size]})

    def _google_media(self, request: httpx.Request) -> httpx.Response:
        """Place Photos getMedia with skipHttpRedirect: the photo's short-lived URL."""
        q = parse_qs(urlparse(str(request.url)).query)
        assert q.get("skipHttpRedirect") == ["true"] and "x-goog-fieldmask" not in request.headers
        name = request.url.path.removeprefix("/v1/").removesuffix("/media")
        width = q["maxWidthPx"][0]
        return httpx.Response(
            200, json={"name": name, "photoUri": f"https://lh3.googleusercontent.com/{name}=w{width}"}
        )

    def _google_details(self, request: httpx.Request) -> httpx.Response:
        mask = request.headers["x-goog-fieldmask"]
        place_id = request.url.path.rsplit("/", 1)[-1]
        if place_id == "ChIJmarioTrattoria0001":
            data = {**load("google_place_details.json"), **load("google_place_reviews.json")}
        elif place_id == "ChIJposteItaliane0002":
            data = load("google_place_details_poste.json")
        else:
            match = next((p for p in self.google_search["places"] if p["id"] == place_id), None)
            if match is None:
                return httpx.Response(
                    404, json={"error": {"code": 404, "message": "Not found", "status": "NOT_FOUND"}}
                )
            data = dict(match)
        return httpx.Response(200, json=_mask(data, mask))

    def _google_matrix(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        mode = GOOGLE_MODE[body["travelMode"]]
        origin = body["origins"][0]["waypoint"]["location"]["latLng"]
        out = []
        for i, d in enumerate(body["destinations"]):
            dest = d["waypoint"]["location"]["latLng"]
            if (dest["latitude"], dest["longitude"]) in self.no_route:
                out.append(
                    {"originIndex": 0, "destinationIndex": i, "status": {}, "condition": "ROUTE_NOT_FOUND"}
                )
                continue
            metres = _metres((origin["latitude"], origin["longitude"]), (dest["latitude"], dest["longitude"]))
            static = round(metres / SPEED_M_PER_MIN[mode] * 60)
            traffic = body.get("routingPreference") == "TRAFFIC_AWARE"
            element = {"originIndex": 0, "destinationIndex": i, "status": {}, "condition": "ROUTE_EXISTS",
                       "distanceMeters": round(metres),
                       "duration": f"{round(static * TRAFFIC_FACTOR) if traffic else static}s",
                       "staticDuration": f"{static}s"}  # fmt: skip
            out.append(element)
        return httpx.Response(200, json=out)

    def _google_routes(self, request: httpx.Request) -> httpx.Response:
        """Routes API computeRoutes: one route from the origin to the destination, with its polyline; with
        intermediates, the route's legs (one per stop to stop, each with its own polyline)."""
        assert request.headers["x-goog-api-key"] and request.headers["x-goog-fieldmask"]
        body = json.loads(request.content)
        mode = GOOGLE_MODE[body["travelMode"]]
        stops = [body["origin"], *body.get("intermediates", []), body["destination"]]
        points = [(s["location"]["latLng"]["latitude"], s["location"]["latLng"]["longitude"]) for s in stops]
        if any(p in self.no_route for p in points[1:]):
            return httpx.Response(200, json={})
        legs = []
        for a, b in itertools.pairwise(points):
            metres = _metres(a, b)
            legs.append({"duration": f"{round(metres / SPEED_M_PER_MIN[mode] * 60)}s",
                         "distanceMeters": round(metres),
                         "polyline": {"encodedPolyline": ROUTE_POLYLINE}})  # fmt: skip
        if "intermediates" in body:
            return httpx.Response(200, json={"routes": [{"legs": legs}]})
        return httpx.Response(200, json={"routes": [legs[0]]})

    # --- Tavily --------------------------------------------------------------------------------------------

    def _tavily_search(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        data = dict(self.tavily_search)
        data["results"] = data["results"][: body.get("max_results", 5)]
        return httpx.Response(200, json=data)

    def _tavily_extract(self, request: httpx.Request) -> httpx.Response:
        urls = json.loads(request.content)["urls"]
        data = dict(self.tavily_extract)
        data["results"] = [r for r in data["results"] if r["url"] in urls]
        return httpx.Response(200, json=data)
