"""`load(roots)`: read the catalog, check all of it, and return it frozen, or raise `CatalogError` with every
problem found.

Senses (`senses/<sense>.toml`) and retention classes (`retention.toml`) are read with the rest, and so are the
graph's types (`types/`) and matters (`matters/`): see `pisa.catalog.graph`.

Three passes, in this order:
1. Shape: each file parses and fits its schema. Unknown keys are refused, closed enums are checked.
2. References: every name used is declared (states, kinds, actions, roles, lanes, entity kinds, tools).
3. Engine invariants: what the engine and the gate rely on (reachability, closing, partition, fallback).

A pass that finds a problem stops the next one: a reference check on a file that did not parse would only
add noise. Nothing is skipped, defaulted or guessed: the caller stops the process on `CatalogError`.
Error text carries relative file paths, TOML paths and codes only, never text from a file.
"""

import ast
import re
import tomllib
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml
from pydantic import BaseModel, ValidationError

from pisa.catalog import graph
from pisa.catalog.acts import CLOSING_ACTS, COMMITMENT_ACTS
from pisa.catalog.digest import Digest, compute_digest
from pisa.catalog.models import (
    ADAPTER_METHODS,
    CLOUD_ORDER,
    FILTER_SENSE,
    LOADED,
    NEW,
    RECIPE_SOURCE,
    ActionKindDecl,
    AsClass,
    BaseKind,
    FrontMatter,
    KeyKindDecl,
    Locale,
    Playbook,
    Retention,
    Sense,
    Skill,
    Source,
    Tiers,
    ToolDecl,
    Vocabulary,
)
from pisa.catalog.tiers import FIXED_ROWS

BUILTIN_ROOT = Path(__file__).resolve().parent

# The `pisa.*` keys a skill's `metadata` may carry. Any other `pisa.` key is refused.
_RECIPE_PREFIX = "pisa.recipe."
# a recipe's own keys (`pisa.source: "recipe"`): the gap it answers, its hosts (always empty), the run it was
# drafted from, when its checks passed
_RECIPE_KEYS = frozenset(f"{_RECIPE_PREFIX}{k}" for k in ("gap", "hosts", "from", "kept_at"))
_PISA_KEYS = frozenset({"pisa.status", "pisa.tools", "pisa.pin", "pisa.title", "pisa.source"}) | _RECIPE_KEYS
_CODE = re.compile(r"^[a-z][a-z0-9_]*$")
_LOCALE = re.compile(r"[a-z]{2,3}(-[A-Za-z0-9]{2,8})*")  # a locale file's name: `en`, `it`, `pt-BR`


@dataclass(frozen=True, order=True)
class Problem:
    file: str  # relative to its catalog root; `@2/...` for the second root and so on
    path: str  # the TOML or front matter path inside the file; "" for the file as a whole
    code: str

    def __str__(self) -> str:
        return f"{self.file}: {self.path or '-'}: {self.code}"


class CatalogError(Exception):
    """Every problem the three passes found, sorted. Never carries the text of a file."""

    def __init__(self, problems: Iterable[Problem]) -> None:
        self.problems = tuple(sorted(set(problems)))
        super().__init__("catalog refused:\n" + "\n".join(f"  {p}" for p in self.problems))

    @property
    def codes(self) -> frozenset[str]:
        return frozenset(p.code for p in self.problems)


@dataclass(frozen=True)
class Catalog:
    """The whole catalog, validated. Nothing here is mutable by convention and every view is derived."""

    playbooks: Mapping[str, Playbook]
    sources: Mapping[str, Source]
    skills: Mapping[
        str, Skill
    ]  # reviewed skills only: a draft is not loaded, and a recipe file is refused (recipes are his rows)
    tools: Mapping[str, ToolDecl]
    tiers: Tiers
    vocabulary: Vocabulary
    senses: Mapping[str, Sense]  # the observation format's senses: the type, cloud ceiling and filter rule
    retention: Retention
    graph: graph.GraphTypes  # node and edge types, event kinds and matters (the graph's catalog)
    digest: Digest
    # Merged views: the base vocabulary plus what each playbook adds. Equal names have equal meaning.
    kinds: Mapping[str, BaseKind]
    action_kinds: Mapping[str, ActionKindDecl]
    entity_kinds: frozenset[str]
    key_kinds: Mapping[str, KeyKindDecl]
    org_kinds: frozenset[str]
    fallback: str | None
    locales: Mapping[str, Locale]  # the kernel's own words, by locale; `en` is complete


