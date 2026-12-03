"""Field maps: for a structured sense (a calendar row, an API record), the plan a model would emit, built by
code from the record's fields with no model call (spec 2.3 c and g, 4.4 "structured sources").

The maps are data, `pisa/catalog/fieldmaps/<sense>.toml`, one per sense whose catalog entry says
`describe = "code"`. Each names, by JSON Pointer into the record only:

- `matter`: the matter kind a record belongs to, the field that cites it when the record opens one, and
  `through`, the roles whose entity identifies it (a parcel identifies its purchase; its carrier does not);
- `entities`: the entities a record shows, each with its role in the matter (none: bound by no role edge),
  the field it is cited at, its facets, and `same`, which earlier candidate is this one;
- `events`: rules tried in order; the first whose conditions hold makes `event.<event>` with its relation.
  A condition is a field's value (`fields`, equal by type and value to a code in the file) or the
  observation's own revision structure (`revision`: `first`, `later` or `deleted`). A rule's `when` names
  the field that states the event's time (V10's `when` pointer: code resolves it by structure, see
  `perception.when`).

`plan_for(observation, maps, types, candidates)` builds the plan and validates it with the plan contract
(`plan.validate`) against the context the extraction call would get, so a field map goes through the same
checks as a model's plan. Its rows are `made_by = code`. A step is never invented: an entity, matter or
event whose field the observation holds no segment for is left out, and a rule that matches nothing, or a
candidate search that finds two, gives an empty plan with a code. Nothing here reads words (no word list):
fields are found by pointer and compared with codes the file states.

Candidates are what code found for the record (spec 3.7 Q3), as cards with the (source, subject) of the
observations that support each: an entity is the candidate of its type whose key facet equals the
record's, or that `same` names (`subject`: seen in an observation of this source and subject, the same
uid or tracking number; `source`: seen in one of this source, the courier the feed is). A matter is the
candidate of its kind seen in this source and subject, or one whose `through` role binds an entity found
here.

**From the store, and the binder.** `query_for` builds the store's candidate search for a record (its key
facets' values, its thread and revision chain, its time and sense, the party types its source names, and
the windows of the playbooks that expect the sense); `from_store` turns what the search found into
candidates. When `plan_for` finds no matter and is given the binder's weights, it asks the binder
(`store/binder.py`) before opening one: a proposal that passes the bar joins the record's event to that
matter (a code-made `part_of` on the record's own evidence, so a hypothesis) instead of opening a second
matter. The decision is on the plan (`decision`). When the binder chose none although it saw a matter that
could take the record (one that holds no other record of this source and no other `through` entity:
`held:free`), a map whose `matter` says `unplaced = "wait"` opens nothing: the plan keeps the record's
entities (the parcel, with its key) and makes no matter and no event (`skipped = "waits"`), so nothing is
awaited and nothing alarms on a matter that is only a doubt about another. With no such matter in sight
(none, or only matters that hold another parcel) the record is a new matter's first sight, as before.
A later revision of a record so joined follows it (the
matter's `chain`: an earlier revision's event is in it). A matter joined by association only, by the binder
or by such a chain, gets the event and its `part_of` and **no role edge**: a role would carry the record's
key facets into the matter on the binder's word alone, and a later key match would then rest on it.

**Through an expectation** (`joins`, T5.3). Before the binder, a record its own search placed nowhere may
join a matter that awaits it: one candidate matter of a join's kind whose awaited expectations of this sense,
at the record's time, name the event the join's rules make (`candidates.Found.expected`: open, or missed and
so late), that holds no record of this source under another subject and no other entity in a `through` role,
and, when the join says `party = "name"`, one of whose role entities' names stands whole in a string field
the map cites, or whose own mails, the user's own or an anchored party's of that matter, state most of such
a field as one run of its words (`candidates.titles_stated`: a delivery slot's row names the item, which the
shop's order mail names and no role entity may hold as a name; a title only an unanchored sender's mail
states ties nothing); when it says `party = "key"`, whose own mails state a key value of the record whole (the
marketplace's label mail of a sale names the tracking number its courier record carries; such a matter wins
over one an association alone would join), each such mail the user's own or an anchored party's of that
matter (`candidates.keys_stated`; a key only an unanchored sender states joins nothing: anyone can write a
real tracking number into a mail). Exactly one such matter, or several that structure cannot tell
apart, each tied by a name or a key (the same type, role names, key and soft facets and awaited events:
duplicates of one booking, each row then joining the first in the search's order that holds no record of
this source yet; a join with `party = "any"` never picks among several): the record's event joins it by
association (a code-made `part_of`, no role edge), with the join's rules (a delivery slot, not an
appointment); none, or several told apart: the binder, as before. A later revision of a record so joined
follows its chain, with the join's rules (`joined` on the plan).
"""

