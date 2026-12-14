"""What a device reads back of its own conversations (`GET /v1/conversations`, `.../{id}/turns`): the messages
the server kept, newest conversation first, and each turn with what it showed
(`messages.shown`, migration 0049).
Only this device's: another device's conversation reads as none.

Google's content is never kept (D-183, Google Places terms): what a turn showed of a place Google gave
(`keepable`) keeps its place id and pisa's own words (its why, its checks, its labels); Google's name
becomes a mark of the place's id wherever it was written, and Google's facts (rating, hours, price, photos,
coordinates) go. Read back (`turns`), each such place is read again from Google (a Details call, under the
cap) and the object comes back in the shape it was sent; a place that can't be read shows the owner's or
pisa's label and its link to Google Maps (in `places`, as a source), never stale Google text."""

import copy
import json
import re
import uuid
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any, NamedTuple

from psycopg import AsyncConnection

from pisa.brain.findings import facts_cells
from pisa.brain.present_tools import compare_cell, compare_criterion
from pisa.domain.errors import PisaError
from pisa.domain.places import FACT_MARK, MARKED_PLACE, ON_THE_CARD, mark_place, unread_label
from pisa.domain.visual import FINDINGS_COLUMNS

if TYPE_CHECKING:
    from pisa.ports.places import ProviderPlace
    from pisa.services.places import PlacesService

FIRST_LINE = 80
_MARKED = MARKED_PLACE  # ⟦place:<uuid>⟧: where a Google name was written
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# the tools whose results are a provider's content about places: kept as the places' ids only (D-183)
GOOGLE_TOOLS = frozenset(
    {"map_search", "place_details", "open_at", "travel_time", "walk_times", "detour", "where_am_i"}
)
# What the model reads of such a result in a later turn: a receipt that keeps only the places' ids (pisa
# keeps its own reasons, not Google's facts)
KEPT_RESULT = (
    "{tool}: Google's results aren't kept. The places it gave, in order: {places}. "
    "Read one again with place_details."
)
KEPT_NONE = "{tool}: Google's results aren't kept."
# a places card's facts that are Google's: kept as null (photo_count as 0), read again when shown
_PLACE_FACTS = ("rating", "rating_count", "open_now", "price_level", "closes_at", "opens_at", "lat", "lon")
_GOOGLE_CRITERIA = ("open", "price", "rating")  # a comparison's cells that are Google's facts
_TABLE_FACTS = {2: "rating", 3: "open", 4: "price"}  # the findings table's Google columns
_SOURCES_MAX = 4  # a places card's sources (the protocol's)


def _walk(value: Any, change: Callable[[str], str]) -> Any:
    """`value` with `change` applied to every string in it."""
    if isinstance(value, str):
        return change(value)
    if isinstance(value, list):
        return [_walk(v, change) for v in value]
    if isinstance(value, dict):
        return {k: _walk(v, change) for k, v in value.items()}
    return value


def turn_names(names: dict[str, str], frames: list[dict[str, Any]]) -> dict[str, str]:
    """The turn's place names by id: `names` (what its tools found), and those its frames name."""
    return {**names, **_named(frames)}


def _named(frames: list[dict[str, Any]]) -> dict[str, str]:
    """The places the frames name with their ids (place id → the name as shown)."""
    out: dict[str, str] = {}
    for frame in frames:
        data = frame.get("data") or {}
        items = [*(data.get("places") or []), *(data.get("rows") or [])]
        for block in data.get("blocks") or []:
            if isinstance(block, dict) and block.get("type") == "findings":
                items += block.get("rows") or []
        for item in items:
            if isinstance(item, dict) and item.get("place_id") and item.get("name"):
                out[str(item["place_id"])] = str(item["name"])
    return out


def _is_table_of_facts(block: dict[str, Any]) -> bool:
    return block.get("type") == "table" and tuple(block.get("columns") or ()) in {
        tuple(c) for c in FINDINGS_COLUMNS.values()
    }