# -- reading -----------------------------------------------------------------------------------------------


class _Problems:
    def __init__(self) -> None:
        self.found: list[Problem] = []

    def add(self, file: str, path: str, code: str) -> None:
        self.found.append(Problem(file, path, code))

    def __bool__(self) -> bool:
        return bool(self.found)


def _error_code(err: Mapping[str, Any]) -> str:
    kind = err["type"]
    if kind == "extra_forbidden":
        return "unknown_key"
    if kind == "missing":
        return "missing"
    if kind in ("literal_error", "enum"):
        return "bad_value"
    if kind == "string_pattern_mismatch":
        return "bad_name"
    if kind == "value_error":
        code = str(err.get("ctx", {}).get("error", ""))
        return code if _CODE.match(code) else "bad_value"
    if kind in ("too_short", "too_long", "greater_than_equal", "less_than_equal"):
        return "out_of_range"
    return "bad_type"


def _check[M: BaseModel](
    model: type[M], data: Any, file: str, problems: _Problems, prefix: str = ""
) -> M | None:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        for err in exc.errors():
            path = ".".join(str(p) for p in err["loc"])
            problems.add(file, ".".join(x for x in (prefix, path) if x), _error_code(err))
        return None


def _read(path: Path, file: str, problems: _Problems) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        problems.add(file, "", "unreadable")
        return None


def _toml(path: Path, file: str, problems: _Problems) -> dict[str, Any] | None:
    text = _read(path, file, problems)
    if text is None:
        return None
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        problems.add(file, "", "toml_syntax")
        return None


class _UniqueKeyLoader(yaml.SafeLoader):
    """`safe_load` that refuses a key written twice, as TOML does."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[Any] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if key in seen:
                raise yaml.YAMLError("duplicate_key")
            seen.add(key)
        return super().construct_mapping(node, deep)


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n"))


def _skill(folder: Path, file: str, problems: _Problems) -> Skill | None:
    raw = _read(folder / "SKILL.md", file, problems)
    if raw is None:
        return None
    ok = True
    references: dict[str, str] = {}
    refs = folder / "references"
    for entry in sorted(folder.iterdir()):
        if entry.name == "SKILL.md":
            continue
        if entry.name == "scripts":
            problems.add(f"{file[: -len('SKILL.md')]}scripts", "", "skill_scripts_refused")
            ok = False
        elif entry != refs:
            problems.add(f"{file[: -len('SKILL.md')]}{entry.name}", "", "unexpected_entry")
            ok = False
    if refs.is_dir():
        for ref in sorted(refs.iterdir()):
            rel = f"{file[: -len('SKILL.md')]}references/{ref.name}"
            if not (ref.is_file() and ref.suffix == ".md"):
                problems.add(rel, "", "unexpected_entry")
                ok = False
            elif (text := _read(ref, rel, problems)) is not None:
                references[ref.name] = _nfc(text).strip()
            else:
                ok = False
    skill = _skill_text(raw, file, problems, references)
    return skill if ok else None


def _recipe_keys(
    file: str, status: str, source: object, pisa: Mapping[str, str], problems: _Problems
) -> bool:
    """A recipe (`pisa.source: "recipe"`) carries every `pisa.recipe.*` key, a status of its own (draft, kept,
    removed) and an empty hosts list (a recipe adds no egress); no other skill carries any of them, or those
    statuses."""
    ok = True
    if source == RECIPE_SOURCE:
        for key in sorted(_RECIPE_KEYS - pisa.keys()):
            problems.add(file, f"metadata.{key}", "missing")
            ok = False
        if status == "reviewed":
            problems.add(file, "metadata.pisa.status", "bad_value")
            ok = False
        if pisa.get("pisa.recipe.hosts", "").strip():
            problems.add(file, "metadata.pisa.recipe.hosts", "recipe_hosts_not_empty")
            ok = False
        if "pisa.pin" in pisa:
            problems.add(file, "metadata.pisa.pin", "recipe_pinned")
            ok = False
    else:
        for key in sorted(_RECIPE_KEYS & pisa.keys()):
            problems.add(file, f"metadata.{key}", "recipe_key_outside_recipe")
            ok = False
        if status in ("kept", "removed"):
            problems.add(file, "metadata.pisa.status", "bad_value")
            ok = False
    return ok


def _skill_text(
    raw: str, file: str, problems: _Problems, references: Mapping[str, str] | None = None
) -> Skill | None:
    """A `SKILL.md`'s text as the catalog holds it, or None with its problems added."""
    match = re.match(r"^---\n(.*?)\n---[ \t]*(?:\n(.*))?$", raw.replace("\r\n", "\n"), re.DOTALL)
    if not match:
        problems.add(file, "", "no_front_matter")
        return None
    try:
        meta = yaml.load(match.group(1), Loader=_UniqueKeyLoader)  # noqa: S506 - SafeLoader subclass
    except yaml.YAMLError:
        problems.add(file, "", "yaml_syntax")
        return None
    if not isinstance(meta, dict):
        problems.add(file, "", "front_matter_not_a_map")
        return None
    front = _check(FrontMatter, meta, file, problems)
    if front is None:
        return None
    pisa = {k: v for k, v in front.metadata.items() if k.startswith("pisa.")}
    ok = True
    for key in pisa.keys() - _PISA_KEYS:
        problems.add(file, f"metadata.{key}", "unknown_key")
        ok = False
    for key in ("pisa.status", "pisa.title"):
        if key not in pisa:
            problems.add(file, f"metadata.{key}", "missing")
            ok = False
    tools = [t.strip() for t in pisa.get("pisa.tools", "").split(",")] if "pisa.tools" in pisa else []
    if "" in tools:
        problems.add(file, "metadata.pisa.tools", "bad_value")
        ok = False
    if not _recipe_keys(file, pisa.get("pisa.status", ""), pisa.get("pisa.source"), pisa, problems):
        ok = False
    if not ok:
        return None
    return _check(
        Skill,
        {
            "name": front.name,
            "description": front.description,
            "license": front.license,
            "compatibility": front.compatibility,
            "metadata": {k: v for k, v in front.metadata.items() if not k.startswith("pisa.")},
            "status": pisa["pisa.status"],
            "title": pisa["pisa.title"],
            "tools": tools,
            "pin": pisa.get("pisa.pin"),
            "source": pisa.get("pisa.source"),
            "body": _nfc(match.group(2) or "").strip(),
            "references": dict(references or {}),
            "recipe": {k.removeprefix(_RECIPE_PREFIX): v for k, v in pisa.items() if k in _RECIPE_KEYS},
        },
        file,
        problems,
    )


