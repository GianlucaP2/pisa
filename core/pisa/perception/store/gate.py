"""The ingest gate: whether an observation may be written, what of it is dropped, and each segment's taint.
Pure: nothing here reads a store, a clock, a file or the network, and the observation is never modified.

`check(observation, catalog)` runs five checks in this order; the first that fails refuses the whole
observation (`Verdict.ok` False: nothing of it is written):

1. **Schema and format** (`schema_invalid`): the observation validator (`pisa.perception.observation`). The
   problems that belong to a later check (the channel and account class, a missing filter result) are left
   to that check; every other problem refuses here.
2. **Channel and account class** (`channel_not_allowed`, `account_class_disabled`): the channel is one the
   sense lists, and the account class is one it enables. `work` is refused while work accounts are disabled
   (`GateCatalog.work_accounts`), whatever a sense lists.
3. **The sense's ceilings** (`part_count_over_ceiling`, `part_size_over_ceiling`, `media_type_not_allowed`):
   from the sense's `limits` in `catalog/senses/*.toml`, or `DEFAULT_LIMITS` when it declares none. A part
   over a ceiling is dropped (`Verdict.drops`), with every part whose `parent` or `derived_from` is a
   dropped part; the parts after the first `limits.parts` are dropped the same way. When the sense says
   `over = "refuse"`, or nothing would be left, the observation is refused with the codes instead.
4. **Fail-closed filter** (`frame_unfiltered`): an observation of a sense that sees people (one whose catalog
   entry demands a filter result, or whose name the schema's filter rule covers) without the edge filter's
   result is refused. The filter's result is its pass mark: the schema allows only `clean` and `redacted`.
5. **Taint** (never a refusal): each kept segment's origin taint, from structure only. `injected` when a
   `label` description of the segment has `json.class == "instruction"` (the describer's mark, spec 2.2 rule
   10); else `quoted` or `forwarded` from `segment.origin`; else `none`.

**Codes.** A refusal's `codes` start with one gate code from `REFUSALS`; after `schema_invalid`,
`frame_unfiltered` and `gate_error` come the validator's own codes that caused it, sorted (for an unfiltered
frame the schema's `schema_required`, or the catalog's `filter_required`). An accepted observation's `codes`
name each ceiling that dropped a part, in `REFUSALS` order (empty when nothing was dropped). No code carries
text from the observation.

**Drops.** `Verdict.drops` are part ids. The caller writes no dropped part, no segment on one, and no
description of such a segment; `taints` already leaves those segments out.

**Taints** are keyed by the segment's stored id (`segment_id(observation id, part id, selector)`, hex).
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from pisa.catalog.loader import Catalog
from pisa.catalog.models import FILTER_SENSE, Sense, SenseLimits
from pisa.perception.observation import Problem, canonical, segment_id, validate

SCHEMA_INVALID = "schema_invalid"
CHANNEL_NOT_ALLOWED = "channel_not_allowed"
ACCOUNT_CLASS_DISABLED = "account_class_disabled"
PART_COUNT_OVER_CEILING = "part_count_over_ceiling"
PART_SIZE_OVER_CEILING = "part_size_over_ceiling"
MEDIA_TYPE_NOT_ALLOWED = "media_type_not_allowed"
FRAME_UNFILTERED = "frame_unfiltered"
GATE_ERROR = "gate_error"  # the gate itself failed on this input: refused (fail closed)

# Every code a verdict can start with, in the order the checks run.
REFUSALS = (
    SCHEMA_INVALID,
    CHANNEL_NOT_ALLOWED,
    ACCOUNT_CLASS_DISABLED,
    PART_COUNT_OVER_CEILING,
    PART_SIZE_OVER_CEILING,
    MEDIA_TYPE_NOT_ALLOWED,
    FRAME_UNFILTERED,
    GATE_ERROR,
)
TAINTS = ("none", "quoted", "forwarded", "injected")
INSTRUCTION = "instruction"  # the `class` a describer's `label` description gives an instruction

# The ceilings of a sense that declares none: wide, so that only an abnormal item meets them.
DEFAULT_LIMITS = SenseLimits(parts=256, blob_bytes=64 * 2**20, inline_bytes=4 * 2**20)

_LATER_STEP = {CHANNEL_NOT_ALLOWED, ACCOUNT_CLASS_DISABLED}  # validator codes check 2 reports
_FILTER_PLACEHOLDER = {
    "name": "-",
    "version": "-",
    "result": "clean",
}  # lets check 1 see past a missing filter


@dataclass(frozen=True)
class Verdict:
    ok: bool  # False: nothing of this observation is written
    codes: tuple[str, ...]  # stable machine codes, e.g. "schema_invalid", "frame_unfiltered"; no user text
    taints: Mapping[str, str]  # segment id -> taint the gate assigns ("none"|"quoted"|"forwarded"|"injected")
    drops: tuple[str, ...] = ()  # part ids the gate strips (over a ceiling) when ok is True


@dataclass(frozen=True)
class GateCatalog:
    """What the gate reads: the catalog, and the kept option that keeps work accounts disabled."""

    catalog: Catalog
    work_accounts: bool = False
    default_limits: SenseLimits = field(default=DEFAULT_LIMITS)

    def limits(self, sense: Sense) -> SenseLimits:
        return sense.limits or self.default_limits


def _refuse(code: str, detail: Sequence[str] = ()) -> Verdict:
    return Verdict(False, (code, *sorted(set(detail))), {})


def _sees_people(sense_name: str, sense: Sense | None) -> bool:
    return bool(re.match(FILTER_SENSE, sense_name)) or (
        sense is not None and sense.policy.filter == "required"
    )


def _is_filter_problem(p: Problem) -> bool:
    return p.code == "filter_required" or (
        p.code.startswith("schema_") and p.pointer == "/data/privacy/filter"
    )


def _with_filter(obs: Mapping[str, Any]) -> dict[str, Any]:
    """A shallow copy of `obs` with a placeholder filter result, so that the validator runs every other rule
    (the schema's filter rule otherwise stops it before the format rules). The id does not hash privacy."""
    data = obs.get("data")
    if not isinstance(data, Mapping):
        return dict(obs)
    privacy = data.get("privacy")
    if not isinstance(privacy, Mapping) or "filter" in privacy:
        return dict(obs)
    return {**obs, "data": {**data, "privacy": {**privacy, "filter": _FILTER_PLACEHOLDER}}}


def _part_size(part: Mapping[str, Any]) -> int:
    if "blob" in part:
        return int(part["blob"]["size"])
    if "text" in part:
        return len(part["text"].encode("utf-8"))
    return len(canonical(part["json"]).encode("utf-8"))


def _media_type(part: Mapping[str, Any]) -> str | None:
    if "blob" in part:
        return part["blob"]["mediaType"]
    return part.get("media_type")


def _type_allowed(media_type: str | None, allowed: Sequence[str]) -> bool:
    if not allowed:
        return True
    if media_type is None:  # inline text with no stated type: text/plain
        media_type = "text/plain"
    base = media_type.split(";", 1)[0].strip().lower()
    major = base.split("/", 1)[0]
    return base in allowed or f"{major}/*" in allowed


def _ceilings(parts: Sequence[Mapping[str, Any]], limits: SenseLimits) -> tuple[set[str], set[str]]:
    """(the ids of the parts over a ceiling with those that hang from them, the codes that dropped them)."""
    over: set[str] = set()
    codes: set[str] = set()
    for part in parts:
        size = _part_size(part)
        if size > (limits.blob_bytes if "blob" in part else limits.inline_bytes):
            over.add(part["id"])
            codes.add(PART_SIZE_OVER_CEILING)
        if not _type_allowed(_media_type(part), limits.media_types):
            over.add(part["id"])
            codes.add(MEDIA_TYPE_NOT_ALLOWED)
    if len(parts) > limits.parts:
        over.update(p["id"] for p in parts[limits.parts :])
        codes.add(PART_COUNT_OVER_CEILING)
    changed = bool(over)
    while changed:  # a part that renders or sits inside a dropped part goes with it
        changed = False
        for part in parts:
            if part["id"] not in over and (part.get("parent") in over or part.get("derived_from") in over):
                over.add(part["id"])
                changed = True
    return over, codes


def _taint(seg: Mapping[str, Any], descriptions: Sequence[Mapping[str, Any]]) -> str:
    for d in descriptions:
        if d["segment"] == seg["id"] and d["kind"] == "label":
            value = d.get("json")
            if isinstance(value, Mapping) and value.get("class") == INSTRUCTION:
                return "injected"
    origin = seg["origin"]
    return origin if origin in ("quoted", "forwarded") else "none"


def _check(obs: Mapping[str, Any], gate: GateCatalog) -> Verdict:
    catalog = gate.catalog
    # 1. schema and format
    problems = validate(_with_filter(obs), catalog)
    early = [p for p in problems if p.code not in _LATER_STEP]
    if early:
        return _refuse(SCHEMA_INVALID, [p.code for p in early])
    data = obs["data"]
    sense = catalog.senses[data["sense"]]  # check 1 refused an unknown sense
    # 2. channel and account class
    later = {p.code for p in problems}
    if CHANNEL_NOT_ALLOWED in later:
        return _refuse(CHANNEL_NOT_ALLOWED)
    if ACCOUNT_CLASS_DISABLED in later or (data["account_class"] == "work" and not gate.work_accounts):
        return _refuse(ACCOUNT_CLASS_DISABLED)
    # 3. ceilings
    parts: list[Mapping[str, Any]] = data["parts"]
    limits = gate.limits(sense)
    dropped, ceiling_codes = _ceilings(parts, limits)
    ordered = tuple(c for c in REFUSALS if c in ceiling_codes)
    if dropped and (limits.over == "refuse" or len(dropped) == len(parts)):
        return Verdict(False, ordered, {})
    # 4. fail-closed filter
    if _sees_people(data["sense"], sense):
        missing = [p.code for p in validate(obs, catalog) if _is_filter_problem(p)]
        if missing or "filter" not in data["privacy"]:
            return _refuse(FRAME_UNFILTERED, missing)
    # 5. taint
    descriptions: list[Mapping[str, Any]] = data.get("descriptions", [])
    taints = {
        segment_id(obs["id"], seg["part"], seg["selector"]): _taint(seg, descriptions)
        for seg in data["segments"]
        if seg["part"] not in dropped
    }
    return Verdict(True, ordered, taints, tuple(p["id"] for p in parts if p["id"] in dropped))


def check(observation: Mapping[str, Any], catalog: GateCatalog) -> Verdict:
    """The gate's verdict on one observation (see the module docstring). Pure; never raises."""
    try:
        if not isinstance(observation, Mapping):
            return _refuse(SCHEMA_INVALID, ["schema_type"])
        return _check(observation, catalog)
    except Exception:  # fail closed: an input the gate cannot judge is refused
        return _refuse(GATE_ERROR)