async def keepable(
    conn: AsyncConnection, frames: list[dict[str, Any]], names: dict[str, str]
) -> list[dict[str, Any]]:
    """The turn's frames as the server keeps them: of every place Google gave (a place with a Google
    place_id), no Google name, rating, hours, price, photos or coordinates. `names`: this turn's place names
    by place id (what its tools found), besides those the frames carry."""
    named = turn_names(names, frames)
    google = await google_places(conn, named)
    if not google:
        return frames
    kept = _walk(copy.deepcopy(frames), _unnamer(named, google))
    for frame in kept:
        data = frame.get("data")
        if not isinstance(data, dict):
            continue
        if frame.get("kind") == "places":
            for item in data.get("places") or []:
                if str(item.get("place_id")) in google:
                    item |= {k: None for k in _PLACE_FACTS if k in item}
                    if "photo_count" in item:
                        item["photo_count"] = 0
        elif frame.get("kind") == "compare":
            criteria = [compare_criterion(c) for c in data.get("criteria") or []]
            for row in data.get("rows") or []:
                if str(row.get("place_id")) in google:
                    row["cells"] = [
                        {"status": "unknown", "value": "", "source": ""} if fact in _GOOGLE_CRITERIA else cell
                        for fact, cell in zip(criteria, row.get("cells") or [], strict=False)
                    ]
        for block in data.get("blocks") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "findings":
                for row in block.get("rows") or []:
                    if str(row.get("place_id")) in google:
                        for k in ("rating", "price", "lat", "lon"):
                            row.pop(k, None)
                        if (row.get("open_at_asked") or {}).get("source") == "map":
                            row.pop("open_at_asked")
            elif block.get("type") == "map":
                for pin in block.get("pins") or []:
                    if _MARKED.search(str(pin.get("name", ""))):
                        pin.pop("lat", None)
                        pin.pop("lon", None)
            elif _is_table_of_facts(block):
                for cells in block.get("rows") or []:
                    if cells and _MARKED.search(str(cells[0])):
                        for i in _TABLE_FACTS:
                            if i < len(cells):
                                cells[i] = ""
    return kept


async def google_places(conn: AsyncConnection, ids: Any) -> set[str]:
    """Of these place ids, those Google gave (a place with a Google place_id)."""
    wanted = sorted({str(i) for i in ids})
    if not wanted:
        return set()
    rows = await (
        await conn.execute(
            "SELECT id::text FROM places WHERE id::text = ANY(%s) AND google_place_id IS NOT NULL", (wanted,)
        )
    ).fetchall()
    return {r[0] for r in rows}


async def keepable_text(
    conn: AsyncConnection, text: str, names: dict[str, str], values: "Values | None" = None
) -> str:
    """A reply as the server keeps it (D-183): each Google place's name (`names`: the turn's, by id, see
    `turn_names`) becomes its place's mark; `turns` names it again from a fresh read. Each value this turn's
    Google results carried (`values`, see `turn_values`) becomes the fact mark."""
    google = await google_places(conn, names)
    text = _unnamer(names, google)(text) if google else text
    return _valued(values)(text) if values is not None else text


class Values(NamedTuple):
    """The literal values a turn's Google results carried: `literals` (address, phone, rating, review count,
    times) and `hours` (the bare hours of the times that are on the hour)."""

    literals: frozenset[str]
    hours: frozenset[str]


NO_VALUES = Values(frozenset(), frozenset())
_TIME = re.compile(r"(?<![\d:])(\d{1,2}):(\d{2})(?![\d:])")
_RATING = re.compile(r"(?:\brated |^Rating: )(\d+(?:\.\d+)?)", re.MULTILINE)
_COUNT = re.compile(r"\((\d+) reviews\)|\bfrom (\d+) reviews")
_ADDRESS = re.compile(r"^Address: (.+)$", re.MULTILINE)
_PHONE = re.compile(r"^Phone: (.+)$", re.MULTILINE)
_HOURS_LINES = re.compile(r"^Hours(?: note)?: .*$", re.MULTILINE)
_UNTIL = re.compile(r"\b(?:until|opens) [A-Za-z]{3} (\d{1,2}:\d{2})")  # open_at's: the place's own change
_LISTED_HOURS = re.compile(r"listed as: (.*?)(?:, rated |, price |, [^,]*\(id |\s\(id |$)")
_MAP_LINE = re.compile(r"^\d+\. (?P<line>.+) \(id (?P<id>[0-9a-f-]{36})\)$", re.MULTILINE)
_AFTER_ADDRESS = re.compile(r", \d+ m away|, (?:open|closed) now|, opening hours|, rated |, price \d")


