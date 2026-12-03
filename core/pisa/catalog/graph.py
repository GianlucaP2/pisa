"""The graph's types as data: node and edge types (`types/nodes.toml`, `types/edges.toml`), event kinds
(`types/events/<kind>.toml`), matter playbooks (`matters/<kind>/matter.toml`), and the parties every user's
matters share (`parties.toml`: the carriers' mail domains, which the party route reads as anchors).

`read` parses the files of every root into `GraphFiles` (shape only); `check` checks what the names refer to
and the replay's invariants; `freeze` builds the `GraphTypes` view the tools, the plan contract and the prompt
read. Problems are reported to the loader's collector as (file, path, code), never with text from a file.

A sixth kind of matter is a new `matter.toml`, plus event kind files and node types when it needs new ones:
every rule's, every expectation's and every passive event has a kind file (a passive one is named by no rule),
every role names node types, every cue a facet.
"""

import re
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, StringConstraints, field_validator

from pisa.catalog.acts import CLOSING_ACTS, Act

NEW = "@new"
CLASSES: tuple[str, ...] = ("entity", "event", "matter")
EVENT_TEMPLATE = "event.*"
MATTER_TEMPLATE = "matter.*"

Name = Annotated[StrictStr, StringConstraints(pattern=r"^[a-z][a-z0-9_]*$", max_length=64)]
Strength = Literal["key", "structure", "name", "attribute", "appearance"]
SINGLE_STRENGTHS: tuple[str, ...] = ("key", "attribute")  # the strengths a `single` facet may have
Author = Literal["owner", "counterpart", "any"]
Lang = Annotated[StrictStr, StringConstraints(pattern=r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$")]
# "org" or "org|person": the node types a role may bind
RoleTypes = Annotated[StrictStr, StringConstraints(pattern=r"^[a-z][a-z0-9_]*(\|[a-z][a-z0-9_]*)*$")]
# one name, or alternatives: "booked|rescheduled"
Names = Annotated[StrictStr, StringConstraints(pattern=r"^[a-z][a-z0-9_]*(\|[a-z][a-z0-9_]*)*$")]
SenseName = Annotated[StrictStr, StringConstraints(pattern=r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)*$")]
# "role.facet", or "type:code" (a place the user names, such as home)
Cue = Annotated[
    StrictStr, StringConstraints(pattern=r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*|:[a-z][a-z0-9_]*)$")
]
_DURATION = r"P(?:\d+D)?(?:T(?:\d+H)?(?:\d+M)?)?"
_START = r"(?:" + _DURATION + r"|[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)"
_WINDOW_ONE = re.compile(r"^(?:stated|" + _START + "/" + _DURATION + ")$")
_FACET_START = re.compile(r"^([a-z][a-z0-9_]*)\.([a-z][a-z0-9_]*)/")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=False)


# A mail domain as the catalog states it: lower case ASCII labels (an IDNA A-label for a name that is not
# ASCII), two or more, no trailing dot
Domain = Annotated[
    StrictStr,
    StringConstraints(
        pattern=r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", max_length=253
    ),
]


# -- parties.toml ------------------------------------------------------------------------------------------


class Parties(_Model):
    """`parties.toml`: `carrier_domains`, the mail domains of the carriers that bring the user's parcels (the
    user's own list: a root of `PISA_CATALOG_DIRS` adds to the built-in one), and `carrier_roles`, the
    matter roles a carrier holds. A mail from one of these domains (or another name of its organization) is
    from the party of each matter whose playbook declares one of these roles: an anchor of catalog
    provenance, read by the party route (`perception.store.party`) beside the anchors the store's own
    supports make. `shared_providers` are the mail providers many unrelated people write from: they anchor no
    domain (the product's `party.addresses` and the simulator's gold read this one list). Every root's lists
    are joined."""

    carrier_domains: tuple[Domain, ...] = ()
    carrier_roles: tuple[Name, ...] = ()
    shared_providers: tuple[Domain, ...] = ()


# -- types/nodes.toml and types/edges.toml ---------------------------------------------------------------


class NodeType(_Model):
    class_: Literal["entity", "event", "matter"] = Field(alias="class")
    maps: StrictStr | None = None
    facets: dict[Name, Strength] = {}
    # the facets a node of this type holds one value of (a `key` or an `attribute`): two different values
    # of one of them in one cluster are a contradiction (`perception.store.contradiction`)
    single: tuple[Name, ...] = ()
    attrs: dict[Name, tuple[Name, ...]] = {}


class EdgeType(_Model):
    from_: tuple[StrictStr, ...] = Field(alias="from", min_length=1)
    to: tuple[StrictStr, ...] = Field(min_length=1)
    acts: StrictBool = False
    label: Literal["role", "free"] | None = None
    proposal: StrictBool = False
    symmetric: StrictBool = False
    same_type: StrictBool = False
    same_class: StrictBool = False


# -- types/events/<kind>.toml ------------------------------------------------------------------------------


class EventExample(_Model):
    """An invented sentence in one language; `not` marks a counter-example."""

    lang: Lang
    text: StrictStr
    not_: StrictBool = Field(default=False, alias="not")


class EventKind(_Model):
    """What an event of this kind is (`guideline`, `examples`), the act its text performs, and who must have
    written it: `owner` demands the user's own new words."""

    act: Act
    author: Author
    guideline: StrictStr
    examples: tuple[EventExample, ...] = ()

    @field_validator("guideline")
    @classmethod
    def _set(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("empty_guideline")
        return v


# -- matters/<kind>/matter.toml ----------------------------------------------------------------------------


class MatterHead(_Model):
    kind: Name
    node: StrictStr
    identity: Literal["key", "thread"]
    stakes: Literal["normal", "money", "health", "legal"]
    required_roles: tuple[Name, ...] = ()
    follows: tuple[Name, ...] = ()
    fallback: StrictBool = False
    corroboration: Literal["any_author", "other_author"] = "any_author"


class MatterStates(_Model):
    all: tuple[Name, ...] = Field(min_length=1)
    terminal: dict[Name, Literal["done", "cancelled"]] = {}
    waiting: dict[Name, Name] = {}

    @field_validator("all")
    @classmethod
    def _unique(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(v)) != len(v):
            raise ValueError("duplicate_state")
        return v


class MatterRule(_Model):
    event: Name
    from_: tuple[Name | Literal["@new"], ...] = Field(alias="from", min_length=1)
    to: Name
    debtor: Literal["owner", "not_owner"] | None = None
    binds: tuple[Name, ...] = ()
    actor: Literal["any", "owner", "other"] = "any"
    reopens: StrictBool = False
    repeatable: StrictBool = False
    tracks_when: StrictBool = False
    guard: Literal["when_time_or_key_changed", "owner_report"] | None = None
    # a step that moves money: like a terminal step, the replay applies it only on a `confirmed` link (V14)
    money: StrictBool = False


class AfterNo(_Model):
    """What the playbook does when the user says an overdue event has not happened (M6): the line is armed
    again with this `window`, counted from the user's no, and this follow-up when it passes."""

    window: StrictStr
    on_miss: Literal["ask", "remind", "ignore"]

    @field_validator("window")
    @classmethod
    def _window(cls, v: str) -> str:
        if not all(_WINDOW_ONE.match(one) for one in v.split("|")):
            raise ValueError("bad_window")
        return v


class Expectation(_Model):
    in_: Names = Field(alias="in")
    event: Names
    by: Name
    window: StrictStr
    senses: tuple[SenseName, ...] = Field(min_length=1)
    cues: tuple[Cue, ...] = ()
    on_miss: Literal["ask", "remind", "ignore"]
    moves_state: StrictBool = True
    # the grace period: business days in the user's time zone (Saturday and Sunday are no business days) after
    # the window's end before the expectation is missed (A1's ruling: a step a day late is no alarm)
    grace: int = Field(default=1, ge=0, le=10, strict=True)
    after_no: AfterNo | None = None

    @field_validator("window")
    @classmethod
    def _window(cls, v: str) -> str:
        if not all(_WINDOW_ONE.match(one) for one in v.split("|")):
            raise ValueError("bad_window")
        return v


class Matter(_Model):
    matter: MatterHead
    state: MatterStates
    roles: dict[Name, RoleTypes] = Field(min_length=1)
    rules: tuple[MatterRule, ...] = Field(min_length=1)
    expect: tuple[Expectation, ...] = ()
    # the event kinds the matter takes in that no rule names: evidence of the matter that never moves its
    # state (the replay records them as `context`), declared so that every step the matter knows is here
    passive: tuple[Name, ...] = ()

    def role_types(self, role: str) -> tuple[str, ...]:
        """The node types role `role` may bind (empty for a role the matter does not have)."""
        return tuple(self.roles[role].split("|")) if role in self.roles else ()


# -- the frozen view ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class GraphTypes:
    """The node types (templates included), edge types, event kinds and matters, checked."""

    nodes: Mapping[str, NodeType] = field(default_factory=lambda: MappingProxyType({}))
    edges: Mapping[str, EdgeType] = field(default_factory=lambda: MappingProxyType({}))
    events: Mapping[str, EventKind] = field(default_factory=lambda: MappingProxyType({}))
    matters: Mapping[str, Matter] = field(default_factory=lambda: MappingProxyType({}))
    carrier_domains: frozenset[str] = frozenset()  # `parties.toml`, every root's
    carrier_roles: frozenset[str] = frozenset()
    shared_providers: frozenset[str] = frozenset()  # `parties.toml`: the mail providers that anchor no domain

    def node_type(self, name: str) -> NodeType | None:
        """The declaration a node type name falls under: an entity type itself, `event.<kind>` for a declared
        event kind, `matter.<kind>` for a declared matter. None for any other name."""
        head, dot, tail = name.partition(".")
        if not dot:
            found = self.nodes.get(name)
            return found if found is not None and found.class_ == "entity" else None
        if head == "event" and tail in self.events:
            return self.nodes.get(EVENT_TEMPLATE)
        if head == "matter" and tail in self.matters:
            return self.nodes.get(MATTER_TEMPLATE)
        return None

    def node_class(self, name: str) -> str | None:
        decl = self.node_type(name)
        return decl.class_ if decl is not None else None

    def facets_of(self, name: str) -> Mapping[str, str]:
        """The facets (name -> strength) a node of type `name` may hold: an entity type's own; for an event,
        every facet an entity type declares (an event states the keys and names of what it concerns: the order
        number of an order placed); none for a matter."""
        decl = self.node_type(name)
        if decl is None or decl.class_ == "matter":
            return {}
        if decl.class_ == "entity":
            return decl.facets
        return {f: s for d in self.nodes.values() if d.class_ == "entity" for f, s in d.facets.items()}

    def single_of(self, name: str) -> frozenset[str]:
        """The single-valued facets of a node of type `name`: an entity type's own `single`; for an event,
        each facet name that every entity type declaring it lists as single (an event states the values of
        what it concerns); none for a matter."""
        decl = self.node_type(name)
        if decl is None or decl.class_ == "matter":
            return frozenset()
        if decl.class_ == "entity":
            return frozenset(decl.single)
        entities = [d for d in self.nodes.values() if d.class_ == "entity"]
        return frozenset(
            f for d in entities for f in d.single if all(f in e.single for e in entities if f in e.facets)
        )

    @property
    def entity_types(self) -> tuple[str, ...]:
        return tuple(n for n, d in self.nodes.items() if d.class_ == "entity")

    def matter_of(self, node_type: str) -> Matter | None:
        """The matter whose node type is `node_type` (`matter.purchase`), or None."""
        head, _, tail = node_type.partition(".")
        return self.matters.get(tail) if head == "matter" else None

    def carriers_of(self, node_type: str) -> frozenset[str]:
        """The catalog's carrier domains, for a matter whose playbook declares a carrier role; else none."""
        m = self.matter_of(node_type)
        if m is None or not self.carrier_roles & set(m.roles):
            return frozenset()
        return self.carrier_domains


# -- reading -----------------------------------------------------------------------------------------------

Add = Callable[[str, str, str], None]  # (file, path, code)
Check = Callable[..., Any]  # the loader's `_check(model, data, file, problems)`, curried with the problems


@dataclass
class GraphFiles:
    nodes: dict[str, tuple[str, NodeType]] = field(default_factory=dict)
    edges: dict[str, tuple[str, EdgeType]] = field(default_factory=dict)
    events: dict[str, tuple[str, EventKind]] = field(default_factory=dict)
    matters: dict[str, tuple[str, Matter]] = field(default_factory=dict)
    parties: list[tuple[str, Parties]] = field(default_factory=list)  # (file, model) per root that has one


def _toml(path: Path, file: str, add: Add) -> dict[str, Any] | None:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        add(file, "", "unreadable")
    except tomllib.TOMLDecodeError:
        add(file, "", "toml_syntax")
    return None


def _put(store: dict[str, Any], name: str, file: str, model: Any, add: Add, path: str = "name") -> None:
    if name in store:
        add(file, path, "duplicate_name")
    else:
        store[name] = (file, model)


def read(roots: Sequence[Path], add: Add, check: Check) -> GraphFiles:
    """Parse `types/`, `matters/` and `parties.toml` of every root. A root may hold none of them."""
    out = GraphFiles()
    for index, root in enumerate(roots):
        tag = "" if index == 0 else f"@{index + 1}/"
        if (root / "parties.toml").is_file():
            file = f"{tag}parties.toml"
            data = _toml(root / "parties.toml", file, add)
            parties = check(Parties, data, file, "") if data is not None else None
            if parties is not None:
                out.parties.append((file, parties))
        for kind, store, model in (("nodes", out.nodes, NodeType), ("edges", out.edges, EdgeType)):
            path = root / "types" / f"{kind}.toml"
            if not path.is_file():
                continue
            file = f"{tag}types/{kind}.toml"
            data = _toml(path, file, add)
            for name, value in (data or {}).items():
                decl = check(model, value, file, name)
                if decl is not None:
                    _put(store, name, file, decl, add, name)
        events = root / "types" / "events"
        if events.is_dir():
            for path in sorted(events.iterdir()):
                file = f"{tag}types/events/{path.name}"
                if not (
                    path.is_file() and path.suffix == ".toml" and re.fullmatch(r"[a-z][a-z0-9_]*", path.stem)
                ):
                    add(file, "", "unexpected_entry")
                    continue
                data = _toml(path, file, add)
                decl = check(EventKind, data, file, "") if data is not None else None
                if decl is not None:
                    _put(out.events, path.stem, file, decl, add)
        matters = root / "matters"
        if matters.is_dir():
            for folder in sorted(matters.iterdir()):
                file = f"{tag}matters/{folder.name}/matter.toml"
                if not (folder.is_dir() and (folder / "matter.toml").is_file()):
                    add(f"{tag}matters/{folder.name}", "", "unexpected_entry")
                    continue
                data = _toml(folder / "matter.toml", file, add)
                decl = check(Matter, data, file, "") if data is not None else None
                if decl is None:
                    continue
                if decl.matter.kind != folder.name:
                    add(file, "matter.kind", "name_not_folder")
                _put(out.matters, decl.matter.kind, file, decl, add, "matter.kind")
    return out


# -- references and invariants -----------------------------------------------------------------------------


def _check_nodes(files: GraphFiles, add: Add) -> None:
    for name, (file, decl) in files.nodes.items():
        template = {EVENT_TEMPLATE: "event", MATTER_TEMPLATE: "matter"}.get(name)
        if template is not None:
            if decl.class_ != template:
                add(file, name, "template_class_differs")
        elif not re.fullmatch(r"[a-z][a-z0-9_]*", name):
            add(file, name, "bad_name")
        elif decl.class_ != "entity":
            add(file, name, "only_entities_are_named_types")
        if decl.attrs and decl.class_ != "event":
            add(file, f"{name}.attrs", "attrs_only_on_events")
        if decl.facets and decl.class_ != "entity":
            add(file, f"{name}.facets", "facets_only_on_entities")
        if len(set(decl.single)) != len(decl.single):
            add(file, f"{name}.single", "duplicate_name")
        for facet in decl.single:
            if facet not in decl.facets:
                add(file, f"{name}.single.{facet}", "undeclared_facet")
            elif decl.facets[facet] not in SINGLE_STRENGTHS:
                add(file, f"{name}.single.{facet}", "single_needs_key_or_attribute")
    strengths: dict[str, str] = {}
    for name, (file, decl) in sorted(files.nodes.items()):
        for facet, strength in decl.facets.items():
            if strengths.setdefault(facet, strength) != strength:
                add(file, f"{name}.facets.{facet}", "facet_strength_differs")
    if (files.events or files.matters) and not files.nodes:
        add("types/nodes.toml", "", "missing_file")
    for template, what in ((EVENT_TEMPLATE, files.events), (MATTER_TEMPLATE, files.matters)):
        if what and template not in files.nodes:
            add("types/nodes.toml", template, "missing_template")


def _check_edges(files: GraphFiles, add: Add) -> None:
    entities = {n for n, (_, d) in files.nodes.items() if d.class_ == "entity"}
    ends = {"*", *CLASSES, *entities}
    for name, (file, decl) in files.edges.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
            add(file, name, "bad_name")
        for side, values in (("from", decl.from_), ("to", decl.to)):
            for value in values:
                if value not in ends:
                    add(file, f"{name}.{side}", "unknown_node_type")
        if decl.label == "role" and decl.from_ != ("matter",):
            add(file, f"{name}.label", "role_needs_a_matter")


def _alternatives(value: str) -> list[str]:
    return value.split("|")


def _check_matter(
    kind: str, file: str, m: Matter, files: GraphFiles, senses: frozenset[str], add: Add
) -> None:
    entities = {n: d for n, (_, d) in files.nodes.items() if d.class_ == "entity"}
    states = set(m.state.all)
    if m.matter.node != f"matter.{kind}":
        add(file, "matter.node", "node_not_matter_kind")
    for state in m.state.terminal.keys() - states:
        add(file, f"state.terminal.{state}", "undeclared_state")
    for state, role in m.state.waiting.items():
        if state not in states:
            add(file, f"state.waiting.{state}", "undeclared_state")
        if role not in m.roles:
            add(file, f"state.waiting.{state}", "undeclared_role")
    for role in m.roles:
        for type_ in m.role_types(role):
            if type_ not in entities:
                add(file, f"roles.{role}", "unknown_node_type")
    for role in m.matter.required_roles:
        if role not in m.roles:
            add(file, "matter.required_roles", "undeclared_role")
    for other in m.matter.follows:
        if other not in files.matters:
            add(file, "matter.follows", "undeclared_matter")
    for i, rule in enumerate(m.rules):
        if rule.event not in files.events:
            add(file, f"rules.{i}.event", "undeclared_event")
        if rule.to not in states:
            add(file, f"rules.{i}.to", "undeclared_state")
        for state in rule.from_:
            if state != NEW and state not in states:
                add(file, f"rules.{i}.from", "undeclared_state")
        for role in rule.binds:
            if role not in m.roles:
                add(file, f"rules.{i}.binds", "undeclared_role")
    named = {r.event for r in m.rules}
    for i, event in enumerate(m.passive):
        if event not in files.events:
            add(file, f"passive.{i}", "undeclared_event")
        if event in named:
            add(file, f"passive.{i}", "passive_event_has_a_rule")
    if len(set(m.passive)) != len(m.passive):
        add(file, "passive", "duplicate_event")
    for i, exp in enumerate(m.expect):
        where = f"expect.{i}"
        for state in _alternatives(exp.in_):
            if state not in states:
                add(file, f"{where}.in", "undeclared_state")
        for event in _alternatives(exp.event):
            if event not in files.events:
                add(file, f"{where}.event", "undeclared_event")
        if exp.by != "owner" and exp.by not in m.roles:
            add(file, f"{where}.by", "undeclared_role")
        for sense in exp.senses:
            if sense not in senses:
                add(file, f"{where}.senses", "unknown_sense")
        paths = [c for c in exp.cues if ":" not in c]
        paths += [
            f"{g.group(1)}.{g.group(2)}" for w in _alternatives(exp.window) if (g := _FACET_START.match(w))
        ]
        for path in paths:
            role, _, facet = path.partition(".")
            types = m.role_types(role)
            if not types:
                add(file, f"{where}.cues", "undeclared_role")
            elif any(facet not in entities[t].facets for t in types if t in entities):
                add(file, f"{where}.cues", "undeclared_facet")
        for cue in exp.cues:
            type_, colon, _ = cue.partition(":")
            if colon and type_ not in entities:
                add(file, f"{where}.cues", "unknown_node_type")


def _check_matter_invariants(
    file: str, m: Matter, events: Mapping[str, tuple[str, EventKind]], add: Add
) -> None:
    into = {r.to for r in m.rules}
    for state in m.state.all:
        if state not in into:
            add(file, f"state.all.{state}", "state_without_rule_into_it")
    reached: set[str] = set()
    frontier = {r.to for r in m.rules if NEW in r.from_}
    while frontier:
        reached |= frontier
        frontier = {r.to for r in m.rules if set(r.from_) & reached} - reached
    for state in m.state.all:
        if state not in m.state.terminal and state not in reached:
            add(file, f"state.all.{state}", "state_unreachable")
    for i, rule in enumerate(m.rules):
        if set(rule.from_) & m.state.terminal.keys() and not rule.reopens:
            add(file, f"rules.{i}", "leaves_terminal_without_reopens")
        kind = events.get(rule.event)
        if rule.to in m.state.terminal and kind is not None and kind[1].act not in CLOSING_ACTS:
            add(file, f"rules.{i}.event", "closing_by_act_that_cannot_close")


def check(files: GraphFiles, senses: frozenset[str], add: Add) -> None:
    """Every name a type, an event kind or a matter uses is declared; then the replay's invariants."""
    _check_nodes(files, add)
    _check_edges(files, add)
    for kind, (file, m) in sorted(files.matters.items()):
        _check_matter(kind, file, m, files, senses, add)
    roles = {r for _, m in files.matters.values() for r in m.roles}
    for file, parties in files.parties if files.matters else ():  # no matters: no graph to check against
        for i, role in enumerate(parties.carrier_roles):
            if role not in roles:
                add(file, f"carrier_roles.{i}", "unknown_role")  # no playbook declares it
    if files.matters:
        fallbacks = [k for k, (_, m) in sorted(files.matters.items()) if m.matter.fallback]
        if len(fallbacks) != 1:
            for kind in fallbacks or sorted(files.matters):
                add(files.matters[kind][0], "matter.fallback", "need_exactly_one_fallback")


def check_invariants(files: GraphFiles, add: Add) -> None:
    for _, (file, m) in sorted(files.matters.items()):
        _check_matter_invariants(file, m, files.events, add)


def freeze(files: GraphFiles) -> GraphTypes:
    def view(store: Mapping[str, tuple[str, Any]]) -> Mapping[str, Any]:
        return MappingProxyType({n: m for n, (_, m) in sorted(store.items())})

    return GraphTypes(
        nodes=view(files.nodes),
        edges=view(files.edges),
        events=view(files.events),
        matters=view(files.matters),
        carrier_domains=frozenset(d for _, p in files.parties for d in p.carrier_domains),
        carrier_roles=frozenset(r for _, p in files.parties for r in p.carrier_roles),
        shared_providers=frozenset(d for _, p in files.parties for d in p.shared_providers),
    )


__all__ = [
    "EdgeType",
    "EventKind",
    "Expectation",
    "GraphFiles",
    "GraphTypes",
    "Matter",
    "MatterRule",
    "NodeType",
    "Parties",
    "check",
    "check_invariants",
    "freeze",
    "read",
]