def skill_from_text(text: str, file: str = "SKILL.md") -> tuple[Skill | None, tuple[Problem, ...]]:
    """One `SKILL.md`'s text, checked as the loader checks a skill's file (its shape and its `pisa.*` keys, a
    recipe's own included): the skill, or None and every problem found. No folder, no references."""
    problems = _Problems()
    skill = _skill_text(text, file, problems)
    return (skill if not problems else None), tuple(sorted(set(problems.found)))


def _adapter_methods(path: Path, cls: str) -> set[str] | None:
    """The method names of class `cls` in the adapter's source, read without importing it (a catalog root may
    hold code the process has not decided to run)."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == cls:
            return {n.name for n in node.body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)}
    return None


@dataclass
class _Parsed:
    playbooks: dict[str, tuple[str, Playbook]]  # name -> (file, model)
    sources: dict[str, tuple[str, Source]]
    skills: dict[str, tuple[str, Skill]]
    locales: dict[str, tuple[str, Locale]]  # locale -> (file, model)
    senses: dict[str, tuple[str, Sense]]  # sense -> (file, model)
    tiers: tuple[str, Tiers] | None = None
    vocabulary: tuple[str, Vocabulary] | None = None
    retention: tuple[str, Retention] | None = None


def _read_roots(roots: Sequence[Path], problems: _Problems) -> _Parsed:
    parsed = _Parsed({}, {}, {}, {}, {}, None, None, None)
    singles: dict[str, list[tuple[str, Path]]] = {"tiers": [], "vocabulary": [], "retention": []}

    def put(kind: str, store: dict[str, Any], name: str, file: str, model: Any) -> None:
        if name in store:
            problems.add(file, "name", "duplicate_name")
        else:
            store[name] = (file, model)

    for index, root in enumerate(roots):
        tag = "" if index == 0 else f"@{index + 1}/"
        for single in singles:
            if (root / f"{single}.toml").is_file():
                singles[single].append((f"{tag}{single}.toml", root / f"{single}.toml"))
        pb_dir = root / "playbooks"
        if pb_dir.is_dir():
            for path in sorted(pb_dir.iterdir()):
                file = f"{tag}playbooks/{path.name}"
                if not (path.is_file() and path.suffix == ".toml"):
                    problems.add(file, "", "unexpected_entry")
                    continue
                data = _toml(path, file, problems)
                pb = _check(Playbook, data, file, problems) if data is not None else None
                if pb is None:
                    continue
                if pb.name != path.stem:
                    problems.add(file, "name", "name_not_file")
                put("playbook", parsed.playbooks, pb.name, file, pb)
        src_dir = root / "sources"
        if src_dir.is_dir():
            for folder in sorted(src_dir.iterdir()):
                file = f"{tag}sources/{folder.name}/source.toml"
                if not (folder.is_dir() and (folder / "source.toml").is_file()):
                    problems.add(f"{tag}sources/{folder.name}", "", "unexpected_entry")
                    continue
                data = _toml(folder / "source.toml", file, problems)
                src = _check(Source, data, file, problems) if data is not None else None
                if src is None:
                    continue
                if src.name != folder.name:
                    problems.add(file, "name", "name_not_folder")
                module, _, cls = src.adapter.partition(":")
                methods = _adapter_methods(folder / f"{module}.py", cls)
                if methods is None:
                    problems.add(file, "adapter", "adapter_not_found")
                elif not set(ADAPTER_METHODS) <= methods:
                    problems.add(file, "adapter", "adapter_breaks_protocol")
                put("source", parsed.sources, src.name, file, src)
        loc_dir = root / "locales"
        if loc_dir.is_dir():
            for path in sorted(loc_dir.iterdir()):
                file = f"{tag}locales/{path.name}"
                if not (path.is_file() and path.suffix == ".toml" and _LOCALE.fullmatch(path.stem)):
                    problems.add(file, "", "unexpected_entry")
                    continue
                data = _toml(path, file, problems)
                loc = _check(Locale, data, file, problems) if data is not None else None
                if loc is not None:
                    put("locale", parsed.locales, path.stem, file, loc)
        sense_dir = root / "senses"
        if sense_dir.is_dir():
            for path in sorted(sense_dir.iterdir()):
                file = f"{tag}senses/{path.name}"
                if not (path.is_file() and path.suffix == ".toml"):
                    problems.add(file, "", "unexpected_entry")
                    continue
                data = _toml(path, file, problems)
                sense = _check(Sense, data, file, problems) if data is not None else None
                if sense is None:
                    continue
                if sense.source.sense != path.stem:
                    problems.add(file, "source.sense", "name_not_file")
                put("sense", parsed.senses, path.stem, file, sense)
        sk_dir = root / "skills"
        if sk_dir.is_dir():
            for folder in sorted(sk_dir.iterdir()):
                file = f"{tag}skills/{folder.name}/SKILL.md"
                if not (folder.is_dir() and (folder / "SKILL.md").is_file()):
                    problems.add(f"{tag}skills/{folder.name}", "", "unexpected_entry")
                    continue
                skill = _skill(folder, file, problems)
                if skill is None:
                    continue
                if skill.source == RECIPE_SOURCE:  # a recipe is his row, loaded by `recipes.loadable` only
                    problems.add(file, "metadata.pisa.source", "recipe_in_catalog")
                    continue
                if skill.name != folder.name:
                    problems.add(file, "name", "name_not_folder")
                put("skill", parsed.skills, skill.name, file, skill)

    if "en" not in parsed.locales:
        problems.add("locales/en.toml", "", "missing_file")
    elif parsed.locales["en"][1].card is None:
        problems.add("locales/en.toml", "card", "missing_card")
    if "it" not in parsed.locales:  # the briefing's diff is in Italian for an Italian user
        problems.add("locales/it.toml", "", "missing_file")

    for kind, cls in (("tiers", Tiers), ("vocabulary", Vocabulary), ("retention", Retention)):
        found = singles[kind]
        if not found:
            problems.add(f"{kind}.toml", "", "missing_file")
        elif len(found) > 1:
            for file, _ in found[1:]:
                problems.add(file, "", "duplicate_file")
        if found:
            file, path = found[0]
            data = _toml(path, file, problems)
            model = _check(cls, data, file, problems) if data is not None else None
            if model is not None:
                setattr(parsed, kind, (file, model))
    return parsed


# -- pass 2: references ------------------------------------------------------------------------------------


def _merge_vocabulary(
    parsed: _Parsed, problems: _Problems
) -> tuple[dict[str, ActionKindDecl], set[str], dict[str, KeyKindDecl], set[str]]:
    """The base lists plus each playbook's additions. Two declarations of one name must be equal."""
    assert parsed.vocabulary is not None
    voc = parsed.vocabulary[1]
    actions: dict[str, ActionKindDecl] = dict(voc.action_kinds)
    entities: set[str] = set(voc.entity_kinds)
    keys: dict[str, KeyKindDecl] = dict(voc.key_kinds)
    orgs: set[str] = set(voc.org_kinds)
    for file, pb in (v for _, v in sorted(parsed.playbooks.items())):
        for kind, decl in pb.action_kinds.items():
            if actions.setdefault(kind, decl) != decl:
                problems.add(file, f"action_kinds.{kind}", "declared_twice_differently")
        for kind, key_decl in pb.key_kinds.items():
            if keys.setdefault(kind, key_decl) != key_decl:
                problems.add(file, f"key_kinds.{kind}", "declared_twice_differently")
        entities.update(pb.entity_kinds)
        orgs.update(pb.org_kinds)
    if sum(1 for a in actions.values() if not a.placeable) != 1:
        problems.add("vocabulary.toml", "action_kinds", "need_exactly_one_unplaceable_action_kind")
    for kind, key_decl in keys.items():
        if key_decl.entity not in entities:
            problems.add("vocabulary.toml", f"key_kinds.{kind}.entity", "undeclared_entity_kind")
    return actions, entities, keys, orgs