def _numbers(found: set[str], hours: set[str], text: str) -> None:
    for m in _RATING.finditer(text):
        found |= {m[1], m[1].replace(".", ",")}
    for m in _COUNT.finditer(text):
        n = int(m[1] or m[2])
        found |= {str(n), f"{n:,}", f"{n:,}".replace(",", ".")}
    _times(found, hours, text)


def _times(found: set[str], hours: set[str], text: str) -> None:
    for h, minutes in _TIME.findall(text):
        for hh in {h, f"{int(h):02d}"}:
            found |= {f"{hh}:{minutes}", f"{hh}.{minutes}"}
            if minutes == "00":
                hours.add(hh)


def _map_address(line: str, name: str | None) -> list[str]:
    """The address a map_search line gives: what stands after its name (and its category, one comma part
    before the address), up to the first fact that isn't the address."""
    rest = line[len(name) + 2 :] if name and line.startswith(f"{name}, ") else line.split(", ", 1)[-1]
    cut = _AFTER_ADDRESS.search(rest)
    rest = rest[: cut.start()] if cut else rest
    parts = rest.split(", ")
    return [rest, ", ".join(parts[1:])] if len(parts) >= 2 else []


async def turn_values(conn: AsyncConnection, messages: list[Any] | None, names: dict[str, str]) -> Values:
    """The values of this turn's Google results (`messages`: the turn's model messages, as JSON; a result
    about a Google place): the formatted address, phone, rating, review count and opening and closing
    times, as the result wrote them. A result is read in the formats pisa's own tools give it."""
    results: list[tuple[str, str, set[str]]] = []
    calls: dict[str, str] = {}
    for message in messages or []:
        for part in message.get("parts") or [] if isinstance(message, dict) else []:
            if not isinstance(part, dict):
                continue
            if part.get("part_kind") == "tool-call":
                calls[str(part.get("tool_call_id"))] = _text_of(part.get("args"))
            elif part.get("part_kind") == "tool-return" and str(part.get("tool_name") or "") in GOOGLE_TOOLS:
                text = _text_of(part.get("content"))
                asked = _text_of(calls.get(str(part.get("tool_call_id")), ""))
                results.append((str(part["tool_name"]), text, set(_UUID.findall(f"{text} {asked}"))))
    google = await google_places(conn, set().union(*(r[2] for r in results)) if results else set())
    found: set[str] = set()
    hours: set[str] = set()
    for tool, text, pids in results:
        if not pids & google:
            continue
        if tool == "map_search":
            for m in _MAP_LINE.finditer(text):
                line = m["line"]
                named = next((n for p, n in names.items() if p == m["id"]), None)
                found |= set(_map_address(line, named))
                _numbers(found, hours, line.split("listed as:")[0])
                for listed in _LISTED_HOURS.findall(line):
                    _times(found, hours, listed)
        elif tool == "place_details":
            for rx in (_ADDRESS, _PHONE):
                found |= {m.strip() for m in rx.findall(text)}
            _numbers(found, hours, "\n".join(ln for ln in text.splitlines() if not ln.startswith("Hours")))
            for line in _HOURS_LINES.findall(text):
                _times(found, hours, line)
        elif tool == "open_at":
            for until in _UNTIL.findall(text):
                _times(found, hours, until)
    return Values(frozenset(v for v in found if v), frozenset(hours))


