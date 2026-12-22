"""Places: opening hours, distances, location-text keys, map links. Pure rules, no I/O.

Opening hours are a week of periods ("Monday 12:00-15:00"), possibly crossing midnight ("Friday 19:00-02:00"),
plus dated periods for the coming days when a provider gives them (holidays, special hours). "Open now" and
the next change are computed in the user's time zone on real dates, so a DST night is 23 or 25 hours long.
"""

import datetime as dt
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal
from urllib.parse import quote
from zoneinfo import ZoneInfo

from rapidfuzz import fuzz

from pisa.domain import locale
from pisa.domain.errors import PisaError
from pisa.domain.text import fold_words

Mode = Literal["drive", "transit", "walk", "bike"]
MODES: tuple[Mode, ...] = ("drive", "transit", "walk", "bike")
SAME_PLACE_M = 50  # two results closer than this with the same name are one place
# OpenStreetMap's data is ODbL: shown with this credit, linking to its copyright page, where it names a place
OSM_ATTRIBUTION = "© OpenStreetMap contributors"
OSM_ATTRIBUTION_URL = "https://www.openstreetmap.org/copyright"
GOOGLE_ATTRIBUTION_URL = "https://www.google.com/maps"  # where the credit links to, as OSM's does
GOOGLE_ATTRIBUTION = "Google Maps"  # Google's credit, shown with every Google place (its attribution terms)
# The contract minor from which a client gets a Google place's coordinates and the places frame: from 2.11
# the app draws them on Google's map with Google's credit. An older client, or one that names none, gets the
# places as a plain list credited GOOGLE_ATTRIBUTION, with no map and no coordinates (A1, E1 B2): build 77
# (2.10) draws any coordinates on Apple's map.
GOOGLE_COORDS_FROM = "2.11"
# The contract minor from which a Google place's directions go as a `pisa.directions` frame with its Google
# Maps link (`url`, by place_id) and no coordinates; an older client gets the place's card with the link.
GOOGLE_DIRECTIONS_FROM = "2.12"
# The contract minor from which that card names the place by pisa's id (`place_id`, as a place card does).
DIRECTIONS_CARD_PLACE_FROM = "2.14"
# The contract minor from which a findings surface names its rows about a place (`pisa.places`: the row's
# component id -> the place's pisa id and map provider). An older client gets the surface without it.
FINDINGS_PLACES_FROM = "2.14"
# The contract minor from which a places card names pisa's pick (`pick`, on at most one place) and links
# the findings about its places (`findings {object_id}`): the turn then sends the card alone in front, the
# findings' sheet goes `quiet` (kept, opened from the card). An older client gets neither, and two surfaces.
PICK_FROM = "2.13"
FINDINGS_LINK_FROM = "2.13"
CREDIT_JOIN = " · "


