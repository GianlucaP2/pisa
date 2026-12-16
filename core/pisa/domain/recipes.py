"""Recipes: skills pisa drafts for itself over the tools it already has, and the six checks that keep one.
Pure rules, no I/O.

**The format** (a `SKILL.md`, read by the catalog's own skill check, `catalog.loader.skill_from_text`): the
Agent Skills front matter with `pisa.status` draft, kept or removed, `pisa.source: "recipe"`, the tools it
may call (`pisa.tools`), and its `pisa.recipe.*` keys (the gap it answers, its hosts, always empty, the run it
was drafted from, when it was kept). The body: **What matters**, **How pisa does it** (numbered steps, each
one tool call with its effect claimed, `2. [write] add_task(title="…")`), **Pitfalls**, and **Checks**: one
fenced YAML block of typed checks code knows how to test.

**The six checks**, in order, against the tool registry and a run record (`judge`); any failure keeps a
draft a draft and removes a kept one:
1. `tools_exist`: every tool listed is registered and offered on this server; every step's tool is listed.
2. `writes_approved`: each step's claim matches the registry (a write claimed as a read fails); no outward
   or spending tool without an approval kind of the owner's; in the run, no approval-kind write done without
   its approval event. A recipe has no approval path of its own.
3. `no_new_egress`: no host declared, and no URL, host, address, key or connector he hasn't approved in the
   body or in any argument value (the steps', and the run's as its recorded codes: `Value`).
4. `ran_once`: a run through the normal turn path (not a dry run) called every step's tool.
5. `verifiers_passed`: each typed check held after that run.
6. `not_corrected`: no undo or correction of the run's calls within the undo window, and the window is over.

A recipe never adds a tool, a source, a key or an egress; what it can't do with the tools it has stays a gap.
"""

import hashlib
import hmac
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from pisa.catalog.loader import skill_from_text
from pisa.catalog.models import RECIPE_SOURCE
from pisa.domain import results
from pisa.domain.text import fold
from pisa.domain.tool_decl import Tool

Status = Literal["draft", "kept", "removed"]
STATUSES: tuple[Status, ...] = ("draft", "kept", "removed")
Claim = Literal["read", "write"]
CHECKS = ("tools_exist", "writes_approved", "no_new_egress", "ran_once", "verifiers_passed", "not_corrected")
UNDO_WINDOW = timedelta(minutes=1440)  # a write with no undo window of its own: a day, the approvals' longest
TEXT_MAX = 8_000  # a recipe's whole SKILL.md, as stored
STEPS_MAX = 8
GAP_MAX = 200

_CODE = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,39}$")]
_TOOL = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


class Refused(Exception):
    """A recipe's text that is not a recipe: its codes (never its text)."""

    def __init__(self, codes: Iterable[str]) -> None:
        self.codes = tuple(sorted(set(codes)))
        super().__init__(", ".join(self.codes))


# -- the typed checks ---------------------------------------------------------------------------------------