def read_values(places: "Iterable[ProviderPlace]") -> Values:
    """The values of the Google places a turn read without a tool (the briefing's): the address, phone,
    rating, review count and opening and closing times, in the formats a reply writes them."""
    found: set[str] = set()
    hours: set[str] = set()
    for place in places:
        if place.provider != "google":
            continue
        found |= {v.strip() for v in (place.address, place.phone) if v}
        if place.rating is not None:
            found |= {str(place.rating), str(place.rating).replace(".", ",")}
        if place.rating_count is not None:
            n = place.rating_count
            found |= {str(n), f"{n:,}", f"{n:,}".replace(",", ".")}
        times = [t for p in place.weekly + place.current for t in (p.open, p.close) if t]
        _times(found, hours, " ".join(times))
    return Values(frozenset(v for v in found if v), frozenset(hours))


_NUMERIC_START = r"(?<![\w.,:])"
_NUMERIC_END = r"(?!\w|[.,:]\d)"


def _valued(values: Values) -> Callable[[str], str]:
    """Text with each of the turn's Google values (a whole token only: "4.5" is not in "14.55") as the fact
    mark; a bare hour only where it stands as one (not before a currency sign or a percent)."""
    literals = [
        re.compile(
            (_NUMERIC_START if v[0].isdigit() else r"(?<!\w)")
            + re.escape(v)
            + (_NUMERIC_END if v[-1].isalnum() else "")
        )
        for v in sorted(values.literals, key=lambda v: (-len(v), v))
    ]
    bare = (
        re.compile(
            rf"(?<![\w.,:\u20ac$\u00a3#]){_alt(values.hours)}{_NUMERIC_END}(?!\s*[\u20ac$\u00a3%\u00b0])"
        )
        if values.hours
        else None
    )

    def valued(text: str) -> str:
        for pattern in literals:
            text = pattern.sub(FACT_MARK, text)
        return bare.sub(FACT_MARK, text) if bare else text

    return valued


def _alt(hours: frozenset[str]) -> str:
    return "(?:" + "|".join(re.escape(h) for h in sorted(hours, key=lambda h: (-len(h), h))) + ")"


def mask_values(text: str, values: Values) -> str:
    """`text` with the turn's Google values as the fact mark (see `_valued`)."""
    return _valued(values)(text)


def _unnamer(named: dict[str, str], google: set[str]) -> Callable[[str], str]:
    """Text with each Google place's name (as this turn knew it) replaced by its place's mark."""
    marks = sorted(
        ((name, mark_place(pid)) for pid, name in named.items() if pid in google and len(name.strip()) >= 2),
        key=lambda m: -len(m[0]),
    )
    patterns = [(re.compile(rf"(?<!\w){re.escape(name)}(?!\w)"), mark) for name, mark in marks]

    def unnamed(text: str) -> str:
        for pattern, mark in patterns:
            text = pattern.sub(mark, text)
        return text

    return unnamed


async def keepable_model(
    conn: AsyncConnection, messages: list[Any], names: dict[str, str], values: Values | None = None
) -> list[Any]:
    """A turn's model messages (`brain.history.kept`, as JSON) as the server keeps them (D-183): a result of
    a tool that reads places from Google is its places' ids in order (`KEPT_RESULT`), and one that names no
    place by its id (a travel time, where the user is: Google's when Google answered) is its receipt
    (`KEPT_NONE`); every other text has each Google place's name as its mark. The full results lived only in
    the running turn: a later turn reads a place again with place_details (or calls the tool again). The
    model's own text parts also hold none of the turn's Google values (`values`, see `turn_values`)."""
    found: dict[str, None] = dict.fromkeys(names)
    unplaced = False  # a GOOGLE_TOOLS result that names no place by its id
    for message in messages:
        for part in message.get("parts") or [] if isinstance(message, dict) else []:
            if isinstance(part, dict) and part.get("part_kind") == "tool-return":
                pids = _UUID.findall(_text_of(part.get("content")))
                found |= dict.fromkeys(pids)
                unplaced = unplaced or (not pids and str(part.get("tool_name") or "") in GOOGLE_TOOLS)
    google = await google_places(conn, found)
    if not google and not unplaced:
        return messages
    unnamed = _unnamer(names, google)
    names_of = [n for pid, n in names.items() if pid in google and len(n.strip()) >= 2]
    out = copy.deepcopy(messages)
    for message in out:
        for part in message.get("parts") or [] if isinstance(message, dict) else []:
            if not (isinstance(part, dict) and part.get("part_kind") == "tool-return"):
                continue
            tool = str(part.get("tool_name") or "")
            text = _text_of(part.get("content"))
            if tool not in GOOGLE_TOOLS:
                continue
            pids = _UUID.findall(text)
            ids = [pid for pid in dict.fromkeys(pids) if pid in google]
            if ids or not pids or any(n in text for n in names_of):
                places = "; ".join(f"{i}. {mark_place(pid)}" for i, pid in enumerate(ids, start=1))
                part["content"] = (KEPT_RESULT.format(tool=tool, places=places) if ids
                                   else KEPT_NONE.format(tool=tool))  # fmt: skip
    out = _walk(out, unnamed)
    if values is not None:
        valued = _valued(values)
        for message in out:
            for part in message.get("parts") or [] if isinstance(message, dict) else []:
                if (
                    isinstance(part, dict)
                    and part.get("part_kind") == "text"
                    and isinstance(part.get("content"), str)
                ):
                    part["content"] = valued(part["content"])
    return out


