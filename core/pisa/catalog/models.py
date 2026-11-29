"""The typed models of the catalog's package types: one per file schema.

Shape only: unknown keys are refused, types and closed enums are checked. What a name refers to, and the
engine's invariants, are checked by `pisa.catalog.loader` once every file is read. A validator that refuses
raises `ValueError` with a bare snake_case code, which the loader reports (never the value: it may be text).
"""

from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    StringConstraints,
    field_validator,
    model_validator,
)

from pisa.catalog.acts import HELD_OUT_LANGS, LABELS, Act

NEW = "@new"  # "no state yet" in a rule's `from`

Name = Annotated[StrictStr, StringConstraints(pattern=r"^[a-z][a-z0-9_]*$", max_length=64)]
VocabName = Annotated[StrictStr, StringConstraints(pattern=r"^[a-z][a-z0-9_]{1,31}$")]
Lang = Annotated[StrictStr, StringConstraints(pattern=r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$")]
Days = Annotated[StrictInt, Field(ge=0, le=3650)]

Author = Literal["owner", "counterpart", "any"]
Category = Literal["action_required", "event_or_booking", "delivery", "notification", "info"]
Guard = Literal["when_time_or_key_changed", "owner_report"]
Stakes = Literal["normal", "money", "health", "legal"]
Status = Literal["requested", "promised", "done", "refused", "tentative"]
EffectKind = Literal["money", "time", "places", "people", "other_storylines", "documents"]
Trust = Literal["owner", "known_sender", "outside"]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=False)


def _text(value: str, code: str) -> str:
    if not value.strip():
        raise ValueError(code)
    return value


class Example(Model):
    """An invented sentence in one language; `not` marks a counter-example."""

    lang: Lang
    text: StrictStr
    not_: StrictBool = Field(default=False, alias="not")

    @field_validator("text")
    @classmethod
    def _text_set(cls, v: str) -> str:
        return _text(v, "empty_text")

    @field_validator("lang")
    @classmethod
    def _not_held_out(cls, v: str) -> str:
        if v.split("-")[0] in HELD_OUT_LANGS:
            raise ValueError("example_lang_held_out")
        return v


def _examples_ok(examples: tuple[Example, ...], minimum_langs: int) -> tuple[Example, ...]:
    if len({e.lang.split("-")[0] for e in examples}) < minimum_langs:
        raise ValueError("examples_need_languages")
    return examples


# -- vocabulary.toml ---------------------------------------------------------------------------------------


class ActDecl(Model):
    """The prompt text of one label: what it is, with invented examples."""

    guideline: StrictStr
    examples: tuple[Example, ...] = ()

    @field_validator("guideline")
    @classmethod
    def _guideline_set(cls, v: str) -> str:
        return _text(v, "empty_guideline")

    @field_validator("examples")
    @classmethod
    def _langs(cls, v: tuple[Example, ...]) -> tuple[Example, ...]:
        return _examples_ok(v, 1)


class BaseKind(Model):
    """What a kind's name means everywhere (loader invariant 1). A playbook that takes a kind of this name in
    must declare the same act, category and traits."""

    act: Act
    author: Author
    category: Category
    request: Literal["opens", "settles"] | None = None
    request_if: Literal["always", "debtor_owner", "actor_owner"] = "always"
    sets: Name | None = None
    tracks_when: StrictBool = False
    # what a mistake on this kind would cost, when the kind says so itself (a courier's status costs nothing
    # whatever the playbook); unset, the playbook's stakes are the kind's
    stakes: Stakes | None = None
    # the chunk labels besides `act` that back an event of this kind: a cancellation the writer reports ("X
    # cancelled the order") is labelled as a report of something done, or as information
    labels: tuple[Act, ...] = ()


class ActionKindDecl(Model):
    placeable: StrictBool = True
    rank: StrictInt = Field(default=9, ge=0, le=99)


class KeyKindDecl(Model):
    entity: VocabName


class Empty(Model):
    """A declared name that carries nothing (yet)."""


class Vocabulary(Model):
    schema_version: Literal[1] = Field(alias="schema")
    acts: dict[Name, ActDecl]
    kinds: dict[Name, BaseKind]
    action_kinds: dict[Name, ActionKindDecl]
    entity_kinds: dict[VocabName, Empty]
    key_kinds: dict[VocabName, KeyKindDecl]
    org_kinds: dict[VocabName, Empty]

    @field_validator("acts")
    @classmethod
    def _acts_are_the_labels(cls, v: dict[str, ActDecl]) -> dict[str, ActDecl]:
        if set(v) != set(LABELS):
            raise ValueError("acts_not_the_closed_set")
        return v

    @field_validator("action_kinds")
    @classmethod
    def _one_wait_kind(cls, v: dict[str, ActionKindDecl]) -> dict[str, ActionKindDecl]:
        if sum(1 for k in v.values() if not k.placeable) != 1:
            raise ValueError("need_exactly_one_unplaceable_action_kind")
        return v


# -- tiers.toml --------------------------------------------------------------------------------------------


class Lane(Model):
    rank: StrictInt
    replays: StrictBool
    surface: Literal["storyline", "apart", "none"]
    rejudge: StrictBool = False
    actions: tuple[Name, ...] = ()


def _tuple(v: Any) -> Any:
    return v if isinstance(v, list | tuple) else (v,)


class TierRow(Model):
    """One row of the decision table. A condition left out matches anything; a list matches any of them."""

    gate: tuple[Literal["pass", "flagged"], ...] | None = None
    flag: (
        tuple[
            Literal[
                "none",
                "act_mismatch",
                "second_reading",
                "date_unresolved",
                "author_unknown",
                "quote_relocated",
            ],
            ...,
        ]
        | None
    ) = None
    grade: tuple[Literal["hard", "structural", "soft"], ...] | None = None
    confidence: tuple[Literal["high", "medium", "low"], ...] | None = None
    status: tuple[Status, ...] | None = None
    conditional: tuple[StrictBool, ...] | None = None
    stakes: tuple[Stakes, ...] | None = None
    sender_rule: tuple[Literal["none", "trusted", "muted"], ...] | None = None
    closes: tuple[StrictBool, ...] | None = None
    by_owner: tuple[StrictBool, ...] | None = None
    instruction: tuple[StrictBool, ...] | None = None
    asserted: tuple[StrictBool, ...] | None = None
    origin: tuple[Literal["new", "forwarded"], ...] | None = None
    joins: tuple[StrictBool, ...] | None = None
    expected: tuple[StrictBool, ...] | None = None
    unexpected: tuple[StrictBool, ...] | None = None
    lane: Name
    reason: Name
    # not a condition: an event that would open a storyline, parked by this row on the model's own doubt,
    # opens it as provisional (proposals only, never a close) instead of waiting apart
    provisional: StrictBool = False

    @model_validator(mode="before")
    @classmethod
    def _scalars_are_one_value_lists(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        return {k: (_tuple(v) if k not in ("lane", "reason", "provisional") else v) for k, v in data.items()}

    @property
    def conditions(self) -> dict[str, tuple[Any, ...]]:
        return {k: v for k in INPUTS if (v := getattr(self, k)) is not None}


# The inputs the table reads, all computed by code before it is read.
INPUTS: tuple[str, ...] = (
    "gate",
    "flag",
    "grade",
    "confidence",
    "status",
    "conditional",
    "stakes",
    "sender_rule",
    "closes",
    "by_owner",
    "instruction",
    "asserted",
    "origin",
    "joins",
    "expected",
    "unexpected",
)


class Tiers(Model):
    schema_version: Literal[1] = Field(alias="schema")
    lanes: dict[Name, Lane]
    rows: tuple[TierRow, ...]

    @field_validator("rows")
    @classmethod
    def _default_row_last(cls, v: tuple[TierRow, ...]) -> tuple[TierRow, ...]:
        if not v or v[-1].conditions:
            raise ValueError("no_default_row")
        return v


# -- playbooks/<name>.toml ---------------------------------------------------------------------------------


class KindDecl(Model):
    act: Act
    author: Author
    refers_to: Literal["required", "optional"]
    category: Category
    request: Literal["opens", "settles"] | None = None
    request_if: Literal["always", "debtor_owner", "actor_owner"] = "always"
    sets: Name | None = None
    tracks_when: StrictBool = False
    guideline: StrictStr
    examples: tuple[Example, ...]

    @field_validator("guideline")
    @classmethod
    def _guideline_set(cls, v: str) -> str:
        return _text(v, "empty_guideline")

    @field_validator("examples")
    @classmethod
    def _two_languages(cls, v: tuple[Example, ...]) -> tuple[Example, ...]:
        return _examples_ok(v, 2)

    @property
    def meaning(self) -> tuple[Any, ...]:
        """What must be equal wherever the kind's name is declared."""
        return (self.act, self.request, self.request_if, self.sets, self.tracks_when, self.category)


class Start(Model):
    event: Name
    debtor: Literal["owner", "not_owner"] | None = None


class Rule(Model):
    event: Name
    from_: tuple[Name | Literal["@new"], ...] = Field(alias="from", min_length=1)
    to: Name
    actor: Literal["any", "owner", "other"] = "any"
    reopens: StrictBool = False
    repeatable: StrictBool = False
    guard: Guard | None = None


class ActionDecl(Model):
    kind: Name
    task: StrictBool = False
    # doing this step meets an ask that the model says is met by a step the matter expects (`fulfilled_by`
    # "step"): where the step is placed, such an ask is a note on it, never a request of its own
    discharges: StrictBool = False


class Placement(Model):
    state: Name
    key: Name
    source: Literal["asked", "playbook", "effect", "later"]
    when: Annotated[
        StrictStr, StringConstraints(pattern=r"^(always|request_open|no_request|flag:[a-z][a-z0-9_]*)$")
    ] = "always"
    after_days: Days = 0
    within_days: Days = 0


class Effect(Model):
    kind: EffectKind
    key: Name
    if_task: Name | None = None
    unless_task: Name | None = None


class ActionLabel(Model):
    title: StrictStr
    next: StrictStr
    todo: StrictStr


class Labels(Model):
    what: StrictStr | None = None
    states: dict[Name, StrictStr] = {}
    roles: dict[Name, StrictStr] = {}
    actions: dict[Name, ActionLabel] = {}


# -- locales/<locale>.toml: the kernel's own words (the cards and the diff, the task title pattern) ----------


class DiffWords(Model):
    new: StrictStr
    moved: StrictStr
    closed: StrictStr
    task: StrictStr
    done: StrictStr
    yes: StrictStr
    proposed: StrictStr  # "{what}: it would become {to}"
    more: StrictStr  # "and {n} more"
    evidence: StrictStr  # '({by}, {day}): "{quote}"'


class CardWords(Model):
    """English only: the model's card is always English. Only `en` carries it."""

    header: StrictStr
    with_who: StrictStr
    waiting: StrictStr
    next: StrictStr
    nothing: StrictStr
    dates: StrictStr
    last_event: StrictStr
    evidence: StrictStr
    evidence_undated: StrictStr


class ActWords(Model):
    """What one act is, said of the other side and of the user."""

    other: StrictStr
    owner: StrictStr


class ForseWords(Model):
    """What the Forse lane says in its own words (the rest of its item is codes and outside text)."""

    acts: dict[Act, ActWords]
    rule: StrictStr  # the sentence of "always for this sender": "{sender}" is its address


class Locale(Model):
    title: StrictStr  # "{title} ({ref})": a task's title and its storyline's key
    counterpart: StrictStr  # the other side's name when the mail names no one
    no_one: StrictStr  # waiting on no one, and an unknown role
    diff: DiffWords
    card: CardWords | None = None
    forse: ForseWords | None = None


class Playbook(Model):
    schema_version: Literal[1] = Field(alias="schema")
    name: Name
    guideline: StrictStr
    identity: Literal["key", "thread"]
    entity_kind: VocabName
    entity_kinds: dict[VocabName, Empty] = {}
    key_kinds: dict[VocabName, KeyKindDecl] = {}
    org_kinds: dict[VocabName, Empty] = {}
    action_kinds: dict[Name, ActionKindDecl] = {}
    stakes: Stakes
    fallback: StrictBool = False
    # what makes a second event independent evidence of a provisional storyline: any other item, or (where
    # the same sender writing again proves nothing new) another item by another author
    corroboration: Literal["any_author", "other_author"] = "any_author"
    states: tuple[Name, ...] = Field(min_length=1)
    terminal: dict[Name, Literal["done", "cancelled"]]
    start: tuple[Start, ...] = Field(min_length=1)
    kinds: dict[Name, KindDecl] = Field(min_length=1)
    rules: tuple[Rule, ...] = Field(min_length=1)
    actions: dict[Name, ActionDecl] = {}
    placements: tuple[Placement, ...] = ()
    roles: dict[Name, Empty] = {}
    waiting: dict[Name, Name] = {}
    expect: dict[Name, StrictInt] = {}
    effects: dict[Name, tuple[Effect, ...]] = {}
    labels: dict[Lang, Labels]

    @field_validator("guideline")
    @classmethod
    def _guideline_set(cls, v: str) -> str:
        return _text(v, "empty_guideline")

    @field_validator("states")
    @classmethod
    def _states_unique(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(v)) != len(v):
            raise ValueError("duplicate_state")
        return v

    @property
    def support(self) -> dict[str, frozenset[str]]:
        """Which event kinds may take a storyline into a state: the events of every rule into it."""
        out: dict[str, set[str]] = {s: set() for s in self.states}
        for rule in self.rules:
            out.setdefault(rule.to, set()).add(rule.event)
        return {s: frozenset(e) for s, e in out.items()}


# -- sources/<name>/source.toml ----------------------------------------------------------------------------


class Emit(Model):
    fact: Name
    kind: Name
    playbook: Name | None = None
    grade: Literal["hard"] = "hard"


class Source(Model):
    schema_version: Literal[1] = Field(alias="schema")
    name: Name
    adapter: Annotated[StrictStr, StringConstraints(pattern=r"^[a-z][a-z0-9_]*:[A-Z][A-Za-z0-9_]*$")]
    feature: Name | None = None
    extraction: Literal["model", "none"]
    authors: tuple[Literal["owner", "counterpart", "third_party", "unknown"], ...] = Field(min_length=1)
    origins: tuple[Literal["new", "quoted", "forwarded"], ...] = Field(min_length=1)
    thread: StrictBool = False
    text_days: StrictInt = Field(ge=0, le=30)
    trust: Trust
    cursor: Literal["token", "timestamp", "none"]
    emits: tuple[Emit, ...] = ()
    erase: Name


# The four methods of the adapter protocol; an adapter does I/O and structure, never reads words for meaning.
ADAPTER_METHODS: tuple[str, ...] = ("changes", "segments", "structured", "purge")


# -- skills/<name>/SKILL.md --------------------------------------------------------------------------------

SkillName = Annotated[StrictStr, StringConstraints(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$", max_length=64)]
PisaStatus = Literal["reviewed", "draft"]


class FrontMatter(Model):
    """The YAML front matter of a `SKILL.md`: the Agent Skills fields. `allowed-tools` is refused as an
    unknown key: what a turn may call is decided by the tool declarations, never by a skill."""

    name: SkillName
    description: Annotated[StrictStr, StringConstraints(min_length=1, max_length=1024)]
    license: StrictStr | None = None
    compatibility: StrictStr | None = None
    metadata: dict[StrictStr, StrictStr]


class Skill(Model):
    """A skill as the catalog holds it: the front matter with its `pisa.*` keys lifted out, and the body."""

    name: SkillName
    description: Annotated[StrictStr, StringConstraints(min_length=1, max_length=1024)]
    license: StrictStr | None = None
    compatibility: StrictStr | None = None
    metadata: dict[StrictStr, StrictStr] = {}  # the keys that are not PISA's
    status: PisaStatus
    title: StrictStr
    tools: tuple[Name, ...] = ()
    pin: Literal["night", "research", "drawing", "drawing-blocks"] | None = None  # `acts.PINS`
    source: StrictStr | None = None
    body: StrictStr
    references: dict[StrictStr, StrictStr] = {}

    @field_validator("body")
    @classmethod
    def _body_set(cls, v: str) -> str:
        return _text(v, "empty_body")

    @field_validator("title")
    @classmethod
    def _title_set(cls, v: str) -> str:
        return _text(v, "empty_title")


# -- the tool declaration (a type only: the `@tool` decorator builds these) ----------------------------


class ToolExample(Model):
    args: dict[str, Any]
    result: Any


class ToolDecl(Model):
    """What `@tool(...)` declares for one function; the 22 fields of today's `Tool` and the six it adds."""

    name: Name
    effect: Literal["read", "own_write", "proposal", "outward", "spend"]
    own: StrictBool = False
    outside: StrictStr | None = None
    system: StrictBool = False
    tier: Literal["voice", "always", "deferred"] = "deferred"
    shows: StrictBool = False
    reads_nothing: StrictBool = False
    not_data: StrictBool = False
    tap_ok: StrictBool = False
    slow: StrictBool = False
    card: StrictBool = False
    own_line: StrictBool = False
    own_rail: StrictBool = False
    drafted: StrictBool = False
    approval: (
        Literal["calendar_create", "calendar_move", "calendar_cancel", "email_send", "setting_change"] | None
    ) = None
    undo_minutes: StrictInt | None = None
    grounding: (
        Literal[
            "option", "skip", "done", "dismiss", "delete", "reschedule", "start", "priority", "add", "stop"
        ]
        | None
    ) = None
    earlier_grounds: StrictBool = False
    offered: StrictBool = False
    held: StrictBool = False
    held_outside: StrictBool = False
    output_schema: dict[str, Any] | None = None
    examples: tuple[ToolExample, ...] = ()
    when: Literal["open_storylines"] | None = None
    changes: tuple[Literal["move", "add", "remove", "note"], ...] = ()
    lists: Literal["read", "write"] | None = None
    extension: StrictStr | None = None