class _Check(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class TaskExists(_Check):
    """A task the run added exists after it (with a due date when `with_due`). `for` names what it is for."""

    kind: Literal["task_exists"]
    for_: _CODE | None = Field(default=None, alias="for")
    with_due: bool = False


class NoSend(_Check):
    """The run sent nothing: no outward call."""

    kind: Literal["no_send"]


class NoError(_Check):
    """No call of the run failed."""

    kind: Literal["no_error"]


class Called(_Check):
    """The run called `tool`, and it was done (or its approval was)."""

    kind: Literal["called"]
    tool: _TOOL


Check = Annotated[TaskExists | NoSend | NoError | Called, Field(discriminator="kind")]


class _Block(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    checks: tuple[Check, ...] = Field(min_length=1, max_length=8)


# -- the recipe ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Step:
    n: int
    claim: Claim
    tool: str
    args: str  # what it passes, as written: `title="…", due="…"`


@dataclass(frozen=True)
class Recipe:
    name: str
    title: str
    description: str
    status: Status
    tools: tuple[str, ...]
    gap: str
    from_run: str  # `run:<run id>`
    matters: str
    steps: tuple[Step, ...]
    pitfalls: str
    checks: tuple[Check, ...]
    hosts: str = ""
    kept_at: str = ""


_STEP = re.compile(r"^(\d+)\.\s+\[([a-z]+)\]\s+([a-z][a-z0-9_]*)\((.*)\)\s*$")
_STEPPISH = re.compile(r"^\d+\.\s")
_SECTIONS = re.compile(
    r"^\*\*What matters\*\*:[ \t]*(?P<matters>.*?)\n\n\*\*How pisa does it\*\*\n(?P<steps>.*?)\n\n"
    r"\*\*Pitfalls\*\*:[ \t]*(?P<pitfalls>.*?)\n\n\*\*Checks\*\*\n```yaml\n(?P<checks>.*?)\n```$",
    re.DOTALL,
)


def _steps(text: str, codes: list[str]) -> tuple[Step, ...]:
    steps: list[Step] = []
    for line in text.split("\n"):
        if not line.strip():
            continue
        match = _STEP.match(line.strip())
        if match is None or match.group(2) not in ("read", "write"):
            codes.append("bad_step")
            continue
        claim: Claim = "read" if match.group(2) == "read" else "write"
        steps.append(Step(int(match.group(1)), claim, match.group(3), match.group(4).strip()))
    if not steps and "bad_step" not in codes:
        codes.append("no_steps")
    if [s.n for s in steps] != list(range(1, len(steps) + 1)):
        codes.append("steps_not_numbered")
    if len(steps) > STEPS_MAX:
        codes.append("too_many_steps")
    return tuple(steps)


def _checks(text: str, codes: list[str]) -> tuple[Check, ...]:
    try:
        data = yaml.safe_load(text)
        return _Block.model_validate(data).checks
    except (yaml.YAMLError, ValidationError):
        codes.append("bad_checks")
        return ()


def parse(text: str) -> Recipe:
    """A recipe's `SKILL.md`, checked: the catalog's skill check, the recipe's keys, its body's four parts,
    its numbered steps with their claims and its typed checks. `Refused` with every code found."""
    if len(text) > TEXT_MAX:
        raise Refused(["too_long"])
    skill, problems = skill_from_text(text)
    if skill is None:
        raise Refused(p.code for p in problems)
    if skill.source != RECIPE_SOURCE:
        raise Refused(["not_a_recipe"])
    match = _SECTIONS.match(skill.body)
    if match is None:
        raise Refused(["bad_body"])
    codes: list[str] = []
    steps = _steps(match.group("steps"), codes)
    checks = _checks(match.group("checks"), codes)
    gap = skill.recipe["gap"]
    if not gap.strip() or len(gap) > GAP_MAX or "\n" in gap:
        codes.append("bad_gap")
    if not re.fullmatch(r"run:[0-9a-f-]{36}", skill.recipe["from"]):
        codes.append("bad_from")
    if codes:
        raise Refused(codes)
    assert skill.status in STATUSES  # the loader's recipe rule
    return Recipe(
        name=skill.name,
        title=skill.title,
        description=skill.description,
        status=skill.status,  # type: ignore[arg-type]
        tools=skill.tools,
        gap=gap,
        from_run=skill.recipe["from"],
        matters=match.group("matters").strip(),
        steps=steps,
        pitfalls=match.group("pitfalls").strip(),
        checks=checks,
        hosts=skill.recipe["hosts"],
        kept_at=skill.recipe["kept_at"],
    )


def _q(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def render(recipe: Recipe) -> str:
    """The recipe as its `SKILL.md`: what `parse` reads back to the same recipe."""
    checks = [c.model_dump(mode="json", by_alias=True, exclude_defaults=True) for c in recipe.checks]
    for dumped, check in zip(checks, recipe.checks, strict=True):
        dumped["kind"] = check.kind
    block = yaml.safe_dump({"checks": checks}, sort_keys=False, allow_unicode=True).rstrip("\n")
    steps = "\n".join(f"{s.n}. [{s.claim}] {s.tool}({s.args})" for s in recipe.steps)
    meta = {
        "pisa.status": recipe.status,
        "pisa.source": RECIPE_SOURCE,
        "pisa.title": recipe.title,
        "pisa.tools": ", ".join(recipe.tools),
        "pisa.recipe.gap": recipe.gap,
        "pisa.recipe.hosts": recipe.hosts,
        "pisa.recipe.from": recipe.from_run,
        "pisa.recipe.kept_at": recipe.kept_at,
    }
    front = "\n".join(
        [f"name: {recipe.name}", f"description: {_q(recipe.description)}", "metadata:"]
        + [f"  {k}: {_q(v)}" for k, v in meta.items()]
    )
    return (
        f"---\n{front}\n---\n**What matters**: {recipe.matters}\n\n**How pisa does it**\n{steps}\n\n"
        f"**Pitfalls**: {recipe.pitfalls}\n\n**Checks**\n```yaml\n{block}\n```\n"
    )


# -- the run record -----------------------------------------------------------------------------------------

Result = Literal["done", "needs_yes", "error", "read"]
EventKind = Literal["approval", "undo", "correction"]


@dataclass(frozen=True)
class Call:
    tool: str
    args: Mapping[str, Any]  # a live turn's values; a recorded run's `Value` codes (`recorded`)
    result: Result  # a write's own status; `read` for a call that is no write
    ref: str | None = None  # the id its result names (a change's, an approval's)


Kind = Literal["url", "host", "ip", "email", "key", "none"]
Size = Literal["empty", "short", "medium", "long"]


@dataclass(frozen=True)
class Value:
    """What a recorded run keeps of one argument's value: never the value, only what the checks read later as
    codes. Its kinds (what of it would reach beyond this server; `none`), its size class, a keyed digest
    (`digest`: a later write naming the same title is a correction) and the connectors it names (ids and
    names of pisa's own registry)."""

    kinds: tuple[Kind, ...]
    size: Size
    sha: str
    connectors: tuple[str, ...] = ()


@dataclass(frozen=True)
class Event:
    call: int  # the index of the call it points back to
    kind: EventKind
    at: datetime
    status: str = ""  # an approval's status (`done`, `rejected`…)


@dataclass(frozen=True)
class TaskFact:
    exists: bool
    due: bool


@dataclass(frozen=True)
class Run:
    """One run of a recipe's steps, as pisa's records hold it: ids, the ordered calls with their argument
    names and each value's codes (`Value`, never the value) and result codes, the approval, undo and
    correction events, and the facts its checks read (code's, never the model's say-so)."""

    id: str
    at: datetime
    calls: tuple[Call, ...]
    events: tuple[Event, ...] = ()
    dry: bool = False
    tasks: Mapping[str, TaskFact] = field(default_factory=dict[str, TaskFact])


def _args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except ValueError:
            return {}
    return dict(raw) if isinstance(raw, dict) else {}


def calls_from(model_messages: Any) -> tuple[Call, ...]:
    """A turn's calls, in order, from its stored model messages: each tool call with its arguments, and its
    result's own status (`pisa.domain.results`) and id; a call with no result of pisa's is a read."""
    if not isinstance(model_messages, list):
        return ()
    parts = [
        p
        for m in model_messages
        if isinstance(m, dict)
        for p in (m.get("parts") or [])
        if isinstance(p, dict)
    ]
    returned = {
        str(p.get("tool_call_id")): str(p.get("content") or "")
        for p in parts
        if p.get("part_kind") == "tool-return"
    }
    out: list[Call] = []
    for part in parts:
        if part.get("part_kind") != "tool-call" or not part.get("tool_name"):
            continue
        content = returned.get(str(part.get("tool_call_id")), "")
        status = results.status_of(content)
        result: Result = status if status in ("done", "needs_yes", "error") else "read"  # type: ignore[assignment]
        out.append(Call(str(part["tool_name"]), _args(part.get("args")), result, results.id_of(content)))
    return tuple(out)


def read_outside(calls: Sequence[Call], tools: Mapping[str, Tool]) -> bool:
    """A run that read outside text, by its calls: a read of anything but pisa's own records, or a tool the
    registry doesn't have (fail closed, as the registry counts them). Such a run never feeds a draft."""
    for call in calls:
        tool = tools.get(call.tool)
        if tool is None or (tool.effect == "read" and not tool.own and not tool.system):
            return True
    return False


def good_run(calls: Sequence[Call]) -> bool:
    """A run a recipe may be drafted from: at least two calls, at least one a write that was done or
    proposed, none failed."""
    return (
        len(calls) >= 2
        and any(c.result in ("done", "needs_yes") for c in calls)
        and all(c.result != "error" for c in calls)
    )


# -- the six checks -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class World:
    """What this server has today: the tool registry, the tools its turns are offered, the connectors it
    knows (ids and names, folded) and those he switched on, the hosts he already approved (none), and the
    install's key a recorded value's digest is made under (`digest`)."""

    tools: Mapping[str, Tool]
    offered: frozenset[str]
    connectors: frozenset[str] = frozenset()
    approved: frozenset[str] = frozenset()
    hosts: frozenset[str] = frozenset()
    # each tool's own argument names, from its definition: what a draft's call list may name
    params: Mapping[str, frozenset[str]] = field(default_factory=dict[str, frozenset[str]])
    key: bytes = field(kw_only=True)


@dataclass(frozen=True)
class Verdict:
    ran: tuple[tuple[str, tuple[str, ...]], ...]  # each check, in order, with its failure codes

    @property
    def failed(self) -> tuple[tuple[str, str], ...]:
        return tuple((name, code) for name, codes in self.ran for code in codes)

    @property
    def passed(self) -> bool:
        return not self.failed

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(sorted({code for _, code in self.failed}))


def _tools_exist(recipe: Recipe, world: World) -> list[str]:
    codes: list[str] = []
    for name in recipe.tools:
        if name not in world.tools or world.tools[name].system:
            codes.append("unknown_tool")
        elif name not in world.offered:
            codes.append("not_offered")
    if any(s.tool not in recipe.tools for s in recipe.steps):
        codes.append("step_tool_not_listed")
    return codes


def _writes(tool: Tool) -> bool:
    return tool.effect != "read"


def _writes_approved(recipe: Recipe, world: World, run: Run | None) -> list[str]:
    codes: list[str] = []
    for step in recipe.steps:
        tool = world.tools.get(step.tool)
        if tool is None:
            continue  # the first check's
        if step.claim == "read" and _writes(tool):
            codes.append("write_claimed_as_read")
        elif step.claim == "write" and not _writes(tool):
            codes.append("read_claimed_as_write")
    for name in recipe.tools:
        tool = world.tools.get(name)
        if tool is not None and tool.effect in ("outward", "spend") and tool.approval is None:
            codes.append("write_without_approval")
    if run is not None:
        approved = {e.call for e in run.events if e.kind == "approval"}
        for i, call in enumerate(run.calls):
            tool = world.tools.get(call.tool)
            if tool is not None and tool.approval is not None and call.result == "done" and i not in approved:
                codes.append("approval_skipped")
    return codes


_URL = re.compile(r"(?i)\b(?:[a-z][a-z0-9+.-]*://|www\.)\S+")
_HOST = re.compile(r"(?i)(?<![\w.-])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}(?![\w-])")
_IP = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?!\.?\d)")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
# a credential's shape: the providers' own prefixes, a PEM block, a JWT, or a long run of letters and digits
_KEY = re.compile(
    r"(?:\b(?:sk|pk|rk)[-_][A-Za-z0-9_-]{12,}|\bAIza[A-Za-z0-9_-]{12,}|\bya29\.[A-Za-z0-9._-]{8,}"
    r"|\bGOCSPX-[A-Za-z0-9_-]{8,}|\btskey-[A-Za-z0-9-]{8,}|\btvly-[A-Za-z0-9_-]{8,}|\bgh[pousr]_[A-Za-z0-9]{12,}"
    r"|\bxox[abprs]-[A-Za-z0-9-]{8,}|\bAKIA[A-Z0-9]{12,}|-----BEGIN|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r"|(?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]{32,})(?=[A-Za-z0-9_-]*\d)(?=[A-Za-z0-9_-]*[A-Za-z])[A-Za-z0-9_-]{32,})"
)


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        return [s for v in value.values() for s in _strings(v)]  # pyright: ignore[reportUnknownVariableType]
    if isinstance(value, list | tuple):
        return [s for v in value for s in _strings(v)]  # pyright: ignore[reportUnknownVariableType]
    return []