def _text_of(content: Any) -> str:
    return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, default=str)


# a findings row's or a seen place's facts that are Google's (D-183): never kept
_ROW_FACTS = ("rating", "open", "price", "lat", "lon")
_SEEN_FACTS = ("rating", "rating_count", "open_now", "price_level")


async def keepable_findings(
    conn: AsyncConnection, found: dict[str, Any], names: dict[str, str]
) -> dict[str, Any]:
    """A research turn's findings (`brain.findings.kept`) as the server keeps them (D-183): pisa's own text
    (its why, pros and cons, checks, the pages and guides it read); of a Google place its id, never Google's
    name, rating, hours, price or review text."""
    named = dict(names)
    for row in [*(found.get("shown") or []), *(found.get("seen") or [])]:
        if isinstance(row, dict) and row.get("place_id") and row.get("name"):
            named.setdefault(str(row["place_id"]), str(row["name"]))
    google = await google_places(conn, named)
    if not google:
        return found
    kept = copy.deepcopy(found)
    for row in kept.get("shown") or []:
        if str(row.get("place_id")) in google:
            for k in _ROW_FACTS:
                row.pop(k, None)
            if (row.get("open_at_asked") or {}).get("source") == "map":
                row.pop("open_at_asked")
    for row in kept.get("seen") or []:
        if str(row.get("place_id")) in google:
            row |= {k: None for k in _SEEN_FACTS if k in row}
    reviews = kept.get("reviews")
    if isinstance(reviews, dict):  # place_details' text: Google's hours and reviews
        kept["reviews"] = {pid: text for pid, text in reviews.items() if pid not in google}
    return _walk(kept, _unnamer(named, google))


def _marked(frames: list[dict[str, Any]]) -> list[str]:
    """The place ids the kept frames mark (Google places, to read again), in order."""
    found: dict[str, None] = {}

    def note(text: str) -> str:
        for pid in _MARKED.findall(text):
            found[pid] = None
        return text

    _walk(frames, note)
    return list(found)


async def _names_again(
    pids: list[str], places: "PlacesService | None", lang: str, read: dict[str, Any]
) -> tuple[dict[str, str], dict[str, str | None]]:
    """Each marked place's name read again from Google (`read`: this request's reads, by place id; None for
    a place that couldn't be read), else its label; and that label's Google Maps link."""
    names: dict[str, str] = {}
    links: dict[str, str | None] = {}
    for pid in pids:
        if pid not in read:
            facts = None
            if places is not None:
                try:
                    facts = await places.fresh(uuid.UUID(pid))
                except PisaError:  # a place gone since: its label
                    facts = None
            read[pid] = facts
        facts = read[pid]
        if facts is not None and facts.get("name"):
            names[pid], links[pid] = str(facts["name"]), None
        else:
            read[pid] = None
            label, link = await _unread(places, pid, lang)
            names[pid], links[pid] = label, link
    return names, links