import hashlib
import json
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    StringConstraints,
    ValidationError,
)

from pisa.catalog.graph import EVENT_TEMPLATE, GraphTypes
from pisa.catalog.loader import BUILTIN_ROOT
from pisa.catalog.models import Sense
from pisa.perception.store import binder as bindermod
from pisa.perception.store import candidates as candmod
from pisa.perception.store.resolve import BlobLoader
from pisa.perception.tools import plan as planmod
from pisa.perception.tools.prompt import Card, data_block

FIELDMAP_DIR = BUILTIN_ROOT / "fieldmaps"
RFC6901 = "https://www.rfc-editor.org/rfc/rfc6901"
MADE_BY = "code"
GENERATOR = MappingProxyType({"agent": "code", "name": "catalog.field_map", "version": "1"})
FORMAT = "fieldmap-1"
# Why a plan is empty, or (`waits`) holds the record's entities only (FieldPlan.skipped).
SKIPS = ("no_map", "no_record", "no_rule", "no_segment", "ambiguous", "waits")
# The pointer slot a facet's value takes, by the facet's strength.
_SLOT = {"key": "key", "structure": "key", "name": "name"}

Name = Annotated[StrictStr, StringConstraints(pattern=r"^[a-z][a-z0-9_]*$", max_length=64)]
SenseName = Annotated[
    StrictStr, StringConstraints(pattern=r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)*$", max_length=64)
]
Pointer = Annotated[StrictStr, StringConstraints(pattern=r"^(/([^/~]|~[01])*)+$", max_length=200)]
Slot = Literal["kind", "when", "key", "amount", "name", "attribute", "relation"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MapFacet(_Model):
    name: Name
    pointer: Pointer
    slot: Slot | None = None  # absent: from the facet's strength


class MapEntity(_Model):
    role: Name | None = None
    type: Name
    evidence: Pointer
    same: Literal["subject", "source"]
    facets: tuple[MapFacet, ...] = ()


class MapMatter(_Model):
    kind: Name
    evidence: Pointer
    through: tuple[Name, ...] = ()  # the roles whose entity identifies the matter (a parcel, not its carrier)
    # what a record does that nothing places while the binder saw a matter that could take it (a candidate
    # that holds no other record of this source and no other `through` entity) and chose none: `open` a
    # matter of its own, or `wait` (its entities are stored with their keys; no matter, no event)
    unplaced: Literal["open", "wait"] = "open"


class MapEvent(_Model):
    fields: Mapping[Pointer, StrictStr | StrictInt | StrictBool] = {}
    revision: Literal["first", "later", "deleted"] | None = None
    event: Name
    relation: Name
    evidence: Pointer
    when: Pointer | None = None  # the field that states the event's time (V10)


class MapJoin(_Model):
    """A matter of another kind (or the map's own) the record may join through an expectation: one that
    awaits the event this join's rules make, from this sense, at the record's time. `party`: `name` also
    demands that a name one of its role entities holds stand whole in a string field the map cites; `key`,
    that a key facet value the record states (its tracking number) stand whole in the evidence the matter's
    own mails give it (`candidates.keys_stated`: the user's own mail or an anchored party's, such as a
    marketplace's label mail naming the parcel); `any` demands nothing more. `events`: the join's rules
    (empty: the map's own)."""

    kind: Name
    party: Literal["name", "key", "any"]
    events: tuple[MapEvent, ...] = ()


class FieldMap(_Model):
    sense: SenseName
    matter: MapMatter
    entities: tuple[MapEntity, ...] = ()
    events: tuple[MapEvent, ...] = Field(min_length=1)
    joins: tuple[MapJoin, ...] = ()


@dataclass(frozen=True)
class Problem:
    file: str
    path: str
    code: str


class FieldMapError(ValueError):
    def __init__(self, problems: Sequence[Problem]) -> None:
        super().__init__(f"{len(problems)} field map problem(s)")
        self.problems = tuple(problems)


@dataclass(frozen=True)
class FieldMaps:
    maps: Mapping[str, FieldMap]  # sense -> its map
    digest: str  # sha256 over the canonical JSON of every map: a version for what code-made rows came from

    def get(self, sense: str) -> FieldMap | None:
        return self.maps.get(sense)


# -- loading -------------------------------------------------------------------------------------------------


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _check(fm: FieldMap, file: str, types: GraphTypes, senses: Mapping[str, Sense]) -> list[Problem]:
    out: list[Problem] = []

    def bad(path: str, code: str) -> None:
        out.append(Problem(file, path, code))

    sense = senses.get(fm.sense)
    if sense is None:
        bad("sense", "unknown_sense")
    elif sense.source.describe != "code":
        bad("sense", "sense_not_described_by_code")
    matter = types.matters.get(fm.matter.kind)
    if matter is None:
        bad("matter.kind", "unknown_matter")
    for i, role in enumerate(fm.matter.through):
        if role not in {e.role for e in fm.entities}:
            bad(f"matter.through.{i}", "no_entity_for_role")
    roles: set[str] = set()
    for i, e in enumerate(fm.entities):
        if types.node_class(e.type) != "entity":
            bad(f"entities.{i}.type", "not_an_entity_type")
            continue
        if e.role is not None:
            if e.role in roles:
                bad(f"entities.{i}.role", "role_twice")
            roles.add(e.role)
            if matter is not None and e.type not in matter.role_types(e.role):
                bad(f"entities.{i}.role", "role_does_not_bind_type")
        facets = types.facets_of(e.type)
        for j, f in enumerate(e.facets):
            if f.name not in facets:
                bad(f"entities.{i}.facets.{j}.name", "unknown_facet")
    template = types.nodes.get(EVENT_TEMPLATE)
    relations = template.attrs.get("relation", ()) if template is not None else ()

    def check_events(where: str, events: Sequence[MapEvent]) -> None:
        for i, r in enumerate(events):
            if r.event not in types.events:
                bad(f"{where}.{i}.event", "unknown_event")
            if r.relation not in relations:
                bad(f"{where}.{i}.relation", "unknown_relation")
            if not r.fields and r.revision is None and i != len(events) - 1:
                bad(f"{where}.{i}", "unconditional_rule_not_last")

    check_events("events", fm.events)
    for j, join in enumerate(fm.joins):
        joined = types.matters.get(join.kind)
        if joined is None:
            bad(f"joins.{j}.kind", "unknown_matter")
            continue
        check_events(f"joins.{j}.events", join.events)
        awaited = {k for x in joined.expect if fm.sense in x.senses for k in x.event.split("|")}
        if not any(r.event in awaited for r in join.events or fm.events):
            bad(f"joins.{j}", "join_not_expected")  # no expectation of the kind awaits this sense's event
    return out


def load(types: GraphTypes, senses: Mapping[str, Sense], root: Path = FIELDMAP_DIR) -> FieldMaps:
    """Every `<sense>.toml` under `root`, checked against the catalog's graph types and senses. Raises
    `FieldMapError` with every problem found (file, path, code; never a value from a file)."""
    problems: list[Problem] = []
    maps: dict[str, FieldMap] = {}
    for path in sorted(root.iterdir()) if root.is_dir() else ():
        file = f"fieldmaps/{path.name}"
        if not (path.is_file() and path.suffix == ".toml"):
            problems.append(Problem(file, "", "unexpected_entry"))
            continue
        try:
            fm = FieldMap.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))
        except tomllib.TOMLDecodeError:
            problems.append(Problem(file, "", "toml_syntax"))
            continue
        except ValidationError as error:
            for err in error.errors():
                problems.append(Problem(file, ".".join(str(x) for x in err["loc"]), err["type"]))
            continue
        if fm.sense != path.stem:
            problems.append(Problem(file, "sense", "name_not_file"))
        problems.extend(_check(fm, file, types, senses))
        maps[fm.sense] = fm
    if problems:
        raise FieldMapError(problems)
    dumped = {name: m.model_dump(mode="json") for name, m in sorted(maps.items())}
    digest = hashlib.sha256(_canonical({"format": FORMAT, "maps": dumped}).encode("utf-8")).hexdigest()
    return FieldMaps(MappingProxyType(dict(sorted(maps.items()))), digest)