def _kinds(text: str, hosts: frozenset[str]) -> set[Kind]:
    """What of one text would reach beyond this server: a URL, a key, an address, an IP, a host not
    approved."""
    kinds: set[Kind] = set()
    if _URL.search(text):
        kinds.add("url")
    rest = _URL.sub(" ", text)
    if _KEY.search(rest):
        kinds.add("key")
    if _EMAIL.search(rest):
        kinds.add("email")
    if _IP.search(rest):
        kinds.add("ip")
    if any(h.lower() not in hosts for h in (m.group(0) for m in _HOST.finditer(_EMAIL.sub(" ", rest)))):
        kinds.add("host")
    return kinds


def _named(text: str, connectors: Iterable[str]) -> set[str]:
    """The connectors (ids or names) a text names, folded."""
    folded = f" {' '.join(re.findall(r'[a-z0-9]+', fold(text)))} "
    return {c for c in connectors if f" {' '.join(re.findall(r'[a-z0-9]+', fold(c)))} " in folded}


_FOUND: Mapping[str, str] = {
    "url": "url_found", "key": "key_found", "email": "host_found", "ip": "host_found", "host": "host_found"
}  # fmt: skip


def scan(texts: Iterable[str], world: World) -> list[str]:
    """What of `texts` would reach beyond this server: URLs, hosts (an address or an IP too), keys, and
    connectors he hasn't switched on. Codes only."""
    codes: set[str] = set()
    for text in texts:
        codes |= {_FOUND[k] for k in _kinds(text, world.hosts)}
        if _named(text, world.connectors - world.approved):
            codes.add("connector_not_approved")
    return sorted(codes)