def without_links(frames: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A turn's kept frames for a client below PICK_FROM / FINDINGS_LINK_FROM: each places card without its
    `findings` and its places without `pick` (its schema has neither); the rest as kept."""
    out: list[dict[str, Any]] = []
    for frame in frames:
        data = frame.get("data")
        if frame.get("kind") == "places" and isinstance(data, dict):
            places = [{k: v for k, v in p.items() if k != "pick"} if isinstance(p, dict) else p
                      for p in data.get("places") or []]  # fmt: skip
            data = {k: v for k, v in data.items() if k != "findings"} | {"places": places}
            frame = frame | {"data": data}
        out.append(frame)
    return out  # between the credits of a place that shows data of more than one provider


def credited_google(attribution: str | None) -> bool:
    """The credit names Google Maps: a Google place, or one that shows a Google fact (its rating, hours,
    price, phone, website or address from Google's details), whatever else it credits."""
    return GOOGLE_ATTRIBUTION in (attribution or "").split(CREDIT_JOIN)


def credited_osm(attribution: str | None) -> bool:
    return OSM_ATTRIBUTION in (attribution or "").split(CREDIT_JOIN)


def with_google_credit(attribution: str | None, google_fact: bool) -> str | None:
    """`attribution` with Google's credit beside it when the place shows a Google fact (A1, E1 B2). A place
    with no credit of its own is left as it is: "Google Maps" alone marks a Google place's coordinates."""
    if not google_fact or not attribution or credited_google(attribution):
        return attribution
    return f"{attribution}{CREDIT_JOIN}{GOOGLE_ATTRIBUTION}"


def google_place(row: Mapping[str, Any]) -> bool:
    """A place of Google's: its coordinates are Google's (`coords_source`), or Google alone named it (a Google
    id, and not OpenStreetMap's). `row`: its `places` columns."""
    return row.get("coords_source") == "google" or (
        bool(row.get("google_place_id")) and not row.get("osm_id")
    )


MapProvider = Literal["google", "osm", "user"]


def map_provider(row: Mapping[str, Any]) -> MapProvider:
    """The provider a client is told a place is from (contract 2.12), which picks the map it may be shown on:
    "google" with a Google id (Google's rule wins), else "osm" with OpenStreetMap's, else "user" (a place no
    provider found: the owner's own). `row`: its `places` columns."""
    if row.get("google_place_id"):
        return "google"
    return "osm" if row.get("osm_id") else "user"


@dataclass(frozen=True)
class Period:
    """Open from `open` to `close` (HH:MM, local). `day` is 1 = Monday … 7 = Sunday. A `date` makes it a
    one-off period for that day (special hours): a day with dated periods ignores the weekly ones. `close`
    None = open around the clock from `open`; a close at or before the open time is on the next day."""

    day: int
    open: str
    close: str | None
    date: dt.date | None = None


def _hhmm(text: str) -> time:
    hours, minutes = text.split(":")
    return time(int(hours), int(minutes))


def _closing(day: date, opens: datetime, close: str | None, tz: ZoneInfo) -> datetime:
    if close is None:
        return opens + timedelta(days=7)
    if close == "24:00":
        return datetime.combine(day + timedelta(days=1), time(0), tzinfo=tz)
    closes = datetime.combine(day, _hhmm(close), tzinfo=tz)
    return closes if closes > opens else datetime.combine(day + timedelta(days=1), _hhmm(close), tzinfo=tz)


def _intervals(
    periods: list[Period], start_day: date, days: int, tz: ZoneInfo, closed: frozenset[date]
) -> list[tuple[datetime, datetime]]:
    out: list[tuple[datetime, datetime]] = []
    dated = {p.date for p in periods if p.date is not None}
    for offset in range(days):
        day = start_day + timedelta(days=offset)
        if day in closed:
            continue
        todays = [p for p in periods if p.date == day] if day in dated else [
            p for p in periods if p.date is None and p.day == day.isoweekday()
        ]  # fmt: skip
        for p in todays:
            opens = datetime.combine(day, _hhmm(p.open), tzinfo=tz)
            # Compared in UTC: aware datetimes sharing one tzinfo compare by wall clock, wrong on DST nights.
            out.append((opens.astimezone(UTC), _closing(day, opens, p.close, tz).astimezone(UTC)))
    out.sort()
    merged: list[tuple[datetime, datetime]] = []
    for opens, closes in out:  # back-to-back periods (23:00-24:00 then 00:00-02:00) are one opening
        if merged and opens <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], closes))
        else:
            merged.append((opens, closes))
    return merged


def open_state(
    periods: list[Period], now: datetime, timezone: str, closed: frozenset[date] = frozenset()
) -> tuple[bool | None, datetime | None]:
    """(open now, the next opening or closing). (None, None) when the hours are unknown; a place open around
    the clock has no next change. `closed`: special days without any opening (a holiday)."""
    if not periods:
        return None, None
    if any(p.close is None for p in periods):
        return True, None  # open around the clock (a period without a close)
    tz = ZoneInfo(timezone)
    now = now.astimezone(UTC)
    intervals = _intervals(periods, now.astimezone(tz).date() - timedelta(days=1), 9, tz, closed)
    for opens, closes in intervals:
        if opens <= now < closes:
            return True, closes.astimezone(tz)
        if opens > now:
            return False, opens.astimezone(tz)
    return False, None  # closed for the whole coming week


def open_state_of(
    periods: list[Period],
    now: datetime,
    timezone: str,
    closed: frozenset[date] = frozenset(),
    google_open_now: bool | None = None,
) -> tuple[bool | None, datetime | None]:
    """`open_state`, except that when Google's Details said `currentOpeningHours.openNow` that wins over the
    hours worked out from the regular week (it knows today's special closures). When it disagrees with the
    hours, the next change worked out from them would be the wrong kind of change: none is given."""
    computed = open_state(periods, now, timezone, closed)
    if google_open_now is None or computed[0] == google_open_now:
        return computed
    return google_open_now, None


