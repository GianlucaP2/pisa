"""A map fact is said only when something trusted has it. Pure rules, no I/O.

A turn in 0.1.20 named "the nearest" place, its street and a distance in metres with no tool result
behind any of it. The patterns are over pisa's own reply text.

A map fact is a distance, a travel time (a duration with a travel word, or one said as how far: "è a 5
minuti") or a "the nearest" sentence; any other duration, and a place's name, are not checked. Questions and
offers are checked as statements are; only a negation that covers the fact exempts it.

A distance or a travel time is backed by a number of the same kind (metres, or minutes) in one of the trusted
sources: the turn's map results, their records read this turn, pisa's stored replies (each checked before it
was stored) or their own words and labels. Mail, pages, reviews, research and drawings are none of these.
"""

import re
from dataclasses import dataclass

from pisa.domain.claims import clauses, without_clauses

# the turn's tools that answer from the map
MAP_TOOLS = frozenset(
    {"map_search", "place_details", "open_at", "travel_time", "walk_times", "detour", "where_am_i",
     "show_places", "show_place", "compare_places", "start_navigation", "nearest_pharmacy", "next_departures",
     "airport_departure", "plan_options"}
)  # fmt: skip
# the turn's tools that read their own records
RECORD_TOOLS = frozenset(
    {"get_tasks", "get_plan", "get_agenda", "what_now", "what_did_i_do", "walk_recap", "replan", "recall",
     "my_intentions", "list_place_notes", "about_person", "low_priority_list", "list_documents",
     "health_summary", "get_briefing", "close_day"}
)  # fmt: skip
# in a place's details, what follows the map's facts: Google's reviews and pisa's research of the web
_NOT_THE_MAP = re.compile(r"\n(?:Review \(|pisa's web research:).*", re.DOTALL)


def trusted(tool: str, result: str) -> tuple[str, str]:
    """(the map facts, the records) a tool's result may back; ("", "") for any other tool."""
    if tool in MAP_TOOLS:
        return _NOT_THE_MAP.sub("", result), ""
    return "", result if tool in RECORD_TOOLS else ""


@dataclass(frozen=True)
class Sources:
    mapped: str = ""  # this turn's map results
    records: str = ""  # their records and labels read this turn
    replies: str = ""  # pisa's stored replies in this conversation
    words: str = ""  # what they said themselves in it, and their labels


# pisa's own spelled numbers (its reply text: never a list of their words)
_SPELLED = {
    "un": 1, "uno": 1, "due": 2, "tre": 3, "quattro": 4, "cinque": 5, "sei": 6, "sette": 7, "otto": 8,
    "nove": 9, "dieci": 10, "quindici": 15, "venti": 20, "trenta": 30, "cinquanta": 50, "cento": 100,
    "trecento": 300, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "fifteen": 15, "twenty": 20, "thirty": 30,
}  # fmt: skip
_DISTANCES = {
    "m": 1.0, "metro": 1.0, "metri": 1.0, "meter": 1.0, "meters": 1.0, "metre": 1.0, "metres": 1.0,
    "km": 1000.0, "chilometro": 1000.0, "chilometri": 1000.0, "kilometer": 1000.0, "kilometers": 1000.0,
    "kilometre": 1000.0, "kilometres": 1000.0, "mile": 1609.0, "miles": 1609.0, "miglio": 1609.0,
    "miglia": 1609.0,
}  # fmt: skip
_DURATIONS = {
    "min": 1.0, "mins": 1.0, "minuto": 1.0, "minuti": 1.0, "minute": 1.0, "minutes": 1.0, "h": 60.0,
    "ora": 60.0, "ore": 60.0, "hour": 60.0, "hours": 60.0,
}  # fmt: skip
_UNITS = "|".join(sorted([*_DISTANCES, *_DURATIONS], key=len, reverse=True))
# "300 metri", "5-minute", "cinque minuti"; or a fixed way of saying a duration
_MEASURE = re.compile(
    rf"(?<![\w:.,])(?:(?P<half>mezz['\u2019]\s*ora|half\s+an\s+hour)"
    rf"|(?P<quarter>un\s+quarto\s+d['\u2019]\s*ora|a\s+quarter\s+of\s+an\s+hour)"
    rf"|(?P<number>\d+(?:[.,]\d+)*|(?:{'|'.join(_SPELLED)})\b)[\s-]*(?P<unit>{_UNITS})\b)",
    re.IGNORECASE,
)
_CLOCK = re.compile(r"\b(?:alle|dalle|le)\s+", re.IGNORECASE)  # "alle 9 ora di Roma" is a time of day
_TRAVEL = re.compile(
    r"\b(?:a\s+piedi|in\s+macchina|in\s+auto|in\s+bici(?:cletta)?|di\s+strada|di\s+distanza|da\s+qui|"
    r"on\s+foot|walk(?:ing)?|driv(?:e|ing)|by\s+car|away|from\s+here)\b",
    re.IGNORECASE,
)
# "è a 5 minuti", "si trova a circa 2 ore": "a" before a duration says how far it is
_AWAY = re.compile(r"(?:\bè|\bsono|\bsi\s+trova)\s+a\s+(?:(?:circa|about)\s+)?", re.IGNORECASE)
# a duration that is no way to go: a habit, a timer's or a reminder's, or how long before or after
_NOT_A_WAY = re.compile(
    r"\b(?:al\s+giorno|a\s+day|per\s+day|ogni|timer|sveglia|promemoria|alarm|reminder)\b", re.IGNORECASE
)
_LEAD_TIME = re.compile(r"\s*(?:prima|dopo|before|after)\b", re.IGNORECASE)
# "(7 with traffic)": the map's minutes with no unit of their own
_TRAFFIC = re.compile(r"(\d+) with traffic")
_NEAREST = re.compile(r"\b(?:più\s+vicin[oaie]|nearest|closest)\b", re.IGNORECASE)
# "the nearest" of what has a time (pisa's own words for it) is no map fact; a day or a clock time beside a
# place's name exempts nothing
_ABOUT_TIME = re.compile(
    r"\b(?:scadenz[ae]|appuntament[oi]|event[oi]|riunion[ei]|bollett[ae]|data|deadlines?|appointments?|"
    r"events?|meetings?|bills?|dates?)\b",
    re.IGNORECASE,
)
_NEGATION = re.compile(r"\b(?:non|not|never|mai|niente|nothing)\b|n['\u2019]t\b", re.IGNORECASE)
_HEDGE = re.compile(r"\b(?:circa|quasi|about|around)\b|~", re.IGNORECASE)
HEDGED, PLAIN = 0.15, 0.05  # how far a said number may be from the source's