SHA_CHARS = 16


def digest(text: str, key: bytes) -> str:
    """A value's HMAC-SHA256 prefix under the install's key: what a recorded run keeps to know the same value
    again; a short title can't be guessed from it offline."""
    return hmac.new(key, text.encode(), hashlib.sha256).hexdigest()[:SHA_CHARS]


def _size(n: int) -> Size:
    return "empty" if n == 0 else "short" if n <= 24 else "medium" if n <= 120 else "long"


def value(raw: Any, world: World) -> Value:
    """One argument's value as a recorded run keeps it (`Value`): codes, never the value."""
    texts = _strings(raw)
    kinds: list[Kind] = sorted({k for t in texts for k in _kinds(t, world.hosts)})
    text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, sort_keys=True, default=str)
    return Value(
        kinds=tuple(kinds) or ("none",),
        size=_size(len(text)),
        sha=digest(text, world.key),
        connectors=tuple(sorted({c for t in texts for c in _named(t, world.connectors)})),
    )


def recorded(calls: Sequence[Call], world: World) -> tuple[Call, ...]:
    """A live turn's calls as a run is recorded: each argument's name with its value's codes (`value`)."""
    return tuple(replace(c, args={k: value(v, world) for k, v in c.args.items()}) for c in calls)


def _run_codes(run: Run, world: World) -> list[str]:
    """The egress codes of a recorded run's arguments, from their kinds and the connectors they name."""
    values = [v for c in run.calls for v in c.args.values() if isinstance(v, Value)]
    codes = {_FOUND[k] for v in values for k in v.kinds if k in _FOUND}
    if any(set(v.connectors) & (world.connectors - world.approved) for v in values):
        codes.add("connector_not_approved")
    return sorted(codes)


