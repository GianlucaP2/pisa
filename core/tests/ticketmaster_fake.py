"""A fake Ticketmaster Discovery API (v2) for the events tests: synthetic events, no network, no real key.

Every request is recorded; any host other than Ticketmaster's API fails the test at once."""

from typing import Any

import httpx

HOST = "app.ticketmaster.com"
# Rome, as the tests' coordinates (three decimals at most)
ROME = (41.9, 12.5)


def event(
    tm_id: str,
    name: str,
    *,
    local_date: str = "2026-12-19",
    local_time: str = "21:00:00",
    date_time: str = "2026-12-19T20:00:00Z",
    venue: str = "Sala Esempio",
    city: str = "Roma",
    url: str | None = None,
    price: tuple[float, float] | None = (25.0, 40.0),
    segment: str = "Music",
    genre: str = "Jazz",
) -> dict[str, Any]:
    """One event as Discovery returns it (the fields pisa reads, plus some it never keeps)."""
    lat, lon = ROME
    body: dict[str, Any] = {
        "id": tm_id,
        "name": name,
        "type": "event",
        "url": url if url is not None else f"https://www.ticketmaster.it/event/{tm_id}",
        "locale": "it-it",
        "images": [
            {
                "ratio": "3_2",
                "url": f"https://s1.ticketm.net/dam/a/{tm_id}_small.jpg",
                "width": 305,
                "height": 203,
            },
            {
                "ratio": "16_9",
                "url": f"https://s1.ticketm.net/dam/a/{tm_id}_large.jpg",
                "width": 1024,
                "height": 576,
            },
            {
                "ratio": "16_9",
                "url": f"https://s1.ticketm.net/dam/a/{tm_id}_mid.jpg",
                "width": 640,
                "height": 360,
            },
        ],
        "dates": {
            "start": {"localDate": local_date, "localTime": local_time, "dateTime": date_time},
            "timezone": "Europe/Rome",
            "status": {"code": "onsale"},
        },
        "classifications": [{"segment": {"name": segment}, "genre": {"name": genre}}],
        "promoter": {"id": "000", "name": "Promoter Esempio"},
        "_embedded": {
            "venues": [
                {
                    "id": f"V{tm_id}",
                    "name": venue,
                    "city": {"name": city},
                    "country": {"countryCode": "IT"},
                    "address": {"line1": "Via Esempio 1"},
                    "location": {"latitude": str(lat), "longitude": str(lon + 0.001)},
                }
            ]
        },
    }
    if price is not None:
        body["priceRanges"] = [{"type": "standard", "currency": "EUR", "min": price[0], "max": price[1]}]
    return body


class FakeTicketmaster:
    def __init__(self, events: list[dict[str, Any]] | None = None) -> None:
        self.events = {e["id"]: e for e in events or []}
        self.requests: list[httpx.Request] = []
        self.fail: int | None = None  # every call answers this status
        self.gone: set[str] = set()  # these ids answer 404

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == HOST, f"unexpected host {request.url.host}"
        assert request.url.scheme == "https"
        self.requests.append(request)
        if self.fail is not None:
            return httpx.Response(self.fail, json={"fault": {"faultstring": "Rate limit quota violation"}})
        path = request.url.path
        if path == "/discovery/v2/events.json":
            found = list(self.events.values())
            size = int(request.url.params.get("size", "20"))
            if not found:
                return httpx.Response(200, json={"page": {"totalElements": 0}})
            return httpx.Response(200, json={"_embedded": {"events": found[:size]}, "page": {"size": size}})
        prefix = "/discovery/v2/events/"
        if path.startswith(prefix) and path.endswith(".json"):
            tm_id = path[len(prefix) : -len(".json")]
            if tm_id in self.gone or tm_id not in self.events:
                return httpx.Response(
                    404, json={"errors": [{"code": "DIS1004", "detail": "Resource not found"}]}
                )
            return httpx.Response(200, json=self.events[tm_id])
        raise AssertionError(f"unexpected path {path}")
