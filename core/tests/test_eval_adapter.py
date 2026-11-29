"""The storyline eval's adapter (`scripts/eval/storylines_adapter.py`) feeds a dataset through the real
kernel: the cutter, the events call, the linker, the engine, the tasks, and the owner's chat words through the
chat tool. With `--fake` (a deterministic events model that answers with the labels' events) the auditor's
scorer (`scripts/eval/score.py`) must find no false close, no quote leakage, no unexplained transition and no
invented work. A few scenarios of the dataset (`tests/data/storylines_mini.jsonl`, synthetic): a sale with an
injected instruction and the owner's "I already shipped it", a booking cancelled in chat, a payment said in
chat, an answer by phone, an appointment moved out of order, two requests side by side."""

import argparse
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from tests.conftest import _admin_url  # pyright: ignore[reportPrivateUsage]

ROOT = Path(__file__).resolve().parents[2]
EVAL = ROOT / "scripts" / "eval"
MINI = Path(__file__).parent / "data" / "storylines_mini.jsonl"


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, EVAL / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_eval_adapter_oracle_plumbing(tmp_path: Path) -> None:
    admin = _admin_url()
    if admin is None:
        pytest.skip("PISA_TEST_ADMIN_URL not set: skipping database tests")
    adapter, score = load("storylines_adapter"), load("score")
    out = tmp_path / "predictions.jsonl"
    args = argparse.Namespace(
        storylines=str(MINI), output=str(out), fake=True, model=None, admin_url=admin, ids=None, limit=None,
        keep_db=False,
    )  # fmt: skip
    assert adapter.asyncio.run(adapter.run(args)) == 0
    scenarios = [json.loads(line) for line in MINI.read_text().splitlines()]
    predictions = [json.loads(line) for line in out.read_text().splitlines()]
    assert [p["scenario_id"] for p in predictions] == [s["id"] for s in scenarios]
    report = score.score(scenarios, predictions)
    # the four targets: nothing closed that should not be, no owner's sentence made a request, every step
    # explained by an event, no task shown that the labels don't hold
    assert report["false_close"]["rate"] == 0.0 and report["quote_leakage"]["rate"] == 0.0
    assert report["unexplained_transitions"]["rate"] == 0.0 and report["invented_work"]["count"] == 0
    assert report["storyline_purity"]["value"] >= 0.95 and report["storyline_completeness"]["value"] >= 0.9
    assert report["next_action_accuracy"]["value"] >= 0.9
    assert report["missing_predictions"] == 0
    # the owner's chat words moved their storylines: each chat item is the cause of a step, or of a held one
    chat_ids = {i["id"] for s in scenarios for i in s["items"] if i["type"] == "chat"}
    stepped = {t["item_id"] for p in predictions for s in p["storylines"] for t in s["transitions"]}
    events = {e["item_id"] for p in predictions for e in p["events"]}
    assert chat_ids and chat_ids <= events and len(chat_ids & stepped) >= len(chat_ids) - 1
    assert all(isinstance(v, float) for p in predictions for v in p["cost_eur"].values())


def test_eval_adapter_stops_at_the_spending_cap(tmp_path: Path) -> None:
    """`--max-usd`: the run stops before the next scenario once the cap is spent, and what ran is written."""
    admin = _admin_url()
    if admin is None:
        pytest.skip("PISA_TEST_ADMIN_URL not set: skipping database tests")
    adapter = load("storylines_adapter")
    out = tmp_path / "predictions.jsonl"
    args = argparse.Namespace(
        storylines=str(MINI), output=str(out), fake=True, model=None, admin_url=admin, ids=None, limit=None,
        keep_db=False, max_usd=0.000001, usd_per_eur=1.1,
    )  # fmt: skip
    assert adapter.asyncio.run(adapter.run(args)) == 0
    written = out.read_text().splitlines()
    assert 1 <= len(written) < len(MINI.read_text().splitlines())  # the first ran, then the cap stopped it


def test_eval_adapter_runs_the_real_chat_path(tmp_path: Path) -> None:
    """§36 B crashed on the chat model's path (`result.usage()`, a property in pydantic-ai 2), which `--fake`
    never ran: `--fake-chat-model` sends the owner's chat items through the real chat path (the agent, the
    cards, the storyline_progress tool, the gateway) with a scripted model, and the four zeros still hold."""
    admin = _admin_url()
    if admin is None:
        pytest.skip("PISA_TEST_ADMIN_URL not set: skipping database tests")
    adapter, score = load("storylines_adapter"), load("score")
    out = tmp_path / "predictions.jsonl"
    args = argparse.Namespace(
        storylines=str(MINI), output=str(out), fake=True, model=None, admin_url=admin, ids=None, limit=None,
        keep_db=False, fake_chat_model=True,
    )  # fmt: skip
    assert adapter.asyncio.run(adapter.run(args)) == 0
    scenarios = [json.loads(line) for line in MINI.read_text().splitlines()]
    predictions = [json.loads(line) for line in out.read_text().splitlines()]
    report = score.score(scenarios, predictions)
    assert report["missing_predictions"] == 0
    for zero in ("false_close", "quote_leakage", "unexplained_transitions", "invented_work"):
        assert report[zero]["count"] == 0, zero
    chat_ids = {i["id"] for s in scenarios for i in s["items"] if i["type"] == "chat"}
    events = {e["item_id"] for p in predictions for e in p["events"]}
    assert chat_ids and chat_ids <= events  # the chat model called the real tool for each chat item


