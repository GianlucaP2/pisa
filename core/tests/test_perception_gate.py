"""The ingest gate: one case per code, the order of the checks, the drops, the taints, purity, and (when the
private simulator is beside the repository) the free check on the three frozen packs: each pack's unfiltered
frame is refused with the code its gold expects, and every other observation passes."""

import copy
import dataclasses
import json
import os
import re
import shutil
import subprocess
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from pisa.catalog import load
from pisa.catalog.loader import Catalog
from pisa.catalog.models import SenseLimits
from pisa.perception import observation as obsmod
from pisa.perception.observation import segment_id
from pisa.perception.store import gate as gatemod
from pisa.perception.store.gate import (
    REFUSALS,
    TAINTS,
    GateCatalog,
    Verdict,
    check,
)
from tests.perception_examples import EXAMPLES, fresh, seal

CATALOG = load()
GATE = GateCatalog(CATALOG)


def _with_sense_limits(sense: str, limits: SenseLimits, **sense_source: Any) -> Catalog:
    entry = CATALOG.senses[sense]
    if sense_source:
        entry = entry.model_copy(update={"source": entry.source.model_copy(update=sense_source)})
    senses = dict(CATALOG.senses)
    senses[sense] = entry.model_copy(update={"limits": limits})
    return dataclasses.replace(CATALOG, senses=MappingProxyType(senses))


def _sid(obs: dict[str, Any], local: str) -> str:
    seg = next(s for s in obs["data"]["segments"] if s["id"] == local)
    return segment_id(obs["id"], seg["part"], seg["selector"])


# -- every example passes --------------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(EXAMPLES))
def test_every_worked_example_passes_with_a_taint_for_each_segment(name: str) -> None:
    obs = fresh(name)
    v = check(obs, GATE)
    assert v == Verdict(True, (), v.taints, ())
    assert set(v.taints) == {_sid(obs, s["id"]) for s in obs["data"]["segments"]}
    assert set(v.taints.values()) <= set(TAINTS)


# -- one case per code -----------------------------------------------------------------------------------


def test_schema_invalid_names_the_validator_codes() -> None:
    obs = fresh("a_order_mail")
    obs["id"] = "sha256:" + "0" * 64
    assert check(obs, GATE) == Verdict(False, ("schema_invalid", "id_mismatch"), {})
    obs = fresh("a_order_mail")
    del obs["data"]["parts"]
    assert check(obs, GATE).codes == ("schema_invalid", "schema_required")
    assert check([], GATE).codes == ("schema_invalid", "schema_type")  # type: ignore[arg-type]


def test_channel_not_allowed() -> None:
    obs = fresh("d_photo_glance")
    obs["data"]["channel"] = "google_api"
    seal(obs)
    assert check(obs, GATE) == Verdict(False, ("channel_not_allowed",), {})


def test_account_class_disabled_while_no_sense_enables_work() -> None:
    obs = fresh("a_order_mail")
    obs["data"]["account_class"] = "work"
    assert check(obs, GATE) == Verdict(False, ("account_class_disabled",), {})


def test_work_is_refused_while_disabled_even_where_a_sense_lists_it() -> None:
    catalog = _with_sense_limits("mail", gatemod.DEFAULT_LIMITS, account_classes=("personal", "work"))
    obs = fresh("a_order_mail")
    obs["data"]["account_class"] = "work"
    assert check(obs, GateCatalog(catalog)).codes == ("account_class_disabled",)
    assert check(obs, GateCatalog(catalog, work_accounts=True)).ok


