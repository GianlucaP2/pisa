"""Ticketmaster Discovery (API v2): events by place, dates and classification, and one event again by its id.

The official source for events (E1): a space keeps an event's id only and re-reads it on open
(`pisa.services.events`). This module calls Ticketmaster's API host alone, never a venue's page, an image or
another source. The key is the operator's (`PISA_TICKETMASTER_KEY`), sent as Discovery asks (the `apikey`
query parameter); it is never logged nor said: a failure is logged by status only (`external_failure`).

What an event becomes is what pisa shows: its name, its date, its venue (Ticketmaster's own coordinates),
its price range, one image, the buy link (only on a Ticketmaster site: buying happens there) and the
attribution with its link (`source`). Nothing of Google's is in it.
"""

import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from pisa.connectors.door import guard
from pisa.failures import external_failure
from pisa.ports.events import TicketmasterError

HOST = "app.ticketmaster.com"
BASE = f"https://{HOST}/discovery/v2"
HOME = "https://www.ticketmaster.com/"  # the attribution's link when an event has no page of its own
ATTRIBUTION = "Ticketmaster"
SEARCH_MAX = 20  # events one search brings
TIMEOUT_S = 15
# Discovery's ids: letters, digits, `_` and `-` (an id is put in a path: nothing else ever is)
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# a buy link on one of Ticketmaster's own sites (ticketmaster.com, .it, .co.uk, .de...)
_OWN_SITE = re.compile(r"(?:[a-z0-9-]+\.)*ticketmaster\.(?:[a-z]{2,3}|co\.[a-z]{2}|com\.[a-z]{2})")