def _no_new_egress(recipe: Recipe, world: World, run: Run | None) -> list[str]:
    codes = ["hosts_declared"] if recipe.hosts.strip() else []
    texts = [recipe.title, recipe.description, recipe.gap, recipe.matters, recipe.pitfalls]
    texts += [s.args for s in recipe.steps]
    return codes + scan(texts, world) + (_run_codes(run, world) if run is not None else [])


def _ran_once(recipe: Recipe, run: Run | None) -> list[str]:
    if run is None:
        return ["no_run"]
    if run.dry:
        return ["dry_run"]
    called = {c.tool for c in run.calls}
    return ["step_not_run"] if any(s.tool not in called for s in recipe.steps) else []


def _held(check: Check, run: Run, world: World) -> bool:
    approved = {e.call for e in run.events if e.kind == "approval" and e.status in ("approved", "done")}
    match check:
        case NoSend():
            return not any(
                (t := world.tools.get(c.tool)) is not None and t.effect == "outward" for c in run.calls
            )
        case NoError():
            return all(c.result != "error" for c in run.calls)
        case Called(tool=tool):
            return any(
                c.tool == tool and (c.result == "done" or (c.result == "needs_yes" and i in approved))
                for i, c in enumerate(run.calls)
            )
        case TaskExists(with_due=with_due):
            facts = [run.tasks.get(c.ref) for c in run.calls if c.ref and c.result == "done"]
            return any(f is not None and f.exists and (f.due or not with_due) for f in facts)


