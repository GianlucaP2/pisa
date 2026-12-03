"""The gate of `perception.cards` (D18) stays shut in what ships. `PERCEPTION_CARDS` is False
and never changes; `Runtime.cards` starts as that constant and is the one seam a test server opens (the
simulator's `test-server`: `sim/` never ships). Nothing in `core/pisa` opens it, and no setting or environment
variable can."""

import re
from pathlib import Path
from typing import Any

from pisa.domain import protocol_versions as versions

PISA = Path(__file__).resolve().parents[1] / "pisa"
SEAM = {PISA / "services" / "runtime.py"}  # the field and its default
CONSTANT = {PISA / "domain" / "protocol_versions.py"}


def sources() -> list[Path]:
    return sorted(p for p in PISA.rglob("*.py"))


def test_the_shipped_constant_is_closed() -> None:
    assert versions.PERCEPTION_CARDS is False


def test_the_runtime_starts_with_the_gate_the_release_ships(client: Any) -> None:
    runtime = client.app.state.runtime
    runtime.enabled = frozenset({"perception"})
    assert runtime.cards is versions.PERCEPTION_CARDS is False
    ids = [f["id"] for f in client.get("/v1/server").json()["features"]]
    assert "perception" in ids and "perception.cards" not in ids


def test_only_the_runtime_reads_the_constant() -> None:
    read = [p for p in sources() if "PERCEPTION_CARDS" in p.read_text() and p not in SEAM | CONSTANT]
    assert read == [], [p.relative_to(PISA).as_posix() for p in read]


def test_no_file_under_core_sets_the_gate() -> None:
    sets = re.compile(
        r"\.cards\s*=(?!=)|\bcards\s*=\s*True\b|\bcards\s*:\s*bool\s*=\s*True\b|setattr\([^)]*[\"']cards[\"']"
    )
    found = [
        f"{p.relative_to(PISA).as_posix()}: {line.strip()}"
        for p in sources()
        for line in p.read_text().splitlines()
        if sets.search(line) and p not in SEAM
    ]
    assert found == [], found


def test_no_setting_or_environment_variable_opens_it() -> None:
    from pisa.settings import PerceptionSettings, Settings

    for model in (Settings, PerceptionSettings):
        assert not [n for n in model.model_fields if "cards" in n], model
    assert not [p for p in sources() if re.search(r"environ[^\n]*cards|getenv\([^)]*cards", p.read_text())]