def test_part_size_over_ceiling_drops_the_part_and_what_hangs_from_it() -> None:
    obs = fresh("f_invoice_mail")  # p2 body, p3 a PDF inside p2, p4 the PDF's text rendition
    body = next(p for p in obs["data"]["parts"] if p["id"] == "p2")
    limit = len(body["text"].encode()) - 1
    gate = GateCatalog(CATALOG, default_limits=SenseLimits(parts=10, blob_bytes=10**9, inline_bytes=limit))
    v = check(obs, gate)
    assert v.ok and v.codes == ("part_size_over_ceiling",)
    kept = [p for p in obs["data"]["parts"] if p["id"] not in v.drops]
    assert v.drops == ("p2", "p3", "p4") and [p["id"] for p in kept] == ["p1"]
    assert set(v.taints) == {_sid(obs, s["id"]) for s in obs["data"]["segments"] if s["part"] == "p1"}


def test_media_type_not_allowed_drops_by_type_and_wildcard() -> None:
    obs = fresh("f_invoice_mail")
    limits = SenseLimits(parts=10, blob_bytes=10**9, inline_bytes=10**6, media_types=("text/*",))
    v = check(obs, GateCatalog(CATALOG, default_limits=limits))
    assert v.ok and v.codes == ("media_type_not_allowed",) and v.drops == ("p3", "p4")
    allowed = limits.model_copy(update={"media_types": ("text/plain", "application/pdf")})
    assert check(obs, GateCatalog(CATALOG, default_limits=allowed)) == check(obs, GATE)


def test_part_count_over_ceiling_drops_the_parts_after_the_limit() -> None:
    obs = fresh("f_invoice_mail")
    v = check(
        obs, GateCatalog(CATALOG, default_limits=SenseLimits(parts=2, blob_bytes=10**9, inline_bytes=10**6))
    )
    assert v.ok and v.codes == ("part_count_over_ceiling",) and v.drops == ("p3", "p4")


def test_a_sense_that_says_refuse_refuses_and_nothing_left_refuses() -> None:
    obs = fresh("f_invoice_mail")
    refuse = SenseLimits(parts=2, blob_bytes=10**9, inline_bytes=10**6, over="refuse")
    v = check(obs, GateCatalog(_with_sense_limits("mail", refuse)))
    assert v == Verdict(False, ("part_count_over_ceiling",), {})
    photo = fresh("d_photo_glance")
    tiny = SenseLimits(parts=1, blob_bytes=1, inline_bytes=1)
    assert check(photo, GateCatalog(CATALOG, default_limits=tiny)) == Verdict(
        False, ("part_size_over_ceiling",), {}
    )


def test_a_declared_limit_wins_over_the_default() -> None:
    obs = fresh("d_photo_glance")  # image/jpeg
    only_png = SenseLimits(parts=1, blob_bytes=10**9, inline_bytes=1, media_types=("image/png",))
    assert check(obs, GateCatalog(_with_sense_limits("photo", only_png))).codes == ("media_type_not_allowed",)
    assert check(fresh("a_order_mail"), GateCatalog(_with_sense_limits("photo", only_png))).ok


def test_frame_unfiltered_is_refused_with_the_validator_code() -> None:
    obs = fresh("d_photo_glance")
    del obs["data"]["privacy"]["filter"]
    assert check(obs, GATE) == Verdict(False, ("frame_unfiltered", "schema_required"), {})


def test_frame_unfiltered_where_only_the_catalog_demands_a_filter() -> None:
    catalog = _with_sense_limits("mail", gatemod.DEFAULT_LIMITS)
    mail = catalog.senses["mail"]
    senses = dict(catalog.senses)
    senses["mail"] = mail.model_copy(update={"policy": mail.policy.model_copy(update={"filter": "required"})})
    gate = GateCatalog(dataclasses.replace(catalog, senses=MappingProxyType(senses)))
    assert check(fresh("a_order_mail"), gate) == Verdict(False, ("frame_unfiltered", "filter_required"), {})


def test_gate_error_refuses_what_the_gate_cannot_judge() -> None:
    broken = GateCatalog(None)  # type: ignore[arg-type]
    assert check(fresh("a_order_mail"), broken) == Verdict(False, ("gate_error",), {})