def _utc(moment: datetime) -> str:
    """Discovery's date-time: UTC, to the second, with a Z."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def own_link(url: object) -> str | None:
    """`url` when it is an https page on a Ticketmaster site; else None (never a resale site's)."""
    if not isinstance(url, str):
        return None
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return url if parts.scheme == "https" and _OWN_SITE.fullmatch(host) else None


def _number(value: object) -> float | None:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _obj(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _first(value: object) -> dict[str, Any]:
    return _obj(value[0]) if isinstance(value, list) and value else {}


def _text(part: object, key: str) -> str | None:
    value = part.get(key) if isinstance(part, dict) else None
    return " ".join(value.split()) or None if isinstance(value, str) else None


def _image(images: object) -> dict[str, Any] | None:
    """The widest 16:9 https image (any ratio when there is none)."""
    listed = images if isinstance(images, list) else []
    found = [i for i in listed if isinstance(i, dict) and urlsplit(str(i.get("url") or "")).scheme == "https"]
    wide = [i for i in found if i.get("ratio") == "16_9"] or found
    if not wide:
        return None
    best = max(wide, key=lambda i: int(i.get("width") or 0))
    return {"url": best["url"], "width": int(best.get("width") or 0), "height": int(best.get("height") or 0)}


def content(raw: dict[str, Any]) -> dict[str, Any] | None:
    """One Discovery event as pisa shows it; None for one with no id or name."""
    tm_id, name = raw.get("id"), raw.get("name")
    if (
        not isinstance(tm_id, str)
        or not _ID.fullmatch(tm_id)
        or not isinstance(name, str)
        or not name.strip()
    ):
        return None
    dates = _obj(raw.get("dates"))
    start = _obj(dates.get("start"))
    local_time = start.get("localTime")
    venue: dict[str, Any] | None = None
    if v := _first(_obj(raw.get("_embedded")).get("venues")):
        where = _obj(v.get("location"))
        lat, lon = _number(where.get("latitude")), _number(where.get("longitude"))
        venue = {
            "name": _text(v, "name"),
            "city": _text(v.get("city"), "name"),
            "address": _text(v.get("address"), "line1"),
            "location": {"lat": lat, "lon": lon} if lat is not None and lon is not None else None,
        }
    price: dict[str, Any] | None = None
    if band := _first(raw.get("priceRanges")):
        low, high = _number(band.get("min")), _number(band.get("max"))
        if low is not None or high is not None:
            price = {"min": low, "max": high, "currency": _text(band, "currency")}
    kind = _first(raw.get("classifications"))
    names = [
        str(part["name"])
        for part in (_obj(kind.get(k)) for k in ("segment", "genre"))
        if part.get("name") and part["name"] != "Undefined"
    ]
    classification = " / ".join(names) or None
    buy_url = own_link(raw.get("url"))
    name = " ".join(name.split())
    return {
        "tm_event_id": tm_id,
        "name": name,
        "date": {
            "local_date": start.get("localDate"),
            "local_time": local_time[:5] if isinstance(local_time, str) else None,
            "date_time": start.get("dateTime"),
            "timezone": dates.get("timezone"),
        },
        "venue": venue,
        "price": price,
        "image": _image(raw.get("images")),
        "buy_url": buy_url,
        "classification": classification,
        "source": {"url": buy_url or HOME, "title": name, "attribution": ATTRIBUTION},
    }


class Ticketmaster:
    id = "ticketmaster"

    def __init__(self, http: httpx.AsyncClient, api_key: str) -> None:
        self._http = http
        self._key = api_key

    async def _get(self, path: str, op: str, params: dict[str, str]) -> dict[str, Any] | None:
        """The JSON answer; None on a 404. Failures raise `TicketmasterError`, logged by status only."""
        try:
            response = await self._http.get(
                BASE + path, params={**params, "apikey": self._key}, timeout=TIMEOUT_S
            )
        except httpx.HTTPError as exc:
            external_failure("ticketmaster", op, None, exc)
            raise TicketmasterError(f"Ticketmaster is unreachable ({exc.__class__.__name__}).") from None
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            external_failure("ticketmaster", op, response.status_code, "response")
            why = {401: "rejected the key", 429: "refused the call: its rate limit or quota is reached"}
            raise TicketmasterError(
                f"Ticketmaster {why.get(response.status_code, 'refused the call')} "
                f"(HTTP {response.status_code}).",
                response.status_code,
            )
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            external_failure("ticketmaster", op, response.status_code, "response")
            raise TicketmasterError("Ticketmaster answered with no event data.", response.status_code)
        return data

    async def search(
        self,
        *,
        city: str | None = None,
        country_code: str | None = None,
        near: tuple[float, float] | None = None,
        radius_km: int | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        classification: str | None = None,
        keyword: str | None = None,
        size: int = SEARCH_MAX,
    ) -> list[dict[str, Any]]:
        """Events by place (a city, with its country's ISO code, or a point and a radius), from `start` to
        `end`, of a classification ("music", "comedy", a genre) or with a keyword: soonest first."""
        # RAIL: a search holding their values never leaves pisa
        guard("the event search", city, keyword, classification, provider="ticketmaster")
        params: dict[str, str] = {
            "size": str(max(1, min(size, SEARCH_MAX))),
            "sort": "date,asc",
            "locale": "*",
        }
        if near is not None:
            params["latlong"] = f"{near[0]},{near[1]}"
            params |= {"radius": str(radius_km or 25), "unit": "km"}
        elif city:
            params["city"] = city
        if country_code:
            params["countryCode"] = country_code.upper()
        if start is not None:
            params["startDateTime"] = _utc(start)
        if end is not None:
            params["endDateTime"] = _utc(end)
        if classification:
            params["classificationName"] = classification
        if keyword:
            params["keyword"] = keyword
        data = await self._get("/events.json", "GET /events", params) or {}
        found = _obj(data.get("_embedded")).get("events")
        shown = [content(e) for e in found if isinstance(e, dict)] if isinstance(found, list) else []
        return [e for e in shown if e is not None]

    async def event(self, tm_event_id: str) -> dict[str, Any] | None:
        """One event read again by its id; None when Ticketmaster no longer has it (or it is not an id)."""
        if not _ID.fullmatch(tm_event_id):
            return None
        data = await self._get(f"/events/{tm_event_id}.json", "GET /events/{id}", {"locale": "*"})
        return content(data) if data is not None else None