def _check_playbook_refs(
    file: str,
    pb: Playbook,
    actions: Mapping[str, ActionKindDecl],
    entities: set[str],
    base_kinds: Mapping[str, BaseKind],
    problems: _Problems,
) -> None:
    states = set(pb.states)
    add = lambda path, code: problems.add(file, path, code)  # noqa: E731
    if pb.entity_kind not in entities:
        add("entity_kind", "undeclared_entity_kind")
    for state in pb.terminal.keys() - states:
        add(f"terminal.{state}", "undeclared_state")
    starts = {s.event for s in pb.start}
    for i, start in enumerate(pb.start):
        if start.event not in pb.kinds:
            add(f"start.{i}.event", "undeclared_kind")
        elif pb.kinds[start.event].refers_to != "optional":
            add(f"kinds.{start.event}.refers_to", "start_kind_must_be_optional")
    for name, kind in pb.kinds.items():
        if name not in starts and kind.refers_to != "required":
            add(f"kinds.{name}.refers_to", "non_start_kind_must_be_required")
        base = base_kinds.get(name)
        if base is not None and (
            kind.act,
            kind.request,
            kind.request_if,
            kind.sets,
            kind.tracks_when,
            kind.category,
        ) != (
            base.act,
            base.request,
            base.request_if,
            base.sets,
            base.tracks_when,
            base.category,
        ):
            add(f"kinds.{name}", "kind_differs_from_vocabulary")
    for i, rule in enumerate(pb.rules):
        if rule.event not in pb.kinds:
            add(f"rules.{i}.event", "undeclared_kind")
        if rule.to not in states:
            add(f"rules.{i}.to", "undeclared_state")
        for state in rule.from_:
            if state != NEW and state not in states:
                add(f"rules.{i}.from", "undeclared_state")
    for key, action in pb.actions.items():
        decl = actions.get(action.kind)
        if decl is None:
            add(f"actions.{key}.kind", "undeclared_action_kind")
        elif not decl.placeable:
            add(f"actions.{key}.kind", "action_kind_not_placeable")
        if action.discharges and not (
            action.task
            and any(
                p.key == key and p.source == "playbook" and p.when in ("always", "no_request")
                for p in pb.placements
            )
        ):
            # only a task the playbook itself places, with no request open, is a step the matter expects
            add(f"actions.{key}.discharges", "discharging_action_not_an_expected_step")
    flags = {k.sets for k in pb.kinds.values() if k.sets}
    for i, placement in enumerate(pb.placements):
        if placement.state not in states:
            add(f"placements.{i}.state", "undeclared_state")
        if placement.key not in pb.actions:
            add(f"placements.{i}.key", "undeclared_action")
        if placement.when.startswith("flag:") and placement.when[5:] not in flags:
            add(f"placements.{i}.when", "undeclared_flag")
    for state, role in pb.waiting.items():
        if state not in states:
            add(f"waiting.{state}", "undeclared_state")
        if role not in pb.roles:
            add(f"waiting.{state}", "undeclared_role")
    for state in pb.expect.keys() - states:
        add(f"expect.{state}", "undeclared_state")
    for state, rows in pb.effects.items():
        if state not in states:
            add(f"effects.{state}", "undeclared_state")
        for i, row in enumerate(rows):
            for field in ("if_task", "unless_task"):
                task = getattr(row, field)
                if task is not None and task not in pb.actions:
                    add(f"effects.{state}.{i}.{field}", "undeclared_action")
    if "en" not in pb.labels:
        add("labels", "missing_en_labels")
    else:
        en = pb.labels["en"]
        for state in pb.states:
            if state not in en.states:
                add(f"labels.en.states.{state}", "missing_label")
        for role in pb.roles:
            if role not in en.roles:
                add(f"labels.en.roles.{role}", "missing_label")
        for key, action in pb.actions.items():
            if action.task and key not in en.actions:
                add(f"labels.en.actions.{key}", "missing_label")
    for locale, labels in pb.labels.items():
        for state in labels.states.keys() - states:
            add(f"labels.{locale}.states.{state}", "undeclared_state")
        for role in labels.roles.keys() - pb.roles.keys():
            add(f"labels.{locale}.roles.{role}", "undeclared_role")
        for key in labels.actions.keys() - pb.actions.keys():
            add(f"labels.{locale}.actions.{key}", "undeclared_action")