def _named_again(text: str, names: dict[str, str]) -> str:
    return _MARKED.sub(lambda m: names.get(m.group(1), m.group(0)), text)


async def _text_again(text: str, places: "PlacesService | None", lang: str, read: dict[str, Any]) -> str:
    """A kept reply with each place's mark named again (see `_names_again`)."""
    pids = list(dict.fromkeys(_MARKED.findall(text)))
    if pids:
        names, _ = await _names_again(pids, places, lang, read)
        text = _named_again(text, names)
    return text.replace(FACT_MARK, ON_THE_CARD.get(lang, ON_THE_CARD["en-US"]))


async def _shown_again(
    frames: list[dict[str, Any]], places: "PlacesService | None", lang: str, read: dict[str, Any]
) -> list[dict[str, Any]]:
    """The kept frames in the shape they were sent: each Google place read again from Google (`read`: this
    request's reads, by place id), else its label and its Google Maps link."""
    pids = _marked(frames)
    if not pids:
        return frames
    names, links = await _names_again(pids, places, lang, read)
    out = copy.deepcopy(frames)
    for frame in out:
        data = frame.get("data")
        if not isinstance(data, dict):
            continue
        if frame.get("kind") == "places":
            for item in data.get("places") or []:
                pid = _mark_of(item.get("name"))
                if pid is None:
                    continue
                facts = read.get(pid)
                if facts is not None:
                    change = facts.get("next_change")
                    item |= {k: v for k, v in {
                        "rating": facts["rating"], "rating_count": facts["rating_count"],
                        "open_now": facts["open_now"], "price_level": facts["price_level"],
                        "lat": facts["lat"], "lon": facts["lon"], "photo_count": facts["photo_count"],
                        "closes_at": change if facts["open_now"] is True else None,
                        "opens_at": change if facts["open_now"] is False else None,
                    }.items() if k in item}  # fmt: skip
                elif links.get(pid):
                    sources = list(item.get("sources") or [])[: _SOURCES_MAX - 1]
                    item["sources"] = [*sources, {"title": names[pid][:120], "url": links[pid]}]
        elif frame.get("kind") == "compare":
            criteria = [compare_criterion(c) for c in data.get("criteria") or []]
            for row in data.get("rows") or []:
                pid = _mark_of(row.get("name"))
                facts = read.get(pid) if pid else None
                if facts is not None:
                    row["cells"] = [
                        compare_cell(fact, facts, "here") if fact in _GOOGLE_CRITERIA else cell
                        for fact, cell in zip(criteria, row.get("cells") or [], strict=False)
                    ]
        for block in data.get("blocks") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "findings":
                for row in block.get("rows") or []:
                    pid = _mark_of(row.get("name"))
                    facts = read.get(pid) if pid else None
                    if facts is None:
                        continue
                    cells = facts_cells(facts, lang)
                    row |= {k: cells[k] for k in ("rating", "price") if cells[k]}
                    if facts.get("open_now") is not None and "open_at_asked" not in row:
                        row["open_at_asked"] = {"ok": facts["open_now"], "source": "map"} | (
                            {"hours": cells["open"]} if cells["open"] else {}
                        )
                    if facts.get("lat") is not None and facts.get("lon") is not None:
                        row["lat"], row["lon"] = float(facts["lat"]), float(facts["lon"])
            elif block.get("type") == "map":
                pins = []
                for pin in block.get("pins") or []:
                    pid = _mark_of(pin.get("name"))
                    facts = read.get(pid) if pid else None
                    if pid is not None and "lat" not in pin:
                        if facts is None or facts.get("lat") is None or facts.get("lon") is None:
                            continue  # no position to pin
                        pin = {**pin, "lat": float(facts["lat"]), "lon": float(facts["lon"])}
                    pins.append(pin)
                block["pins"] = pins
            elif _is_table_of_facts(block):
                for cells in block.get("rows") or []:
                    pid = _mark_of(cells[0]) if cells else None
                    facts = read.get(pid) if pid else None
                    if facts is None:
                        continue
                    filled = facts_cells(facts, lang)
                    for i, key in _TABLE_FACTS.items():
                        if i < len(cells):
                            cells[i] = filled[key]
    return _walk(out, lambda text: _named_again(text, names))