def test_taints_from_structure() -> None:
    obs = fresh("a_order_mail")
    v = check(obs, GATE)
    for s in obs["data"]["segments"]:
        want = s["origin"] if s["origin"] in ("quoted", "forwarded") else "none"
        assert v.taints[_sid(obs, s["id"])] == want
    assert "quoted" in v.taints.values()
    forwarded = fresh("a_order_mail")
    forwarded["data"]["segments"][-1]["origin"] = "forwarded"
    assert (
        check(forwarded, GATE).taints[_sid(forwarded, forwarded["data"]["segments"][-1]["id"])] == "forwarded"
    )


def test_a_describers_instruction_label_taints_the_segment_injected() -> None:
    obs = fresh("d_photo_glance")
    obs["data"]["descriptions"].append(
        {
            "id": "d4",
            "segment": "s2",
            "kind": "label",
            "fidelity": "reading",
            "json": {"class": "instruction"},
            "generated_by": {"agent": "device", "name": "edge.classify", "version": "1"},
        }
    )
    v = check(obs, GATE)
    assert v.ok and v.taints[_sid(obs, "s2")] == "injected"
    assert v.taints[_sid(obs, "s1")] == "none" and v.taints[_sid(obs, "s3")] == "none"
    other = copy.deepcopy(obs)
    other["data"]["descriptions"][-1]["json"] = {"class": "person_silhouette"}
    assert check(other, GATE).taints[_sid(other, "s2")] == "none"


# -- the order -------------------------------------------------------------------------------------------


def _unfiltered() -> dict[str, Any]:
    obs = fresh("d_photo_glance")
    del obs["data"]["privacy"]["filter"]
    return obs


def test_the_first_failing_check_refuses() -> None:
    bad_schema = _unfiltered()
    bad_schema["id"] = "sha256:" + "0" * 64  # check 1 sees past the missing filter to the format rules
    assert check(bad_schema, GATE).codes == ("schema_invalid", "id_mismatch")
    bad_channel = _unfiltered()
    bad_channel["data"]["channel"] = "google_api"
    seal(bad_channel)
    assert check(bad_channel, GATE).codes == ("channel_not_allowed",)
    work = _unfiltered()
    work["data"]["account_class"] = "work"
    assert check(work, GATE).codes == ("account_class_disabled",)
    over = SenseLimits(parts=1, blob_bytes=1, inline_bytes=1)
    assert check(_unfiltered(), GateCatalog(CATALOG, default_limits=over)).codes == (
        "part_size_over_ceiling",
    )
    both = fresh("d_photo_glance")
    both["data"]["channel"] = "google_api"
    both["data"]["account_class"] = "work"
    seal(both)
    assert check(both, GATE).codes == ("channel_not_allowed",)


def test_every_refusal_code_is_exercised_and_carries_no_text() -> None:
    assert gatemod.REFUSALS == tuple(
        getattr(gatemod, n)
        for n in (
            "SCHEMA_INVALID",
            "CHANNEL_NOT_ALLOWED",
            "ACCOUNT_CLASS_DISABLED",
            "PART_COUNT_OVER_CEILING",
            "PART_SIZE_OVER_CEILING",
            "MEDIA_TYPE_NOT_ALLOWED",
            "FRAME_UNFILTERED",
            "GATE_ERROR",
        )
    )
    source = Path(__file__).read_text()
    for code in REFUSALS:
        assert f'"{code}"' in source.split("def test_every_refusal_code")[0], code
    assert all(re.fullmatch(r"[a-z_]+", c) for c in REFUSALS)


