"""The fixed, synthetic queries (queries.json): three cities, seven kinds, an English phrasing and an
optional Italian one. Never a user's words."""

import json
from dataclasses import dataclass
from pathlib import Path

QUERIES_PATH = Path(__file__).with_name("queries.json")
MAX_QUERIES = 100  # a run never asks for more, whatever the file says


class TooManyQueries(ValueError):
    pass


@dataclass(frozen=True)
class Query:
    id: str
    city: str
    kind: str
    lang: str
    text: str
    centre: tuple[float, float]


def load_queries(path: Path | None = None, *, with_italian: bool = False) -> list[Query]:
    """The queries of the file: the English phrasing, and with `with_italian` the Italian one too."""
    data = json.loads((path or QUERIES_PATH).read_text(encoding="utf-8"))
    cities = data["cities"]
    found = [
        Query(
            q["id"], q["city"], q["kind"], q["lang"], q["text"],
            (float(cities[q["city"]]["lat"]), float(cities[q["city"]]["lon"])),
        )
        for q in data["queries"]
        if with_italian or q["lang"] == "en"
    ]  # fmt: skip
    if len(found) > MAX_QUERIES:
        raise TooManyQueries(f"{len(found)} queries; at most {MAX_QUERIES} a run")
    return found


def radius_m(path: Path | None = None) -> int:
    return int(json.loads((path or QUERIES_PATH).read_text(encoding="utf-8"))["radius_m"])
