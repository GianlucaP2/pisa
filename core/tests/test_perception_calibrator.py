"""The calibrator at the prior (`pisa.perception.calibrator`, T6.1): the Beta quantile against closed forms,
the pooling of a thin shape, the route of an edge's supports, the catalog's table, and that it reads and
writes no store (A-9: it never changes a grade)."""

import ast
import math
from pathlib import Path

import pytest

from pisa.perception import calibrator as cal


@pytest.mark.parametrize("q", [0.01, 0.05, 0.5, 0.9])
@pytest.mark.parametrize("a", [1.0, 2.0, 7.5])
def test_the_beta_quantile_matches_the_closed_form(q: float, a: float) -> None:
    # Beta(a, 1): CDF x^a, so the quantile is q^(1/a); Beta(1, b): 1 - (1 - q)^(1/b)
    assert cal.beta_quantile(q, a, 1.0) == pytest.approx(q ** (1 / a), abs=1e-7)
    assert cal.beta_quantile(q, 1.0, a) == pytest.approx(1 - (1 - q) ** (1 / a), abs=1e-7)


def test_the_cdf_is_symmetric_and_monotone() -> None:
    assert cal.beta_cdf(0.5, 4, 4) == pytest.approx(0.5)
    xs = [i / 20 for i in range(21)]
    ys = [cal.beta_cdf(x, 3.2, 11.0) for x in xs]
    assert ys == sorted(ys) and ys[0] == 0.0 and ys[-1] == 1.0
    assert cal.beta_cdf(0.3, 2, 5) + cal.beta_cdf(0.7, 5, 2) == pytest.approx(1.0)


def test_a_thin_shape_pools_then_falls_back_to_the_prior() -> None:
    mail_key = cal.Shape("mail", "key", "confirmed")
    chat_key = cal.Shape("chat", "key", "confirmed")
    table = cal.Table({mail_key: (40, 0), chat_key: (2, 1)}, min_sample=20)
    assert table.pooled(mail_key) == (40, 0)
    assert table.pooled(chat_key) == (42, 1)  # (route, grade) pool
    assert table.pooled(cal.Shape("photo", "model", "confirmed")) == (42, 1)  # (grade) pool
    assert table.pooled(cal.Shape("mail", "model", "hypothesis")) == (0, 0)
    assert table.precision(cal.Shape("x", "y", "hypothesis")) == 0.5
    assert table.precision_lb(cal.Shape("x", "y", "hypothesis")) == pytest.approx(0.05)
    lb = table.precision_lb(mail_key)
    assert lb == pytest.approx(0.05 ** (1 / 41), abs=1e-7) and lb < table.precision(mail_key)


def test_the_route_is_the_strongest_counting_support() -> None:
    assert cal.route_of([("evidence", None, "model"), ("owner", None, "owner")]) == "owner"
    assert cal.route_of([("evidence", None, "model"), ("key_match", None, "code")]) == "key"
    assert cal.route_of([("structure", "thread", "code"), ("structure", "party_key", "code")]) == "party_key"
    assert cal.route_of([("structure", None, "code")]) == "structure"
    assert cal.route_of([("evidence", None, "code")]) == "code"
    assert cal.route_of([("evidence", None, "model")]) == "model"


def test_the_catalog_table_loads_and_a_bad_one_is_refused(tmp_path: Path) -> None:
    table = cal.load()
    assert table.min_sample >= 1 and 0 < table.quantile < 1
    assert all(y >= 0 and n >= 0 for y, n in table.counts.values())
    bad = tmp_path / "c.toml"
    bad.write_text('format = "calibration-1"\nquantile = 1.5\n', encoding="utf-8")
    with pytest.raises(ValueError, match="calibration_invalid"):
        cal.load(bad)
    bad.write_text('format = "other"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="calibration_format"):
        cal.load(bad)


def test_it_never_reaches_the_store() -> None:
    """A-9: the calibrator only orders questions. It imports nothing that writes or reads the graph."""
    tree = ast.parse(Path(cal.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module:
            imported.add(n.module)
        elif isinstance(n, ast.Import):
            imported |= {a.name for a in n.names}
    assert not {m for m in imported if m and ("store" in m or "psycopg" in m)}
    assert math.isclose(cal.beta_quantile(0.5, 3, 3), 0.5, abs_tol=1e-7)