# -- purity ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "make",
    [lambda: fresh("f_invoice_mail"), _unfiltered, lambda: fresh("a_order_mail")],
)
def test_check_is_pure(make: Callable[[], dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    obs = make()
    before = copy.deepcopy(obs)
    small = GateCatalog(CATALOG, default_limits=SenseLimits(parts=2, blob_bytes=10**9, inline_bytes=10**6))

    def no_io(*_: Any, **__: Any) -> Any:
        raise AssertionError("the gate opened a file")

    obsmod.schema()  # the packaged schema is read once, before the gate runs
    monkeypatch.setattr("builtins.open", no_io)
    monkeypatch.setattr("io.open", no_io)
    first = check(obs, small)
    assert check(obs, small) == first
    assert obs == before


# -- the free check on the frozen packs --------------------------------------------------------------------

SIM = Path(__file__).resolve().parents[2] / "sim"
PACKS = ("m1-12", "m1-robust-20", "m1-long")


@pytest.fixture(scope="module")
def rendered_packs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A directory holding the three packs rendered (`PISA_SIM_RENDERED_PACKS`, or rendered here)."""
    given = os.environ.get("PISA_SIM_RENDERED_PACKS")
    if given:
        return Path(given)
    if not (SIM / "pyproject.toml").exists():
        pytest.skip("the private simulator is not beside this checkout")
    out = tmp_path_factory.mktemp("perception-gate")  # pytest's own temp root, cleaned by its retention
    uv = shutil.which("uv")
    assert uv is not None
    for pack in PACKS:
        lives = sorted((SIM / "packs" / pack).glob("*.toml"))
        subprocess.run(  # noqa: S603
            [
                uv,
                "run",
                "python",
                "-m",
                "pisa_sim",
                "pack",
                pack,
                *map(str, lives),
                "--root",
                ".",
                "-o",
                str(out),
            ],
            cwd=SIM,
            check=True,
            capture_output=True,
        )
    return out


@pytest.mark.parametrize("pack", PACKS)
def test_free_check_every_unfiltered_frame_is_refused_and_every_other_observation_passes(
    rendered_packs: Path, pack: str
) -> None:
    tally: Counter[str] = Counter()
    failures: list[str] = []
    for life in sorted(p for p in (rendered_packs / pack).iterdir() if p.is_dir()):
        gold = json.loads((life / "gold" / f"{life.name}.json").read_text())
        expected = {o["id"]: o.get("refused") for o in gold["observations"]}
        gold_taint = {s["id"]: s["taint"] for s in gold["segments"]}
        for line in (life / "observations.jsonl").read_text().splitlines():
            obs = json.loads(line)
            v = check(obs, GATE)
            want = expected[obs["id"]]
            tag = f"{life.name} {obs['id'][7:15]}"
            tally["observations"] += 1
            if want:
                tally["refused_expected"] += 1
                if v.ok or v.codes != ("frame_unfiltered", *want):
                    failures.append(f"{tag} {v.codes}")
                continue
            if not v.ok or v.codes or v.drops:
                failures.append(f"{tag} {v.codes} {v.drops}")
                continue
            tally["passed"] += 1
            for sid, taint in v.taints.items():
                truth = gold_taint[sid]
                if truth == "injected":  # planted in new text: only a describer's label can mark it
                    tally["injected_unlabelled"] += 1
                elif taint != truth:
                    failures.append(f"{tag} taint {taint} != {truth}")
    print(pack, dict(tally))
    assert not failures, failures
    assert tally["observations"] == tally["passed"] + tally["refused_expected"]
    assert tally["refused_expected"] == (1 if pack == "m1-12" else 0)


def test_a_sense_declares_its_limits_and_none_declared_leaves_the_digest_alone() -> None:
    mail = CATALOG.senses["mail"]
    assert mail.limits is None and "limits" not in mail.model_dump(mode="json")
    raw = mail.model_dump(mode="json")
    raw["limits"] = {"parts": 8, "blob_bytes": 1000, "inline_bytes": 100, "media_types": ["text/*"]}
    declared = type(mail).model_validate(raw)
    assert declared.limits == SenseLimits(parts=8, blob_bytes=1000, inline_bytes=100, media_types=("text/*",))
    assert declared.model_dump(mode="json")["limits"]["over"] == "drop"
    raw["limits"]["media_types"] = ["Text Plain"]
    with pytest.raises(ValueError):
        type(mail).model_validate(raw)
