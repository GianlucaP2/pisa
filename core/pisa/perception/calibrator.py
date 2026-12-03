"""The calibrator at the prior (stage 0's A6, spec 7's M6 row, T6.1): how often an edge of a given shape is
right, measured on synthetic lives, as a table the question manager reads for value.

**A shape** is (sense, route, grade) of an edge: the sense of the observation it was first read from (the
earliest capture among its supports' observations, then the observation id), the strongest route its counting
supports give it (`route_of`: `owner`, `key`, a structure route of code's corroboration pass such as `thread`
or `party_key`, `structure`, `code` for code's own evidence such as a field map's, else `model`), and its
grade. A proposed `same_as` has the route `merge`.

**The table** is data, `catalog/calibration.toml`, written by the simulator's fitting command
(`python -m pisa_sim calibrate`) from the edges of a train pack against gold: per shape, how many edges gold
holds (`yes`) and how many it does not (`no`). It is never fitted on a held-out pack and never edited by hand.

**The reads.** `precision(shape)` is the mean of the Beta posterior Beta(yes + a, no + b) under the file's
prior (a, b): the question manager's estimate of how often a shape's edge is right (an unmeasured shape reads
the prior's mean, 0.5). `precision_lb(shape)` is its `quantile` (default 0.05), a one-sided lower bound: what
a measured lift would need (stage 0's A6), which this version never makes. A shape
with fewer than `min_sample` edges pools: (sense, route, grade) -> (route, grade) -> (grade) -> no data, which
gives the prior's own bound.

**It never changes a grade** (A-9: no calibrated lift in this version). Grades change only by structure, key
or the owner (`store.grade`); this module reads nothing from the store and writes nothing. A shape's precision
only orders the questions the manager may ask (`store.questions`).
"""

import math
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from pisa.catalog.loader import BUILTIN_ROOT

CALIBRATION_FILE = BUILTIN_ROOT / "calibration.toml"
FORMAT = "calibration-1"
ROUTE_ORDER = ("owner", "key")  # then a structure route, `structure`, `code`, `model`


@dataclass(frozen=True)
class Shape:
    sense: str
    route: str
    grade: str


@dataclass(frozen=True)
class Table:
    counts: Mapping[Shape, tuple[int, int]] = field(default_factory=dict)  # shape -> (yes, no)
    min_sample: int = 20
    quantile: float = 0.05
    prior: tuple[float, float] = (1.0, 1.0)

    def pooled(self, shape: Shape) -> tuple[int, int]:
        """The counts the bound rests on: the shape's own, else the first pool with `min_sample` edges."""
        levels = (
            lambda s: s == shape,
            lambda s: (s.route, s.grade) == (shape.route, shape.grade),
            lambda s: s.grade == shape.grade,
        )
        for match in levels:
            yes = sum(c[0] for s, c in self.counts.items() if match(s))
            no = sum(c[1] for s, c in self.counts.items() if match(s))
            if yes + no >= self.min_sample:
                return yes, no
        return 0, 0

    def precision(self, shape: Shape) -> float:
        """The posterior mean of the shape's precision (pooled as `pooled`): the question manager's read."""
        yes, no = self.pooled(shape)
        return (yes + self.prior[0]) / (yes + no + self.prior[0] + self.prior[1])

    def precision_lb(self, shape: Shape) -> float:
        yes, no = self.pooled(shape)
        return beta_quantile(self.quantile, yes + self.prior[0], no + self.prior[1])


def route_of(kinds_routes: Sequence[tuple[str, str | None, str]]) -> str:
    """The strongest route among an edge's counting supports, each (kind, route, added_by)."""
    kinds = {k for k, _, _ in kinds_routes}
    if "owner" in kinds:
        return "owner"
    if "key_match" in kinds:
        return "key"
    routes = sorted({r for k, r, _ in kinds_routes if k == "structure" and r})
    if routes:
        return routes[0]
    if "structure" in kinds:
        return "structure"
    if any(k == "evidence" and by == "code" for k, _, by in kinds_routes):
        return "code"
    return "model"


def load(path: Path = CALIBRATION_FILE) -> Table:
    """The table, checked: its format, positive prior and sample, a quantile in (0, 1), counts >= 0."""
    doc = tomllib.loads(path.read_text(encoding="utf-8"))
    if doc.get("format") != FORMAT:
        raise ValueError("calibration_format")
    prior = doc.get("prior", {})
    a, b = float(prior.get("yes", 1.0)), float(prior.get("no", 1.0))
    q = float(doc.get("quantile", 0.05))
    m = int(doc.get("min_sample", 20))
    if a <= 0 or b <= 0 or not 0 < q < 1 or m < 1:
        raise ValueError("calibration_invalid")
    counts: dict[Shape, tuple[int, int]] = {}
    for row in doc.get("shape", []):
        yes, no = int(row["yes"]), int(row["no"])
        if yes < 0 or no < 0:
            raise ValueError("calibration_invalid")
        counts[Shape(str(row["sense"]), str(row["route"]), str(row["grade"]))] = (yes, no)
    return Table(counts, m, q, (a, b))


# -- the Beta quantile, standard library only ------------------------------------------------------------


def _floor(v: float) -> float:
    return v if abs(v) > 1e-300 else 1e-300


def _betacf(a: float, b: float, x: float) -> float:
    """The continued fraction of the incomplete beta function (modified Lentz)."""
    tiny = 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 300):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = _floor(1.0 + aa / c)
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = _floor(1.0 + aa / c)
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-12:
            break
    return h


def beta_cdf(x: float, a: float, b: float) -> float:
    """The regularized incomplete beta function I_x(a, b)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    ln = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x)
    front = math.exp(ln)
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def beta_quantile(q: float, a: float, b: float) -> float:
    """The x with I_x(a, b) = q, by bisection (to 1e-9)."""
    lo, hi = 0.0, 1.0
    for _ in range(60):
        mid = (lo + hi) / 2
        if beta_cdf(mid, a, b) < q:
            lo = mid
        else:
            hi = mid
    return round((lo + hi) / 2, 9)


__all__ = ["CALIBRATION_FILE", "Shape", "Table", "beta_cdf", "beta_quantile", "load", "route_of"]