def _number(text: str) -> float:
    if (spelled := _SPELLED.get(text.lower())) is not None:
        return float(spelled)
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+|\d{1,3}(?:,\d{3})+", text):  # "1.200", "1,200": thousands
        text = text.replace(".", "").replace(",", "")
    try:
        return float(text.replace(",", "."))
    except ValueError:  # a version, a date written with dots
        return -1.0


def _value(found: re.Match[str]) -> tuple[str, float]:
    """A measure's kind ("m" or "min") and its size in that unit."""
    if found["half"]:
        return "min", 30.0
    if found["quarter"]:
        return "min", 15.0
    unit = found["unit"].lower()
    if unit in _DISTANCES:
        return "m", _number(found["number"]) * _DISTANCES[unit]
    return "min", _number(found["number"]) * _DURATIONS[unit]


def _measures(text: str) -> list[re.Match[str]]:
    clocks = {m.end() for m in _CLOCK.finditer(text)}
    return [m for m in _MEASURE.finditer(text) if m.start() not in clocks]


def _values(text: str) -> dict[str, set[float]]:
    found: dict[str, set[float]] = {"m": set(), "min": set()}
    for measure in _measures(text):
        kind, size = _value(measure)
        found[kind].add(size)
    found["min"] |= {float(n) for n in _TRAFFIC.findall(text)}
    return found


def _negated_from(clause: str) -> int:
    """Where the clause's first negation ends: what comes after it is covered; past the clause with none."""
    found = _NEGATION.search(clause)
    return len(clause) + 1 if found is None else found.end()


def _unbacked(sentence: str, known: dict[str, set[float]]) -> set[int]:
    """The clauses (their places in `claims.clauses`) with a distance or a travel time that no known number
    of its kind backs."""
    parts = clauses(sentence)
    # "A piedi, sono 5 minuti": a clause of only travel words speaks for its neighbour
    bare = [bool(_TRAVEL.search(p)) and len(p.split()) <= 3 and not _measures(p) for p in parts]
    out: set[int] = set()
    for n, part in enumerate(parts):
        travels = bool(_TRAVEL.search(part)) or any(bare[max(n - 1, 0) : n + 2])
        away = {m.end() for m in _AWAY.finditer(part)}
        no_way = _NOT_A_WAY.search(part) is not None
        negated = _negated_from(part)
        slack = HEDGED if _HEDGE.search(part) else PLAIN
        for found in _measures(part):
            kind, size = _value(found)
            if kind == "min":
                how_far = travels or found.start() in away
                if not how_far or no_way or _LEAD_TIME.match(part, found.end()):
                    continue
            if found.start() >= negated:
                continue
            if not any(abs(size - real) <= slack * real for real in known[kind]):
                out.add(n)
    return out


def grounded(sentence: str, sources: Sources) -> str:
    """The sentence with no map fact the sources don't have: a "the nearest" sentence about a place with no
    distance behind it goes whole, an unbacked distance or travel time goes with its own clause. The sentence
    itself when all is backed, "" when nothing is left. Their words alone never back "the nearest"."""
    read = "\n".join([sources.mapped, sources.records, sources.replies])
    for part in [] if _ABOUT_TIME.search(sentence) else clauses(sentence):
        nearest = _NEAREST.search(part)
        if nearest and nearest.start() < _negated_from(part):
            if not (_values(read)["m"] or _values(sources.mapped)["min"]):
                return ""
            break  # what was read backs one, so it backs each
    unbacked = _unbacked(sentence, _values(f"{read}\n{sources.words}"))
    return without_clauses(sentence, unbacked) if unbacked else sentence


# said when nothing is left of a reply once its unbacked map facts are out: an offer, never a promise
NOT_CHECKED = {
    "it-IT": "Non l'ho ancora verificato sulla mappa: vuoi che controlli?",
    "en-US": "I haven't checked that on the map yet: shall I check?",
}
