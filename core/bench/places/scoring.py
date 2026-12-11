"""The scores, computed in memory: overlap with Google's results and field completeness.

Overlap: a result of another provider is the same place as one of Google's when it lies within 75 m and the
names match fuzzily (names folded to lowercase letters and digits without accents; then either their
difflib similarity is at least 0.75, or all the words of the shorter name, at least 4 letters in all, are
words of the other: "Gilli" and "Caffe Gilli"). Each Google place is matched at most once, to the closest
name among the candidates. Recall is the share of Google's results found; precision, the share of the
provider's results that are in Google's.
"""

import math
import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher

MATCH_M = 75.0
NAME_RATIO = 0.75
FIELDS = ("hours", "phone", "website", "photos", "reviews")


@dataclass(frozen=True)
class Result:
    """One place a provider answered. In memory only: the name and the point are never written."""

    provider_id: str
    name: str = field(repr=False)
    lat: float | None = field(repr=False)
    lon: float | None = field(repr=False)
    hours: bool = False
    phone: bool = False
    website: bool = False
    photos: bool = False
    reviews: bool = False


@dataclass(frozen=True)
class Overlap:
    pairs: list[tuple[str, str]]  # (the provider's id, Google's id)
    of_google: int
    of_other: int

    @property
    def recall(self) -> float | None:
        return round(len(self.pairs) / self.of_google, 3) if self.of_google else None

    @property
    def precision(self) -> float | None:
        return round(len(self.pairs) / self.of_other, 3) if self.of_other and self.of_google else None


def metres(a: tuple[float, float], b: tuple[float, float]) -> float:
    (la1, lo1), (la2, lo2) = a, b
    p1, p2 = math.radians(la1), math.radians(la2)
    h = (
        math.sin((p2 - p1) / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lo2 - lo1) / 2) ** 2
    )
    return 2 * 6_371_000 * math.asin(math.sqrt(h))


def _fold(name: str) -> str:
    plain = unicodedata.normalize("NFKD", name.casefold())
    return " ".join(
        re.sub(r"[^a-z0-9]+", " ", "".join(c for c in plain if not unicodedata.combining(c))).split()
    )


def name_score(a: str, b: str) -> float:
    """0..1: 1 when one name's words are all in the other's, else the similarity of the folded names."""
    fa, fb = _fold(a), _fold(b)
    if not fa or not fb:
        return 0.0
    wa, wb = set(fa.split()), set(fb.split())
    small, big = (wa, wb) if len(wa) <= len(wb) else (wb, wa)
    if small <= big and len("".join(small)) >= 4:
        return 1.0
    return SequenceMatcher(None, fa, fb).ratio()


def overlap(google: list[Result], other: list[Result]) -> Overlap:
    taken: set[str] = set()
    pairs: list[tuple[str, str]] = []
    for g in google:
        if g.lat is None or g.lon is None:
            continue
        best: tuple[float, Result] | None = None
        for o in other:
            if o.provider_id in taken or o.lat is None or o.lon is None:
                continue
            if metres((g.lat, g.lon), (o.lat, o.lon)) > MATCH_M:
                continue
            score = name_score(g.name, o.name)
            if score >= NAME_RATIO and (best is None or score > best[0]):
                best = (score, o)
        if best is not None:
            taken.add(best[1].provider_id)
            pairs.append((best[1].provider_id, g.provider_id))
    return Overlap(pairs, len(google), len(other))


def completeness(results: list[Result]) -> dict[str, float | None]:
    """The share of the results that have each field, and the mean of the five; None when no results."""
    if not results:
        return {**dict.fromkeys(FIELDS), "mean": None}
    shares = {f: round(sum(getattr(r, f) for r in results) / len(results), 3) for f in FIELDS}
    return {**shares, "mean": round(sum(shares.values()) / len(FIELDS), 3)}