def closes_between(
    periods: list[Period],
    start: datetime,
    end: datetime,
    timezone: str,
    closed: frozenset[date] = frozenset(),
) -> datetime | None:
    """When the place closes for the last time during [start, end): the latest moment to be there. None when
    it is still open at `end`, has no opening in between, or its hours are unknown."""
    if not periods or any(p.close is None for p in periods):
        return None
    tz = ZoneInfo(timezone)
    lo, hi = start.astimezone(UTC), end.astimezone(UTC)
    days = (hi - lo).days + 3
    overlapping = [
        (o, c) for o, c in _intervals(periods, lo.astimezone(tz).date() - timedelta(days=1), days, tz, closed)
        if o < hi and c > lo
    ]  # fmt: skip
    if not overlapping or overlapping[-1][1] >= hi:
        return None
    return overlapping[-1][1].astimezone(tz)


def open_windows(
    periods: list[Period],
    start: datetime,
    end: datetime,
    timezone: str,
    closed: frozenset[date] = frozenset(),
) -> list[tuple[datetime, datetime]] | None:
    """The opening times within [start, end), clipped, in the user's zone. None when the hours are unknown
    (any time will do); [] when it is closed all that time."""
    if not periods:
        return None
    if any(p.close is None for p in periods):
        return [(start, end)]
    tz = ZoneInfo(timezone)
    lo, hi = start.astimezone(UTC), end.astimezone(UTC)
    days = (hi - lo).days + 3
    out = []
    for opens, closes in _intervals(periods, lo.astimezone(tz).date() - timedelta(days=1), days, tz, closed):
        a, b = max(opens, lo), min(closes, hi)
        if a < b:
            out.append((a.astimezone(tz), b.astimezone(tz)))
    return out


_OSM_DAYS = {"mo": 1, "tu": 2, "we": 3, "th": 4, "fr": 5, "sa": 6, "su": 7}
_OSM_DAY = r"(?:mo|tu|we|th|fr|sa|su)"
_OSM_DAYSPEC = rf"{_OSM_DAY}(?:-{_OSM_DAY})?"
_OSM_TIME = r"(?:[01]?\d|2[0-4]):[0-5]\d"
_OSM_RANGE = rf"{_OSM_TIME}-{_OSM_TIME}"
_OSM_RULE = re.compile(
    rf"(?:(?P<days>{_OSM_DAYSPEC}(?:,{_OSM_DAYSPEC})*) )?(?P<what>off|closed|{_OSM_RANGE}(?:,{_OSM_RANGE})*)"
)
DAY_MINUTES = 24 * 60


def _osm_days(spec: str | None) -> list[int]:
    if spec is None:
        return list(range(1, 8))  # a rule without days: every day
    days: list[int] = []
    for part in spec.split(","):
        first, _, last = part.partition("-")
        start = _OSM_DAYS[first]
        span = (_OSM_DAYS[last] - start) % 7 if last else 0  # "Fr-Mo" wraps over the weekend
        days += [(start - 1 + i) % 7 + 1 for i in range(span + 1)]
    return days


def _osm_minutes(text: str) -> int:
    hours, minutes = text.split(":")
    return int(hours) * 60 + int(minutes)


def osm_hours(text: str) -> list[Period] | None:
    """OpenStreetMap's `opening_hours` as a week of periods, when the rule is a simple one: "Mo-Fr
    09:00-18:00; Sa 09:00-12:30", "24/7", several ranges a day ("08:00-12:00,14:00-18:00"), a range that
    crosses midnight ("Fr 19:00-02:00"), "Su off" / "closed". A later rule replaces an earlier one's days, as
    in OSM. None for anything else (holidays "PH", "SH", sunrise, weeks, months, comments, "||" fallbacks,
    times past 24:00): those aren't guessed, the caller keeps the raw text."""
    week: dict[int, list[tuple[str, str]]] = {}
    for raw in " ".join(text.replace("\u2013", "-").split()).split(";"):
        rule = re.sub(r"\s*([,-])\s*", r"\1", raw.strip())  # "Mo - Fr" is "Mo-Fr"
        if not rule:
            continue  # a trailing ";"
        if rule == "24/7":
            week |= {day: [("00:00", "24:00")] for day in range(1, 8)}
            continue
        match = _OSM_RULE.fullmatch(rule.lower())
        if match is None:
            return None
        ranges: list[tuple[str, str]] = []
        if match["what"] not in ("off", "closed"):
            for span in match["what"].split(","):
                opens, closes = span.split("-")
                start, end = _osm_minutes(opens), _osm_minutes(closes)
                if start >= DAY_MINUTES or end > DAY_MINUTES or start == end:
                    return None  # "24:00-…", "…-24:30" or an empty range: not a simple rule
                ranges.append((f"{start // 60:02d}:{start % 60:02d}", f"{end // 60:02d}:{end % 60:02d}"))
        for day in _osm_days(match["days"]):
            week[day] = ranges
    if all(week.get(day) == [("00:00", "24:00")] for day in range(1, 8)):
        return [Period(1, "00:00", None)]  # around the clock: Google's way to say it (`weekly_hours`)
    periods = [Period(day, opens, closes) for day in sorted(week) for opens, closes in week[day]]
    return periods or None  # closed every day, or nothing: no week of hours to go by