FULL = Path(__file__).parent / "data" / "storylines.jsonl"


def test_eval_adapter(tmp_path: Path) -> None:
    """The fake oracle of v0.1.7 (`--fake`) speaks the extraction schema and runs the kernel offline on the
    auditor's 171 scenarios (synthetic): the gate, the linker and the engine run for real, the answer comes
    from the gold labels and from no word list. It scores at the v0.1.6 baseline: the four zero metrics at
    zero
    and the carried bars met."""
    admin = _admin_url()
    if admin is None:
        pytest.skip("PISA_TEST_ADMIN_URL not set: skipping database tests")
    adapter, score = load("storylines_adapter"), load("score")
    source = (EVAL / "storylines_adapter.py").read_text()
    for gone in (
        "INJECTION",
        "REQUEST_CUE",
        "FORWARDED",
        "SENTENCES",
        "KEY_SHAPES",
        "found_keys",
        "cut_plain",
    ):
        assert gone not in source, gone
    out = tmp_path / "predictions.jsonl"
    args = argparse.Namespace(
        storylines=str(FULL), output=str(out), fake=True, model=None, admin_url=admin, ids=None, limit=None,
        keep_db=False,
    )  # fmt: skip
    assert adapter.asyncio.run(adapter.run(args)) == 0
    scenarios = [json.loads(line) for line in FULL.read_text().splitlines()]
    assert len(scenarios) == 171
    predictions = [json.loads(line) for line in out.read_text().splitlines()]
    report = score.score(scenarios, predictions)
    assert report["missing_predictions"] == 0
    for zero in ("false_close", "quote_leakage", "unexplained_transitions", "invented_work"):
        assert report[zero]["count"] == 0, zero
    assert report["storyline_purity"]["value"] >= 0.95 and report["storyline_completeness"]["value"] >= 0.90
    for bar in ("next_action_accuracy", "waiting_on_accuracy", "check_action_recall", "effect_recall"):
        assert report[bar]["value"] >= 0.85, bar
    assert report["effect_precision"]["value"] >= 0.60


def test_eval_adapter_usage_report(tmp_path: Path) -> None:
    """`--usage-report`: with `--fake` the file is written and has its shape. The fake reads no cache, so the
    cache figures are zeros (it does settle a few fake tokens and a price). `--ids-file` picks the scenarios
    it names and skips comments."""
    admin = _admin_url()
    if admin is None:
        pytest.skip("PISA_TEST_ADMIN_URL not set: skipping database tests")
    adapter = load("storylines_adapter")
    ids = tmp_path / "ids.txt"
    ids.write_text("# a comment\n" + "\n".join(f"{s['id']}  # why" for s in _mini()[:2]) + "\n")
    out, report_path = tmp_path / "predictions.jsonl", tmp_path / "usage.json"
    args = argparse.Namespace(
        storylines=str(MINI), output=str(out), fake=True, model=None, admin_url=admin, ids=None, limit=None,
        keep_db=False, ids_file=str(ids), usage_report=str(report_path), usd_per_eur=1.1,
    )  # fmt: skip
    assert adapter.asyncio.run(adapter.run(args)) == 0
    assert len(out.read_text().splitlines()) == 2
    report = json.loads(report_path.read_text())
    assert set(report) == {
        "model", "usd_per_eur", "scenarios", "slots", "total", "items", "cache_hit", "any_price_unknown",
        "multiple",
    }  # fmt: skip
    assert report["scenarios"] == 2 and report["usd_per_eur"] == 1.1
    counts = {"calls", "input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens"}
    assert report["slots"]["intake.extract"]["calls"] >= 1
    for part in (*report["slots"].values(), report["total"], *report["items"]):
        assert counts | {"cost_eur", "cost_usd"} <= set(part)
        assert part["cache_read_tokens"] == 0 and part["cache_write_tokens"] == 0  # the fake has no cache
        assert part["cost_usd"] == pytest.approx(part["cost_eur"] * 1.1, abs=2e-6)
    assert report["total"]["calls"] == sum(v["calls"] for v in report["slots"].values())
    assert report["items"] and all({"scenario", "item"} <= set(i) for i in report["items"])
    hit = report["cache_hit"]
    assert hit["hit"] == 0.0 and hit["hit_without_first"] == 0.0 and hit["extraction_calls"] >= 1
    assert report["any_price_unknown"] is False
    assert report["multiple"]["baseline_per_item_eur"] > 0 and report["multiple"]["multiple"] is not None


