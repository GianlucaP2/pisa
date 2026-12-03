"""The date normaliser (spec 4.2 V10): the words or the field a `when` pointer names, resolved by code.

The model never writes a date: it points at words (or a plan points at a record's field), and code resolves
them here against the observation's capture time and the user's zone, or keeps them as words. Pure: no store,
no clock, no network.

**Words** go through the product's one ICU path, `pisa.domain.when.resolve_detailed` (CLDR data, no word of
any language here or there; exact or nothing). The language is the span's own tag when the observation carries
one (a description's, else the segment's, else the part's; a mail part has one when its `Content-Language`
names it). With no tag, the words are read lazily, in v0.1.7's order: first in the **known** languages, the
user's own, then English, then the languages the store has seen (the tags its parts, segments and descriptions
carry); only when none of those reads them, in every other language ICU has. Each round resolves only when
**every language of the round that reads the words gives the same time**: "3/4" is March or April by region,
so with an English and an American reading it stays words; "ieri" is the day before in Italian and in Romanian
alike. A language's table is built the first time it is read (a few MB and tens of ms each), so a process
reads only the languages it meets; the last round builds every table (about 6 s and 240 MB, once per process),
and runs only for words no known language reads.

**A field** (a record's typed value, `origin: structured`) is read by structure only: an RFC 3339 date-time
with an offset is that instant; a date-time with no offset is a wall time (RFC 8984's `LocalDateTime`) in the
record's own zone when the record is a JSCalendar object with a `timeZone` (dispatch on the part's media
type, spec 2.4), else in the user's zone; a full date is that day. Anything else stays unresolved.

**Direction.** A time an event *schedules* (the appointment a booking names) is looked for forward from the
capture; a time an event *happened* at ("yesterday", "on Friday" in a report of a delivery) backward. An event
kind schedules when a playbook rule of that kind tracks its time (`tracks_when`, or the guard
`when_time_or_key_changed`): data, no list of kinds here.

**Stored form.** `Stated.canonical()` is the normalized value code compares (`facet.value_norm` of a `when`
facet): the UTC start, and for a period its end, as RFC 3339 (`2026-11-12T09:30:00Z`, or
`2026-11-03T23:00:00Z/2026-11-04T23:00:00Z` for a day). Two stated times disagree only when their periods are
disjoint (`disjoint`, `meet`): "yesterday" and the courier's instant inside it agree, and two instants agree
within one minute of the clock (a time is stated to the minute: "11:16" and a record's 11:16:13).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pisa.catalog.graph import GraphTypes
from pisa.domain import when as dates

Direction = Literal["forward", "back"]
Precision = Literal["instant", "day", "week", "month", "year"]
PRECISIONS: tuple[Precision, ...] = ("instant", "day", "week", "month", "year")
JSCALENDAR = "application/jscalendar+json"
TIME_FACET = "when"  # the facet that holds a time; its stored value is `Stated.canonical()`


@dataclass(frozen=True)
class Stated:
    """A resolved time: `start` its first moment, `end` the first moment after it (equal for an instant),
    both aware and in UTC."""

    start: datetime
    end: datetime
    precision: Precision

    def canonical(self) -> str:
        a = _rfc3339(self.start)
        return a if self.end == self.start else f"{a}/{_rfc3339(self.end)}"

    def bounds(self) -> tuple[datetime, datetime]:
        """The period as a half-open range; an instant is the range of its one second's start."""
        return (self.start, self.end) if self.end > self.start else (self.start, self.start)