# -- planning ------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Candidate:
    """A candidate node as code found it: its card, and the (source, subject) of the observations that
    support it."""

    card: Card
    seen: frozenset[tuple[str, str]] = frozenset()
    found: candmod.Found | None = None  # what the store's search found, when it came from the store


@dataclass(frozen=True)
class FieldPlan:
    observation: str
    sense: str
    plan: tuple[Mapping[str, Any], ...]
    checked: planmod.Checked
    # ref -> what the step creates: "matter", "event", or the entity's role (its type when it has none)
    creates: Mapping[str, str] = field(default_factory=dict)
    # ref -> the (facet, value) pairs code copied from the record for a node it creates
    values: Mapping[str, tuple[tuple[str, Any], ...]] = field(default_factory=dict)
    skipped: str | None = None  # one of SKIPS when the plan is empty for a reason
    made_by: str = MADE_BY
    decision: bindermod.Decision | None = None  # the binder's, when the plan asked it
    joined: str | None = None  # the matter kind the record joined through an expectation (or its chain)
    # a join that names no party of the matter (`party = "any"`, or `key`: the key stands in the matter's
    # mail, whose author need not be its anchored party): the matter it joined and the digest of the join's
    # declaration, so the store records the association (`binder.record_join`; the corroboration pass then
    # ties the record's chain to the matter only as ruling 2 allows)
    joined_any: tuple[str, bytes] | None = None

    @property
    def ok(self) -> bool:
        return self.checked.ok