def _mark_of(value: Any) -> str | None:
    """The place id a kept name marks (None for a name that isn't a mark)."""
    found = _MARKED.search(str(value or ""))
    return found.group(1) if found else None


async def _unread(places: "PlacesService | None", pid: str, lang: str) -> tuple[str, str | None]:
    if places is None:
        return unread_label(lang), None
    try:
        return await places.unread(uuid.UUID(pid), lang)
    except PisaError:  # a place gone since: pisa's label, no link
        return unread_label(lang), None


def first_line(text: str) -> str:
    """The user's first words on one line, at most 80 characters (the last one an ellipsis when cut)."""
    one = " ".join(text.split())
    return one if len(one) <= FIRST_LINE else one[: FIRST_LINE - 1].rstrip() + "…"


async def conversations(
    conn: AsyncConnection, device_id: uuid.UUID, limit: int, before: uuid.UUID | None
) -> tuple[list[dict[str, Any]], uuid.UUID | None]:
    """The device's conversations that hold a message, newest first (by their newest message, then id): a page
    of `limit` after the conversation `before`, and the cursor of the next page (None at the end)."""
    rows = await (
        await conn.execute(
            "SELECT c.id, c.started_at, c.last_message_at, "
            "(SELECT m.content FROM messages m WHERE m.conversation_id = c.id AND m.role = 'user' "
            " ORDER BY m.created_at, m.id LIMIT 1), "
            "(SELECT count(*) FROM messages m WHERE m.conversation_id = c.id AND m.role = 'user') "
            "FROM conversations c WHERE c.device_id = %s "
            "AND EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id = c.id) "
            "AND (%s::uuid IS NULL OR (c.last_message_at, c.id) < "
            " (SELECT b.last_message_at, b.id FROM conversations b WHERE b.id = %s AND b.device_id = %s)) "
            "ORDER BY c.last_message_at DESC, c.id DESC LIMIT %s",
            (device_id, before, before, device_id, limit + 1),
        )
    ).fetchall()
    items = [
        {"id": r[0], "started_at": r[1], "last_at": r[2], "first_line": first_line(r[3] or ""),
         "turn_count": int(r[4])}
        for r in rows[:limit]
    ]  # fmt: skip
    return items, (items[-1]["id"] if len(rows) > limit else None)


async def turns(
    conn: AsyncConnection,
    device_id: uuid.UUID,
    conversation_id: uuid.UUID,
    limit: int,
    before: int | None,
    *,
    places: "PlacesService | None" = None,
) -> tuple[list[dict[str, Any]], int | None] | None:
    """The newest `limit` messages of the device's conversation older than message `before`, oldest first, and
    the cursor for the page before them (None at the start); None when the device has no such conversation.
    What a turn showed of a Google place, and the place its reply named, is read again from Google through
    `places` (see the module)."""
    found = await (
        await conn.execute(
            "SELECT 1 FROM conversations WHERE id = %s AND device_id = %s", (conversation_id, device_id)
        )
    ).fetchone()
    if found is None:
        return None
    rows = await (
        await conn.execute(
            "SELECT id, role, content, created_at, spoken, shown, lang FROM messages "
            "WHERE conversation_id = %s AND (%s::bigint IS NULL OR id < %s) "
            "ORDER BY created_at DESC, id DESC LIMIT %s",
            (conversation_id, before, before, limit + 1),
        )
    ).fetchall()
    page = rows[:limit][::-1]
    read: dict[str, Any] = {}  # each place read once a page
    out = [
        {"id": r[0], "role": r[1], "text": await _text_again(r[2], places, r[6] or "en-US", read),
         "at": r[3], "spoken": r[4],
         "shown": [{"ref": None, "data": None} | f
                   for f in await _shown_again(r[5] or [], places, r[6] or "en-US", read)]}
        for r in page
    ]  # fmt: skip
    return out, (out[0]["id"] if len(rows) > limit else None)