def _pass_references(
    parsed: _Parsed, tools: Mapping[str, ToolDecl] | None, problems: _Problems
) -> tuple[dict[str, ActionKindDecl], set[str], dict[str, KeyKindDecl], set[str]]:
    assert parsed.vocabulary is not None and parsed.tiers is not None
    actions, entities, keys, orgs = _merge_vocabulary(parsed, problems)
    base_kinds = parsed.vocabulary[1].kinds
    for file, pb in parsed.playbooks.values():
        _check_playbook_refs(file, pb, actions, entities, base_kinds, problems)
    all_kinds = {k for _, pb in parsed.playbooks.values() for k in pb.kinds}
    for file, src in parsed.sources.values():
        for i, emit in enumerate(src.emits):
            if emit.kind not in all_kinds:
                problems.add(file, f"emits.{i}.kind", "undeclared_kind")
            if emit.playbook is not None:
                target = parsed.playbooks.get(emit.playbook)
                if target is None:
                    problems.add(file, f"emits.{i}.playbook", "undeclared_playbook")
                elif emit.kind not in target[1].kinds:
                    problems.add(file, f"emits.{i}.kind", "undeclared_kind")
    if tools is not None:
        for file, skill in parsed.skills.values():
            for name in skill.tools if skill.status in LOADED else ():
                if name not in tools:
                    problems.add(file, "metadata.pisa.tools", "undeclared_tool")
    assert parsed.retention is not None
    classes = parsed.retention[1].classes
    for file, sense in parsed.senses.values():
        decl = classes.get(sense.policy.retention)
        if decl is None:
            problems.add(file, "policy.retention", "unknown_retention_class")
        elif decl.graph_only:
            problems.add(file, "policy.retention", "graph_only_retention_class")
    retention_file = parsed.retention[0]
    for class_name, decl in classes.items():
        for layer in ("raw", "derived"):
            span = getattr(decl, layer)
            if not isinstance(span, AsClass):
                continue
            other = classes.get(span.as_class)
            where = f"classes.{class_name}.{layer}"
            if other is None:
                problems.add(retention_file, where, "unknown_retention_class")
            elif other.graph_only or isinstance(getattr(other, layer), AsClass):
                problems.add(retention_file, where, "as_class_not_a_period")
    for channel, override in parsed.retention[1].channels.items():
        for sense_name, class_name in override.classes.items():
            where = f"channels.{channel}.classes.{sense_name}"
            decl = classes.get(class_name)
            if sense_name not in parsed.senses:
                problems.add(retention_file, where, "unknown_sense")
            elif channel not in parsed.senses[sense_name][1].source.channels:
                problems.add(retention_file, where, "channel_not_allowed")
            if decl is None:
                problems.add(retention_file, where, "unknown_retention_class")
            elif decl.graph_only:
                problems.add(retention_file, where, "graph_only_retention_class")
    tiers_file, tiers = parsed.tiers
    for i, row in enumerate(tiers.rows):
        if row.lane not in tiers.lanes:
            problems.add(tiers_file, f"rows.{i}.lane", "undeclared_lane")
    return actions, entities, keys, orgs