_MISSING = object()
_FREE = "held:free"  # the binder's feature level of a matter that holds nothing else of this record's kind


def _at(doc: Any, pointer: str) -> Any:
    node = doc
    for raw in pointer.split("/")[1:]:
        token = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, Mapping) and token in node:
            node = node[token]
        elif isinstance(node, list) and token.isdigit() and int(token) < len(node):
            node = node[int(token)]
        else:
            return _MISSING
    return node


def _same_value(a: Any, b: Any) -> bool:
    return type(a) is type(b) and a == b


def _record(data: Mapping[str, Any]) -> tuple[str, Any] | None:
    for part in data["parts"]:
        if part["role"] == "record" and "json" in part:
            return part["id"], part["json"]
    return None


def record_of(observation: Mapping[str, Any]) -> Any:
    """The record (the JSON of its `record` part) of an observation of a structured sense, or None."""
    found = _record(observation["data"])
    return found[1] if found is not None else None


def _field_segments(data: Mapping[str, Any], part: str) -> dict[str, str]:
    """JSON Pointer -> the local id of the field segment that points at it (the authoritative selector)."""
    out: dict[str, str] = {}
    for seg in data["segments"]:
        sel = seg["selector"]
        first = sel[0] if isinstance(sel, list) else sel
        fragment = first.get("type") == "FragmentSelector" and first.get("conformsTo") == RFC6901
        if seg["part"] == part and fragment:
            out.setdefault(first["value"], seg["id"])
    return out


def _revision(ref: Mapping[str, Any]) -> str:
    if ref.get("deleted"):
        return "deleted"
    return "later" if ref.get("supersedes") else "first"