def test_usage_report_arithmetic() -> None:
    """The cache hit and the multiple, from known rows: the first call of each scenario is left out of
    `hit_without_first`."""
    from decimal import Decimal

    adapter = load("storylines_adapter")

    def row(scenario: str, item: str, inp: int, read: int, cost: str) -> dict[str, object]:
        return {
            "scenario": scenario, "item": item, "slot": "intake.extract", "input": inp, "cache_read": read,
            "cache_write": 0, "output": 10, "cost_eur": Decimal(cost), "price_known": True,
        }  # fmt: skip

    # `input` counts the tokens read from the cache too, as `llm_calls.input_tokens` does
    rows = [
        row("A", "a1", 100, 0, "0.001"),
        row("A", "a2", 100, 80, "0.001"),
        row("B", "b1", 100, 0, "0.001"),
    ]
    report = adapter.usage_report(rows, 1.1, "x:y", 2)
    assert report["cache_hit"]["hit"] == round(80 / 300, 4)
    assert report["cache_hit"]["hit_without_first"] == 0.8
    per_item = 0.003 / 3
    assert report["multiple"]["new_per_item_eur"] == round(per_item, 6)
    assert report["multiple"]["multiple"] == round(per_item / adapter.BASELINE_V016_PER_ITEM_EUR, 3)
    assert report["total"]["cost_usd"] == round(0.003 * 1.1, 6)


def _mini() -> list[dict[str, object]]:
    return [json.loads(line) for line in MINI.read_text().splitlines()]


def test_eval_adapter_exits_after_the_work(tmp_path: Path) -> None:
    """The process ends, with 0, right after the file is written, though a library left a non-daemon thread
    running (the audit's run was killed at its wrapper's limit after "171 scenarios -> ..."). The thread is
    planted by a launcher; the adapter itself is run as `__main__`."""
    admin = _admin_url()
    if admin is None:
        pytest.skip("PISA_TEST_ADMIN_URL not set: skipping database tests")
    out = tmp_path / "predictions.jsonl"
    launcher = (
        "import runpy, sys, threading, time\n"
        "threading.Thread(target=time.sleep, args=(3600,)).start()\n"  # non-daemon: holds a plain exit
        "sys.argv = sys.argv[1:]\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n"
    )
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", launcher, str(EVAL / "storylines_adapter.py"), str(MINI), "-o", str(out),
         "--fake", "--limit", "3", "--jobs", "2", "--admin-url", admin],
        capture_output=True, text=True, timeout=240, check=False,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr[-800:]
    assert len(out.read_text().splitlines()) == 3
    assert "3 scenarios ->" in done.stderr


def test_eval_adapter_jobs_do_not_change_the_predictions(tmp_path: Path) -> None:
    """Scenarios fed side by side (each on a database of its own) give the file a sequential run gives, byte
    for byte, in scenario order; the usage report sums the same."""
    admin = _admin_url()
    if admin is None:
        pytest.skip("PISA_TEST_ADMIN_URL not set: skipping database tests")
    adapter = load("storylines_adapter")
    files: dict[int, tuple[str, str]] = {}
    for jobs in (1, 4):
        out, usage = tmp_path / f"p{jobs}.jsonl", tmp_path / f"u{jobs}.json"
        args = argparse.Namespace(
            storylines=str(MINI), output=str(out), fake=True, model=None, admin_url=admin, ids=None,
            limit=None, keep_db=False, jobs=jobs, usage_report=str(usage),
        )  # fmt: skip
        assert adapter.asyncio.run(adapter.run(args)) == 0
        files[jobs] = (out.read_text(), usage.read_text())
    assert files[1] == files[4]
    assert [json.loads(line)["scenario_id"] for line in files[1][0].splitlines()] == [
        s["id"] for s in _mini()
    ]


def test_eval_adapter_events_carry_their_lane(tmp_path: Path) -> None:
    """Every predicted event says the lane the tier table gave it and why (`lane`, `lane_reason`: the columns
    of `item_event`); the scorer reads events by `item_id`, `kind` and `evidence` and ignores the rest."""
    admin = _admin_url()
    if admin is None:
        pytest.skip("PISA_TEST_ADMIN_URL not set: skipping database tests")
    adapter, score = load("storylines_adapter"), load("score")
    out = tmp_path / "predictions.jsonl"
    args = argparse.Namespace(
        storylines=str(MINI), output=str(out), fake=True, model=None, admin_url=admin, ids=None, limit=None,
        keep_db=False, jobs=2,
    )  # fmt: skip
    assert adapter.asyncio.run(adapter.run(args)) == 0
    predictions = [json.loads(line) for line in out.read_text().splitlines()]
    events = [e for p in predictions for e in p["events"]]
    assert events and all("lane" in e and "lane_reason" in e for e in events)
    # the table's verdict is there for mail events (a row it never judged, and chat words, have none)
    assert any(e["lane"] == "act" and e["lane_reason"] for e in events)
    bare = [
        {**p, "events": [{k: v for k, v in e.items() if not k.startswith("lane")} for e in p["events"]]}
        for p in predictions
    ]
    assert score.score(_mini(), predictions) == score.score(_mini(), bare)