def distance_m(a: tuple[float, float], b: tuple[float, float]) -> int:
    """Great-circle distance in metres (haversine)."""
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return round(2 * 6_371_000 * math.asin(math.sqrt(h)))


def text_key(text: str) -> str:
    """Lowercase, no accents, no punctuation, single spaces: "Via Roma, 1 - Milano" → "via roma 1 milano"."""
    return fold_words(text)


def category_key(text: str | None) -> str | None:
    """Provider categories as snake case: Apple "Restaurant", "PublicTransport" → "restaurant",
    "public_transport"; Google's are already like that."""
    if not text:
        return None
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", text).lower()


# The label of a Google place whose name couldn't be read from Google (D-183: pisa keeps no copy of it), shown
# with its link to Google Maps; also that link's query word (A1's wording).
UNREAD_PLACE = {"it-IT": "Posto su Google Maps", "en-US": "Place on Google Maps"}
# The label of a place no provider is known for any more (the phone's or Apple's before
# 0051, `apple_legacy`) and with no OpenStreetMap name or note of the owner's: never Google's words
UNKNOWN_PLACE = {"it-IT": "Un luogo", "en-US": "A place"}


# Where a Google place's name was written in what pisa keeps (D-183): its id, marked. What reads it back puts
# Google's name read again (a turn's history), or the id for the model to read again (`as_place_ids`).
_PLACE_MARK = "\u27e6place:{}\u27e7"
MARKED_PLACE = re.compile("\u27e6place:([0-9a-f-]{36})\u27e7")


def mark_place(place_id: str) -> str:
    return _PLACE_MARK.format(place_id)


# Where a Google value (address, phone, rating, review count, opening or closing time) a turn's Google results
# carried was written in a reply: a mark that says only that a fact stood there. Read back it is the card's
# words, since pisa keeps the value no longer: in the message's language for the user, in English (the
# language of the model's history) for a later turn's model (`as_the_card`).
FACT_MARK = "\u27e6fact\u27e7"
ON_THE_CARD = {"en-US": "(on the card)", "it-IT": "(nella scheda)"}  # A1's wording


def as_the_card(value: Any) -> Any:
    """`value` (text, or JSON of it) with each fact mark as the card's words, for the model."""
    if isinstance(value, str):
        return value.replace(FACT_MARK, ON_THE_CARD["en-US"])
    if isinstance(value, list):
        return [as_the_card(v) for v in value]
    if isinstance(value, dict):
        return {k: as_the_card(v) for k, v in value.items()}
    return value


# what a reply's marked place reads as to the model and in what is said: words, never its id
PLACE_ON_CARD = {"it-IT": "il posto sulla scheda", "en-US": "the place on the card"}


def as_said_places(text: str, lang: str) -> str:
    """A stored reply with each marked place as words the model can say (`PLACE_ON_CARD`), a capital where
    it opens a sentence. The places' ids stay in the turn's kept tool results, where code needs them."""
    words = PLACE_ON_CARD.get(lang, PLACE_ON_CARD["en-US"])

    def said(m: re.Match[str]) -> str:
        before = m.string[: m.start()].rstrip()
        return words[:1].upper() + words[1:] if not before or before[-1] in ".!?\u2026" else words

    return MARKED_PLACE.sub(said, text)


# the model reads the id to call tools with (place_details); `claims.without_ids` cuts it from anything said
_KEPT_PLACE = "a Google place (id {})"


def as_place_ids(value: Any) -> Any:
    """`value` (text, or JSON of it) with each marked place as words and its id, "a Google place (id <id>)":
    the model reads it again with place_details, and has words that aren't the id to call it by."""
    if isinstance(value, str):
        return MARKED_PLACE.sub(lambda m: _KEPT_PLACE.format(m.group(1)), value)
    if isinstance(value, list):
        return [as_place_ids(v) for v in value]
    if isinstance(value, dict):
        return {k: as_place_ids(v) for k, v in value.items()}
    return value


def unread_label(lang: str, provider: MapProvider = "google") -> str:
    """pisa's label for a place it can't name: a Google place's (`UNREAD_PLACE`), else a neutral one."""
    labels = UNREAD_PLACE if provider == "google" else UNKNOWN_PLACE
    return labels.get(lang, labels["en-US"])