def _rule(fm: FieldMap, ref: Mapping[str, Any], record: Any) -> MapEvent | None:
    return _first(fm.events, ref, record)


def _first(events: Sequence[MapEvent], ref: Mapping[str, Any], record: Any) -> MapEvent | None:
    revision = _revision(ref)
    for rule in events:
        if rule.revision is not None and rule.revision != revision:
            continue
        if all(_same_value(_at(record, p), v) for p, v in rule.fields.items()):
            return rule
    return None


class _Ambiguous(Exception):
    pass


def _one(found: set[str]) -> str | None:
    if len(found) > 1:
        raise _Ambiguous
    return next(iter(found), None)


def _empty(observation: Mapping[str, Any], sense: str, skipped: str, types: GraphTypes) -> FieldPlan:
    nothing = planmod.validate([], types, planmod.Context({}))
    return FieldPlan(observation["id"], sense, (), nothing, skipped=skipped)


def query_for(observation: Mapping[str, Any], maps: FieldMaps, types: GraphTypes) -> candmod.Query | None:
    """The store's candidate search for one observation of a sense with a field map (None without one)."""
    from pisa.perception.tools.run import normalize

    data = observation["data"]
    fm = maps.get(data["sense"])
    found_record = _record(data)
    if fm is None or found_record is None:
        return None
    record = found_record[1]
    keys = []
    for e in fm.entities:
        strengths = types.facets_of(e.type)
        for f in e.facets:
            value = _at(record, f.pointer)
            if strengths.get(f.name) == "key" and isinstance(value, str):
                keys.append((f.name, normalize(value)))
    return candmod.Query(
        keys=tuple(sorted(set(keys))),
        thread=data["ref"].get("thread"),
        source=observation["source"],
        subject=observation["subject"],
        at=datetime.fromisoformat(data["times"]["captured"]),
        sense=data["sense"],
        party_types=tuple(sorted({e.type for e in fm.entities if e.same == "source"})),
        windows=MappingProxyType(candmod.windows(types, data["sense"])),
        roles_back=True,
    )


def from_store(found: Sequence[candmod.Found]) -> list[Candidate]:
    """The candidates of a store search, as a field map takes them."""
    return [
        Candidate(Card(node=str(f.node), type=f.type, facets=f.facets, roles=f.roles), f.seen, f)
        for f in found
    ]


def _texts(fm: FieldMap, rule: MapEvent, record: Any) -> tuple[str, ...]:
    """The normalized string values of the fields the map cites for this rule."""
    from pisa.perception.tools.run import normalize

    pointers = {fm.matter.evidence, rule.evidence}
    for e in fm.entities:
        pointers.add(e.evidence)
        pointers.update(f.pointer for f in e.facets)
    return tuple(sorted({normalize(v) for p in pointers if isinstance(v := _at(record, p), str)}))


def record_texts(fm: FieldMap, record: Any) -> tuple[str, ...]:
    """The normalized string values of the fields the map cites for its entities and its matter: what a
    join `party = "name"` compares (a calendar row's title)."""
    from pisa.perception.tools.run import normalize

    pointers = {fm.matter.evidence} | {e.evidence for e in fm.entities}
    return tuple(sorted({normalize(v) for p in pointers if isinstance(v := _at(record, p), str)}))


def record_keys(fm: FieldMap, record: Any, types: GraphTypes) -> tuple[str, ...]:
    """The normalized values of the record's key facets (those of its entities' types' `key` strength)."""
    from pisa.perception.tools.run import normalize

    out = set()
    for e in fm.entities:
        strengths = types.facets_of(e.type)
        for f in e.facets:
            value = _at(record, f.pointer)
            if strengths.get(f.name) == "key" and isinstance(value, str):
                out.add(normalize(value))
    return tuple(sorted(out))


def _signature(f: candmod.Found) -> tuple[Any, ...]:
    """What tells one candidate matter from another by structure: its type, its role entities' names, its key
    and soft facets as shown, and the events it awaits."""
    return (f.type, f.role_names, tuple(sorted(f.facets)), f.expected)