# -- pass 3: engine invariants -----------------------------------------------------------------------------


def _check_playbook_invariants(file: str, pb: Playbook, problems: _Problems) -> None:
    add = lambda path, code: problems.add(file, path, code)  # noqa: E731
    # 2. every state has a rule into it, and every non-terminal state is reachable from a start rule
    into = {r.to for r in pb.rules}
    for state in pb.states:
        if state not in into:
            add(f"states.{state}", "state_without_rule_into_it")
    reached: set[str] = set()
    frontier = {r.to for r in pb.rules if NEW in r.from_}
    while frontier:
        reached |= frontier
        frontier = {r.to for r in pb.rules if set(r.from_) & reached} - reached
    for state in pb.states:
        if state not in pb.terminal and state not in reached:
            add(f"states.{state}", "state_unreachable")
    for i, rule in enumerate(pb.rules):
        # 3. a rule that leaves a terminal state is a reopening
        if set(rule.from_) & pb.terminal.keys() and not rule.reopens:
            add(f"rules.{i}", "leaves_terminal_without_reopens")
        # 4. closing needs an act that can close
        if rule.to in pb.terminal and (kind := pb.kinds.get(rule.event)) and kind.act not in CLOSING_ACTS:
            add(f"rules.{i}.event", "closing_by_act_that_cannot_close")