def google_maps_link(label: str, google_place_id: str) -> str:
    """The Google Maps link of a place by its place_id (Google's own URL scheme), under the owner's or pisa's
    label: what is shown when Google's text can't be read."""
    return (
        f"https://www.google.com/maps/search/?api=1&query={quote(label)}"
        f"&query_place_id={quote(google_place_id)}"
    )


# Google Maps URLs' travelmode for pisa's modes (developers.google.com/maps/documentation/urls/get-started)
GOOGLE_TRAVELMODE: dict[Mode, str] = {
    "walk": "walking",
    "transit": "transit",
    "drive": "driving",
    "bike": "bicycling",
}


# what the model reads when the saved default travel mode is none of pisa's four
UNKNOWN_MODE = "the saved travel mode is not one of walk, transit, drive or bike"
UNKNOWN_MODE_ACTION = "Ask the user which way they travel (walk, transit, drive or bike)."


def travel_mode(value: str) -> Mode:
    """One of pisa's four modes, or a `validation_failed` refusal (a settings row written by hand can hold
    any value): checked before any link or frame is built."""
    for mode in MODES:
        if value == mode:
            return mode
    raise PisaError("validation_failed", UNKNOWN_MODE, UNKNOWN_MODE_ACTION, detail="unknown_mode")


def google_directions_link(label: str, google_place_id: str, mode: Mode, *, navigate: bool = False) -> str:
    """Google's directions to a place by its place_id (Maps URLs' `dir` action): a route from where the phone
    is, in the mode. The destination text is the owner's or pisa's label of the place, nothing else.
    `navigate`
    (they asked to navigate now) adds `dir_action=navigate`: Maps starts turn-by-turn or shows the route
    preview, and ignores it where navigation isn't available."""
    link = (
        f"https://www.google.com/maps/dir/?api=1&destination={quote(label, safe='')}"
        f"&destination_place_id={quote(google_place_id, safe='')}&travelmode={GOOGLE_TRAVELMODE[mode]}"
    )
    return f"{link}&dir_action=navigate" if navigate else link


def map_links(name: str, lat: float | None, lon: float | None, google_place_id: str | None) -> dict[str, str]:
    q = quote(name)
    apple = f"https://maps.apple.com/?q={q}" + (f"&ll={lat},{lon}" if lat is not None else "")
    google = f"https://www.google.com/maps/search/?api=1&query={q}"
    if google_place_id:
        google += f"&query_place_id={quote(google_place_id)}"
    elif lat is not None:
        google = f"https://www.google.com/maps/search/?api=1&query={lat},{lon}"
    return {"apple_maps": apple, "google_maps": google}


# --- a task's place ------------------------------------------------------------------------------

PLACE_MATCH = 60  # token-set similarity (percent) a found place needs with the task's text: name or address
_DOMAIN = re.compile(r"(https?://|www\.|\b[a-z0-9-]+\.(com|net|org|io|it|nl|eu|app|dev)\b)", re.IGNORECASE)


# Above this a walk is no plan (a briefing once offered a three-hour walk to the next town): transit instead.
WALK_MAX_MIN = 45


def physical_place(text: str | None, sender: str | None) -> str | None:
    """A task's place text from an email, or None when it isn't somewhere to go: a website or domain, or the
    sender's own organisation ("GitHub" in a mail from notifications@github.com is the company, not its
    Amsterdam office)."""
    if not text or not text.strip():
        return None
    if _DOMAIN.search(text):
        return None
    words = set(text_key(text).split())
    domain = sender.rpartition("@")[2] if sender and "@" in sender else ""
    labels = {w for part in domain.casefold().split(".") for w in text_key(part).split()}
    if words and words <= labels:
        return None
    return text.strip()


def matches_text(text: str, name: str | None, address: str | None) -> bool:
    """A found place is the one a task means only when its name or address matches the text (token set ≥
    60%): a search near Amsterdam for an Italian parcel point returns some shop that isn't it."""
    key = text_key(text)
    return any(
        fuzz.token_set_ratio(key, text_key(candidate)) >= PLACE_MATCH
        for candidate in (name, address)
        if candidate
    )


CITY_LANGS = locale.WIRE_TAGS  # a city's names are compared in both: "Roma" is "Rome"


def city_names_key(names: frozenset[str] | None) -> str | None:
    """A city's names (text keys) as one stored value: "roma|rome"."""
    return "|".join(sorted(names)) if names else None


def names_city(text: str, city: str | None) -> bool:
    """The text names this city (its words in order, as whole words)."""
    if not city:
        return False
    return f" {text_key(city)} " in f" {text_key(text)} " and bool(text_key(city))