def _join(
    observation: Mapping[str, Any],
    fm: FieldMap,
    record: Any,
    candidates: Sequence[Candidate],
    found_ids: Mapping[str, str],
    segs: Mapping[str, str],
    keys: tuple[str, ...] = (),
    stated: Mapping[str, frozenset[str]] | None = None,
    titled: Mapping[str, frozenset[str]] | None = None,
) -> tuple[str, MapJoin, MapEvent] | None:
    """The one matter the record joins through an expectation, with the join and its rule; None when no
    candidate qualifies, or several that structure tells apart (see the module docstring)."""
    from pisa.perception.tools.run import contains_whole

    here = (observation["source"], observation["subject"])
    hits: dict[str, tuple[MapJoin, MapEvent]] = {}
    keyed: dict[str, tuple[MapJoin, MapEvent]] = {}
    for join in fm.joins:
        rule = _first(join.events or fm.events, observation["data"]["ref"], record)
        if rule is None or rule.evidence not in segs:
            continue
        texts = _texts(fm, rule, record)
        for c in candidates:
            f = c.found
            if f is None or f.node_class != "matter" or f.type != f"matter.{join.kind}":
                continue
            if rule.event not in f.expected:
                continue
            other_record = any(src == here[0] and subj != here[1] for src, subj in f.seen | f.chain)
            other_entity = any(
                role in fm.matter.through and node != found_ids.get(role) for role, node in f.roles
            )
            if other_record or other_entity:
                continue
            if (
                join.party == "name"
                and not any(contains_whole(t, name) for _, name in f.role_names for t in texts)
                and not set(texts) & (titled or {}).get(c.card.node, frozenset())
            ):
                continue
            if join.party == "key":
                if not set(keys) & (stated or {}).get(c.card.node, frozenset()):
                    continue
                keyed.setdefault(c.card.node, (join, rule))
            hits.setdefault(c.card.node, (join, rule))
    # a matter whose own mail names the record's key is the record's, whatever an association would say
    hits = keyed or hits
    if not hits:
        return None
    if len(hits) > 1:
        # several matters structure cannot tell apart, each tied to the record by evidence of its own (the
        # record names their party or states their key): duplicates of one thing (the same booking seen
        # twice, with no uid or time of its own to tell which is which), and the record joins the first in
        # the search's order (its best route, then its earliest support), which holds no record of this
        # source yet. A join that asks nothing of the party has no such evidence: it fails closed.
        found = {c.card.node: c.found for c in candidates if c.found is not None}
        if (
            any(n not in found or hits[n][0].party == "any" for n in hits)
            or len({_signature(found[n]) for n in hits}) != 1
        ):
            return None
    node, (join, rule) = next(iter(hits.items()))
    return node, join, rule


def _binder_record(
    observation: Mapping[str, Any], fm: FieldMap, rule: MapEvent, record: Any, found_ids: Mapping[str, str]
) -> bindermod.Record:
    texts = _texts(fm, rule, record)
    roles = [e.role for e in fm.entities if e.role is not None]
    return bindermod.Record(
        at=datetime.fromisoformat(observation["data"]["times"]["captured"]),
        source=observation["source"],
        subject=observation["subject"],
        sense=fm.sense,
        event=rule.event,
        kind=fm.matter.kind,
        through={r: found_ids.get(r) for r in roles if r in fm.matter.through},
        parties={r: found_ids.get(r) for r in roles if r not in fm.matter.through},
        texts=tuple(texts),
    )