def _pass_invariants(parsed: _Parsed, problems: _Problems) -> None:
    assert parsed.tiers is not None
    # 1. equal names, equal meaning
    kinds: dict[str, tuple[str, tuple[object, ...]]] = {}
    actions: dict[str, tuple[Any, ...]] = {}
    for name, (file, pb) in sorted(parsed.playbooks.items()):
        for kind, decl in pb.kinds.items():
            seen = kinds.setdefault(kind, (name, decl.meaning))
            if seen[1] != decl.meaning:
                problems.add(file, f"kinds.{kind}", "equal_names_differ")
        for key, action in pb.actions.items():
            if actions.setdefault(key, (action.kind, action.task)) != (action.kind, action.task):
                problems.add(file, f"actions.{key}", "equal_names_differ")
        _check_playbook_invariants(file, pb, problems)
    # 5. start rules partition: two playbooks start on one kind only with disjoint debtor conditions
    starts: defaultdict[str, list[tuple[str, str | None]]] = defaultdict(list)
    for name, (_, pb) in sorted(parsed.playbooks.items()):
        for start in pb.start:
            starts[start.event].append((name, start.debtor))
    for event, owners in sorted(starts.items()):
        for i, (a, debtor_a) in enumerate(owners):
            for b, debtor_b in owners[i + 1 :]:
                if a != b and (debtor_a is None or debtor_b is None or debtor_a == debtor_b):
                    problems.add(parsed.playbooks[b][0], f"start.{event}", "start_not_a_partition")
    # 6. exactly one fallback, and its start kinds cover every commitment act for both authors
    if parsed.playbooks:
        fallbacks = [n for n, (_, pb) in sorted(parsed.playbooks.items()) if pb.fallback]
        if len(fallbacks) != 1:
            for name in fallbacks or sorted(parsed.playbooks):
                problems.add(parsed.playbooks[name][0], "fallback", "need_exactly_one_fallback")
        else:
            file, pb = parsed.playbooks[fallbacks[0]]
            covered = {(pb.kinds[s.event].act, pb.kinds[s.event].author) for s in pb.start}
            for act in COMMITMENT_ACTS:
                for author in ("owner", "counterpart"):
                    if (act, author) not in covered and (act, "any") not in covered:
                        problems.add(file, f"start.{act}.{author}", "fallback_does_not_cover_act")
    _check_tiers(*parsed.tiers, problems)
    for name, (file, sense) in sorted(parsed.senses.items()):
        _check_sense(name, file, sense, problems)


def _check_sense(name: str, file: str, sense: Sense, problems: _Problems) -> None:
    policy = sense.policy
    sees_people = re.match(FILTER_SENSE, name) is not None
    if sees_people and policy.filter != "required":
        problems.add(file, "policy.filter", "missing_filter_rule")
    if policy.filter == "required":
        if policy.people == "none_possible":
            problems.add(file, "policy.people", "filter_needs_people")
        # What a camera sees never goes to a cloud model by default; a per-provider consent may open it.
        if CLOUD_ORDER.index(policy.cloud) > CLOUD_ORDER.index("consent"):
            problems.add(file, "policy.cloud", "cloud_above_ceiling")