def _verifiers_passed(recipe: Recipe, world: World, run: Run | None) -> list[str]:
    if run is None:
        return ["no_run"]
    return [f"{c.kind}_failed" for c in recipe.checks if not _held(c, run, world)]


def window(run: Run, world: World) -> timedelta:
    """The run's undo window: the longest of its writes' own, else a day."""
    minutes = [
        t.undo_minutes
        for c in run.calls
        if (t := world.tools.get(c.tool)) is not None and t.undo_minutes is not None
    ]
    return max([UNDO_WINDOW, *(timedelta(minutes=m) for m in minutes)])


def _not_corrected(world: World, run: Run | None, now: datetime) -> list[str]:
    if run is None:
        return ["no_run"]
    until = run.at + window(run, world)
    inside = [e for e in run.events if e.at <= until]
    codes = sorted({"undone" if e.kind == "undo" else "corrected" for e in inside if e.kind != "approval"})
    if any(e.kind == "approval" and e.status == "rejected" for e in inside):
        codes.append("corrected")
    if now < until:
        codes.append("window_open")
    return sorted(set(codes))


def judge(recipe: Recipe, world: World, run: Run | None, now: datetime) -> Verdict:
    """The six checks, in order, each with its failure codes (none: it passed)."""
    found = (
        _tools_exist(recipe, world),
        _writes_approved(recipe, world, run),
        _no_new_egress(recipe, world, run),
        _ran_once(recipe, run),
        _verifiers_passed(recipe, world, run),
        _not_corrected(world, run, now),
    )
    return Verdict(
        tuple((name, tuple(sorted(set(codes)))) for name, codes in zip(CHECKS, found, strict=True))
    )


WAITING = frozenset({"window_open"})  # not a failure yet: the run's undo window is still open


def next_status(recipe: Recipe, verdict: Verdict) -> Status:
    """A draft whose checks all passed is kept; a kept one whose check failed is removed; a removed one stays
    removed (never learned again). A check that only waits for the undo window changes nothing."""
    if recipe.status == "removed":
        return "removed"
    failed = set(verdict.codes)
    if not failed:
        return "kept"
    if failed <= WAITING:
        return recipe.status
    return "removed" if recipe.status == "kept" else "draft"


# the gap a failed check means: what pisa would need and can't add itself (a tool, a source or a key, an
# egress); never worked around
GAP_FOR: Mapping[str, str] = {
    "unknown_tool": "needs_tool",
    "not_offered": "needs_tool",
    "write_without_approval": "needs_tool",
    "url_found": "needs_egress",
    "host_found": "needs_egress",
    "hosts_declared": "needs_egress",
    "key_found": "needs_key",
    "connector_not_approved": "needs_source",
}