def plan_for(
    observation: Mapping[str, Any],
    maps: FieldMaps,
    types: GraphTypes,
    candidates: Sequence[Candidate] = (),
    *,
    load_blob: BlobLoader | None = None,
    binder: bindermod.Weights | None = None,
    stated: Mapping[str, frozenset[str]] | None = None,
    titled: Mapping[str, frozenset[str]] | None = None,
) -> FieldPlan:
    """The plan for one observation of a structured sense, validated by the plan contract. `stated`: per
    candidate matter, the record's key values its own mails state (`candidates.keys_stated`, for a join
    `party = "key"`). `titled`: per candidate matter, the record's string fields its own mails state most
    of (`candidates.titles_stated`, for a join `party = "name"`)."""
    data = observation["data"]
    sense = data["sense"]
    fm = maps.get(sense)
    if fm is None:
        return _empty(observation, sense, "no_map", types)
    found_record = _record(data)
    if found_record is None:
        return _empty(observation, sense, "no_record", types)
    part, record = found_record
    segs = _field_segments(data, part)
    rule = _rule(fm, data["ref"], record)
    if rule is None:
        return _empty(observation, sense, "no_rule", types)
    if rule.evidence not in segs:
        return _empty(observation, sense, "no_segment", types)
    here = (observation["source"], observation["subject"])
    steps: list[dict[str, Any]] = []
    creates: dict[str, str] = {}
    values: dict[str, tuple[tuple[str, Any], ...]] = {}

    def add(tool: str, arguments: dict[str, Any]) -> str:
        ref = f"n{len(steps) + 1}"
        steps.append({"ref": ref, "tool": tool, "arguments": arguments})
        return ref

    def seen(c: Candidate, how: str) -> bool:
        return here in c.seen if how == "subject" else any(src == here[0] for src, _ in c.seen)

    try:
        # entities: (map entry, node id or "$nK", the segment it is cited at)
        ents: list[tuple[MapEntity, str, str]] = []
        found_ids: dict[str, str] = {}  # role -> an existing node id found for it
        for e in fm.entities:
            strengths = types.facets_of(e.type)
            keyed = {
                (f.name, v)
                for f in e.facets
                if strengths.get(f.name) == "key" and isinstance(v := _at(record, f.pointer), str)
            }
            match = {
                c.card.node
                for c in candidates
                if c.card.type == e.type and (seen(c, e.same) or keyed & set(c.card.facets))
            }
            existing = _one(match)
            if existing is not None:
                ents.append((e, existing, segs.get(e.evidence, "")))
                if e.role is not None:
                    found_ids[e.role] = existing
                continue
            if e.evidence not in segs:
                continue
            facets, copied = [], []
            for f in e.facets:
                value = _at(record, f.pointer)
                if f.pointer not in segs or value is _MISSING:
                    continue
                slot = f.slot or _SLOT.get(strengths.get(f.name, ""), "attribute")
                facets.append({"name": f.name, "value": {"segment": segs[f.pointer], "slot": slot}})
                copied.append((f.name, value))
            arguments: dict[str, Any] = {"type": e.type, "evidence": [{"segment": segs[e.evidence]}]}
            if facets:
                arguments["facets"] = facets
            arguments["reason"] = f"field_map {sense} {e.role or e.type}"
            ref = add("graph.create_node", arguments)
            creates[ref], values[ref] = e.role or e.type, tuple(copied)
            ents.append((e, f"${ref}", segs[e.evidence]))

        matter_type = f"matter.{fm.matter.kind}"
        matter_cards = [c for c in candidates if c.card.type == matter_type]
        bound = {(r, n) for r, n in found_ids.items() if r in fm.matter.through}
        matter = _one(
            {c.card.node for c in matter_cards if here in c.seen}
            or {c.card.node for c in matter_cards if bound & set(c.card.roles)}
        )
        # the chain of a record the binder joined to a matter: an earlier revision's event is in it
        chained = (
            _one({c.card.node for c in candidates if c.found is not None and here in c.found.chain})
            if matter is None
            else None
        )
    except _Ambiguous:
        return _empty(observation, sense, "ambiguous", types)

    decision = None
    joined: str | None = None
    joined_any: tuple[str, bytes] | None = None
    associated = chained is not None  # joined by association only: no role edge (below)
    if chained is not None:
        matter = chained
        kind = next(c.card.type for c in candidates if c.card.node == chained).removeprefix("matter.")
        chain_join = next((j for j in fm.joins if j.kind == kind and j.events), None)
        if chain_join is not None:  # a later revision of a record that joined another kind: its rules
            rule = _first(chain_join.events, data["ref"], record)
            if rule is None:
                return _empty(observation, sense, "no_rule", types)
            if rule.evidence not in segs:
                return _empty(observation, sense, "no_segment", types)
            joined = kind
    elif matter is None and (
        found_join := _join(
            observation,
            fm,
            record,
            candidates,
            found_ids,
            segs,
            record_keys(fm, record, types),
            stated,
            titled,
        )
    ):
        matter, join, rule = found_join
        associated, joined = True, join.kind
        if join.party in ("any", "key"):
            declared = json.dumps(join.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
            joined_any = (matter, hashlib.sha256(f"{sense}|{declared}".encode()).digest())
    elif matter is None and binder is not None:
        record_view = _binder_record(observation, fm, rule, record, found_ids)
        found = [c.found for c in candidates if c.found is not None]
        decision = bindermod.decide(record_view, found, types, binder)
        if decision.matter is not None:
            matter, associated = str(decision.matter), True
    roles_held: set[str] = set()
    if (
        matter is None
        and fm.matter.unplaced == "wait"
        and decision is not None
        and any(_FREE in scored.features for scored in decision.scored)
    ):
        # the binder saw a matter that could take the record and chose none: no matter of its own on that
        # alone. The entities stay (the parcel, with its key), so a later record or mail can place it
        block = data_block(
            observation, types, cards=[c.card for c in candidates], owner_zone="UTC", nonce="0" * 16,
            load_blob=load_blob,
        )  # fmt: skip
        return FieldPlan(
            observation["id"], sense, tuple(steps), planmod.validate(steps, types, block.context), creates,
            values, skipped="waits", decision=decision,
        )  # fmt: skip
    if matter is None:
        if fm.matter.evidence not in segs:
            return _empty(observation, sense, "no_segment", types)
        ref = add(
            "graph.create_node",
            {
                "type": matter_type,
                "evidence": [{"segment": segs[fm.matter.evidence], "slot": "kind"}],
                "reason": f"field_map {sense} {matter_type}",
            },
        )
        creates[ref] = "matter"
        matter = f"${ref}"
    else:
        card = next(c.card for c in candidates if c.card.node == matter)
        roles_held = {role for role, _ in card.roles}
    event_args: dict[str, Any] = {
        "type": f"event.{rule.event}",
        "evidence": [{"segment": segs[rule.evidence], "slot": "kind"}],
        "attrs": {"relation": rule.relation},
        "reason": f"field_map {sense} event.{rule.event}",
    }
    if rule.when is not None and rule.when in segs:
        event_args["when"] = {"segment": segs[rule.when]}
    event = add("graph.create_node", event_args)
    creates[event] = "event"
    add(
        "graph.create_edge",
        {
            "from": f"${event}",
            "to": matter,
            "type": "part_of",
            "evidence": [{"segment": segs[rule.evidence]}],
            "reason": f"field_map {sense} part_of",
        },
    )
    for e, node, cite in ents:
        if associated or e.role is None or e.role in roles_held or not cite:
            continue
        add(
            "graph.create_edge",
            {
                "from": matter,
                "to": node,
                "type": "role",
                "label": e.role,
                "evidence": [{"segment": cite}],
                "reason": f"field_map {sense} role {e.role}",
            },
        )
    block = data_block(
        observation,
        types,
        cards=[c.card for c in candidates],
        owner_zone="UTC",  # the zone only shapes the shown capture time, which a field map never reads
        nonce="0" * 16,
        load_blob=load_blob,
    )
    checked = planmod.validate(steps, types, block.context)
    return FieldPlan(
        observation["id"], sense, tuple(steps), checked, creates, values, decision=decision, joined=joined,
        joined_any=joined_any,
    )  # fmt: skip


__all__ = [
    "FIELDMAP_DIR",
    "GENERATOR",
    "MADE_BY",
    "SKIPS",
    "Candidate",
    "FieldMap",
    "FieldMapError",
    "FieldMaps",
    "FieldPlan",
    "MapJoin",
    "Problem",
    "from_store",
    "load",
    "plan_for",
    "query_for",
    "record_keys",
    "record_of",
    "record_texts",
]