def _check_tiers(file: str, tiers: Tiers, problems: _Problems) -> None:
    ranks = [lane.rank for lane in tiers.lanes.values()]
    if len(set(ranks)) != len(ranks):
        problems.add(file, "lanes", "lane_ranks_not_distinct")
    lanes = list(tiers.lanes.values())
    # The fixed rows need a lane to clamp to, whatever the table says.
    if not any(not lane.replays for lane in lanes):
        problems.add(file, "lanes", "no_lane_for_fixed_rows_f1_f2_f5")
    if not any(not lane.replays and lane.surface != "storyline" for lane in lanes):
        problems.add(file, "lanes", "no_lane_for_fixed_row_f3")
    # A row whose own conditions force a fixed row must not name a lane that breaks it.
    for i, row in enumerate(tiers.rows):
        lane = tiers.lanes.get(row.lane)
        if lane is None:
            continue
        for fixed in FIXED_ROWS:
            if fixed.implied_by(row) and not fixed.allows(lane):
                problems.add(file, f"rows.{i}.lane", "row_breaks_fixed_row")


# -- the entry point ---------------------------------------------------------------------------------------


def load(roots: Sequence[Path] | None = None, *, tools: Iterable[ToolDecl] | None = None) -> Catalog:
    """Read, check and freeze the catalog of `roots` (default: the built-in one).

    `tools` are the declarations the `@tool` decorator collected. When given, their names are checked
    against the skills' `pisa.tools` and they enter the digest; when omitted, neither happens.
    """
    roots = tuple(Path(r) for r in (roots if roots is not None else (BUILTIN_ROOT,)))
    problems = _Problems()
    parsed = _read_roots(roots, problems)
    graph_files = graph.read(
        roots,
        problems.add,
        lambda model, data, file, prefix: _check(model, data, file, problems, prefix),
    )
    declared: dict[str, ToolDecl] | None = None
    if tools is not None:
        declared = {}
        for decl in tools:
            if decl.name in declared:
                problems.add("tools", decl.name, "duplicate_name")
            declared[decl.name] = decl
    if problems:
        raise CatalogError(problems.found)
    actions, entities, keys, orgs = _pass_references(parsed, declared, problems)
    graph.check(graph_files, frozenset(parsed.senses), problems.add)
    if problems:
        raise CatalogError(problems.found)
    _pass_invariants(parsed, problems)
    graph.check_invariants(graph_files, problems.add)
    if problems:
        raise CatalogError(problems.found)

    assert parsed.tiers is not None and parsed.vocabulary is not None
    playbooks = {n: pb for n, (_, pb) in sorted(parsed.playbooks.items())}
    sources = {n: s for n, (_, s) in sorted(parsed.sources.items())}
    skills = {n: s for n, (_, s) in sorted(parsed.skills.items()) if s.status in LOADED}
    tool_map = dict(sorted((declared or {}).items()))
    kinds: dict[str, BaseKind] = dict(parsed.vocabulary[1].kinds)
    for pb in playbooks.values():
        for name, decl in pb.kinds.items():
            kinds.setdefault(
                name,
                BaseKind(
                    act=decl.act,
                    author=decl.author,
                    category=decl.category,
                    request=decl.request,
                    request_if=decl.request_if,
                    sets=decl.sets,
                    tracks_when=decl.tracks_when,
                ),
            )
    fallback = next((n for n, pb in playbooks.items() if pb.fallback), None)
    locales = {n: loc for n, (_, loc) in sorted(parsed.locales.items())}
    assert parsed.retention is not None
    senses = {n: s for n, (_, s) in sorted(parsed.senses.items())}
    graph_types = graph.freeze(graph_files)
    digest = compute_digest(
        playbooks,
        sources,
        skills,
        tool_map,
        parsed.tiers[1],
        parsed.vocabulary[1],
        locales,
        senses,
        parsed.retention[1],
        graph_types,
    )
    return Catalog(
        playbooks=MappingProxyType(playbooks),
        sources=MappingProxyType(sources),
        skills=MappingProxyType(skills),
        tools=MappingProxyType(tool_map),
        tiers=parsed.tiers[1],
        vocabulary=parsed.vocabulary[1],
        senses=MappingProxyType(senses),
        retention=parsed.retention[1],
        graph=graph_types,
        digest=digest,
        kinds=MappingProxyType(dict(sorted(kinds.items()))),
        action_kinds=MappingProxyType(dict(sorted(actions.items()))),
        entity_kinds=frozenset(entities),
        key_kinds=MappingProxyType(dict(sorted(keys.items()))),
        org_kinds=frozenset(orgs),
        fallback=fallback,
        locales=MappingProxyType(locales),
    )


__all__ = ["BUILTIN_ROOT", "Catalog", "CatalogError", "Problem", "load", "skill_from_text"]