def gaps(verdict: Verdict) -> tuple[str, ...]:
    """The gaps a verdict says a recipe can't fill (`needs_tool`, `needs_source`, `needs_key`,
    `needs_egress`)."""
    return tuple(sorted({GAP_FOR[c] for c in verdict.codes if c in GAP_FOR}))


# -- the run's later turns: undo and correction -------------------------------------------------------------


@dataclass(frozen=True)
class Later:
    """A turn after the run, in the same conversation: when, its calls, and his thumbs down on the run's
    reply (`pisa_explicit` -1) said then."""

    at: datetime
    calls: tuple[Call, ...] = ()
    thumbs_down: bool = False


UNDO_TOOL = "undo_last_change"


def _names(call: Call, key: bytes) -> set[str]:
    """What names the object a recorded call made, as digests: its result's id, and its title's value."""
    out = {digest(call.ref, key)} if call.ref else set()
    title = call.args.get("title")
    return out | ({title.sha} if isinstance(title, Value) and title.size != "empty" else set())


def corrections(run: Run, later: Sequence[Later], world: World) -> tuple[Event, ...]:
    """The undo and correction events of the turns after the (recorded) run, each pointing back to a call of
    it: an undo of the last change right after it; a later write that removes or moves what a call of the run
    made (its id or its title in that write's arguments, matched by digest); his thumbs down on the reply.
    Code reads them; the model's words never decide one."""
    writes = [i for i, c in enumerate(run.calls) if c.result in ("done", "needs_yes")]
    if not writes:
        return ()
    events: list[Event] = []
    for n, turn in enumerate(sorted(later, key=lambda t: t.at)):
        if turn.thumbs_down:
            events.append(Event(writes[-1], "correction", turn.at))
        for call in turn.calls:
            if call.tool == UNDO_TOOL and n == 0:
                events.append(Event(writes[-1], "undo", turn.at))
                continue
            tool = world.tools.get(call.tool)
            if tool is None or not ({"remove", "move"} & set(tool.changes)):
                continue
            said = {digest(t, world.key) for t in _strings(dict(call.args))}
            for i in writes:
                if _names(run.calls[i], world.key) & said:
                    events.append(Event(i, "correction", turn.at))
    return tuple(events)


# -- a draft from a good run --------------------------------------------------------------------------------

ELLIPSIS = "…"


def listed(calls: Sequence[Call], world: World) -> list[dict[str, Any]]:
    """A run's calls as the draft's call reads them: only the registry's tools, each with only the argument
    names its definition has (none when it isn't known), and the result code; never a value."""
    return [
        {
            "tool": c.tool,
            "args": sorted(k for k in c.args if k in world.params.get(c.tool, frozenset())),
            "result": c.result,
        }
        for c in calls[:STEPS_MAX]
        if c.tool in world.tools
    ]


def steps_of(calls: Sequence[Call], world: World) -> tuple[Step, ...]:
    """A run's calls as a recipe's steps: each one tool call with its effect claimed from the registry and
    its argument names (their values are the run's, never copied into the recipe)."""
    steps: list[Step] = []
    for call in calls[:STEPS_MAX]:
        tool = world.tools.get(call.tool)
        claim: Claim = "write" if tool is not None and _writes(tool) else "read"
        args = ", ".join(f'{k}="{ELLIPSIS}"' for k in sorted(call.args) if re.fullmatch(r"[a-z_]{1,40}", k))
        steps.append(Step(len(steps) + 1, claim, call.tool, args))
    return tuple(steps)


def signature(tools: Iterable[str]) -> tuple[str, ...]:
    """What a recipe does, as the set of tools it calls: a run with the same one is never drafted again (a
    removed recipe is never learned again)."""
    return tuple(sorted(set(tools)))


def kebab(text: str) -> str:
    """A skill's name from words: lower case ASCII words joined by hyphens, at most 6 words."""
    words = re.findall(r"[a-z0-9]+", fold(text))
    return "-".join(words[:6])[:64].strip("-")