def _rfc3339(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc(r: dates.Resolved) -> Stated:
    return Stated(r.start.astimezone(UTC), r.end.astimezone(UTC), r.precision)


def zone_of(name: str | None) -> tzinfo | None:
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def known_languages(user: str | None, seen: Sequence[str] = ()) -> tuple[str, ...]:
    """The languages untagged words are read in first: the user's, then English, then those the store has
    seen, each once (see the module docstring)."""
    return tuple(dict.fromkeys(t for t in (user, "en", *seen) if t))


def _agreed(
    text: str, tags: Sequence[str], *, captured: datetime, zone: str | tzinfo, direction: Direction
) -> tuple[bool, Stated | None]:
    """Whether any of `tags` reads `text`, and the time every one that reads it agrees on (None: they
    disagree)."""
    found: Stated | None = None
    for tag in tags:
        got = dates.resolve(text, lang=tag, sent_at=captured, tz=zone, direction=direction)
        if got is None:
            continue
        one = _utc(got)
        if found is not None and one != found:
            return True, None  # two languages read two times: the words decide nothing
        found = one
    return found is not None, found


def from_words(
    text: str,
    *,
    lang: str | None,
    captured: datetime,
    zone: str | tzinfo,
    direction: Direction,
    known: Sequence[str] = ("en",),
) -> Stated | None:
    """The time `text` states, read in `lang` when it is known; else in the `known` languages
    (`known_languages`) that agree, and only when none of them reads it, in every other ICU language that
    agrees (see the module docstring). None when it stays words."""
    if lang:
        got = dates.resolve(text, lang=lang, sent_at=captured, tz=zone, direction=direction)
        return _utc(got) if got is not None else None
    read, found = _agreed(text, known, captured=captured, zone=zone, direction=direction)
    if read:
        return found
    return _agreed(text, dates.languages_after(known), captured=captured, zone=zone, direction=direction)[1]


def from_field(value: Any, *, zone: str | tzinfo) -> Stated | None:
    """The time a record's field states, by structure only (see the module docstring)."""
    if not isinstance(value, str) or not 10 <= len(value) <= 40 or not value[:4].isdigit():
        return None
    tz = zone_of(zone) if isinstance(zone, str) else zone
    if tz is None:
        return None
    if len(value) == 10:
        try:
            day = date.fromisoformat(value)
        except ValueError:
            return None
        start = datetime.combine(day, time(), tz)
        return Stated(start.astimezone(UTC), (start + timedelta(days=1)).astimezone(UTC), "day")
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=tz, fold=0)
        if moment.astimezone(UTC).astimezone(tz).replace(tzinfo=None) != moment.replace(tzinfo=None):
            return None  # a wall time the zone skips
    at = moment.astimezone(UTC)
    return Stated(at, at, "instant")


def record_zone(part: Mapping[str, Any]) -> str | None:
    """A JSCalendar record's own zone (RFC 8984 `timeZone`), by its media type; None for any other part."""
    if part.get("media_type") != JSCALENDAR or not isinstance(part.get("json"), Mapping):
        return None
    tz = part["json"].get("timeZone")
    return tz if isinstance(tz, str) and zone_of(tz) is not None else None


def schedules(types: GraphTypes) -> frozenset[str]:
    """The event kinds whose `when` is a time they schedule (see the module docstring)."""
    return frozenset(
        r.event
        for m in types.matters.values()
        for r in m.rules
        if r.tracks_when or r.guard == "when_time_or_key_changed"
    )


def direction_of(kind: str | None, types: GraphTypes) -> Direction:
    """`forward` for a kind that schedules, or for no kind (an entity's time, a booking's); else `back`."""
    return "forward" if kind is None or kind in schedules(types) else "back"


def parse(canonical: str) -> tuple[datetime, datetime] | None:
    """A stored `when` value back as its period; None when it is not a canonical time (words kept)."""
    try:
        a, _, b = canonical.partition("/")
        start = datetime.fromisoformat(a.upper().replace("Z", "+00:00"))
        end = datetime.fromisoformat(b.upper().replace("Z", "+00:00")) if b else start
    except ValueError:
        return None
    if start.tzinfo is None or end.tzinfo is None or end < start:
        return None
    return start, end


def _minute(t: datetime) -> datetime:
    return t.replace(second=0, microsecond=0)


def meet(a: tuple[datetime, datetime], b: tuple[datetime, datetime]) -> bool:
    """Whether two stated periods meet; an instant is [t, t], and two instants meet in one clock minute."""
    (s1, e1), (s2, e2) = a, b
    if s1 == e1 and s2 == e2:
        return _minute(s1) == _minute(s2)
    if s1 == e1:
        return s2 <= s1 < e2
    if s2 == e2:
        return s1 <= s2 < e1
    return s1 < e2 and s2 < e1


def disjoint(a: str, b: str) -> bool | None:
    """Whether two stored `when` values name periods that do not meet; None when either is words."""
    pa, pb = parse(a), parse(b)
    if pa is None or pb is None:
        return None
    return not meet(pa, pb)


__all__ = [
    "JSCALENDAR",
    "PRECISIONS",
    "TIME_FACET",
    "Direction",
    "Precision",
    "Stated",
    "direction_of",
    "disjoint",
    "from_field",
    "from_words",
    "known_languages",
    "meet",
    "parse",
    "record_zone",
    "schedules",
    "zone_of",
]
