"""The plan contract: what the extraction call returns, and its pure validation. No store, no model.

A plan is a list of steps `{"ref": "n1", "tool": "graph.create_node", "arguments": {...}}`, run in order by
our executor. Where a tool takes a node id (`create_edge.from`/`to`, `propose_merge.a`/`b`, the read tools'
`node` and `near`) or an edge id (`retract.edge`), the argument is either an id code showed the model (a
candidate card's node, an edge a read returned) or `"$n1"`: the result of the earlier step whose ref is `n1`
(the node a `create_node` made, the edge a `create_edge` made). The model never invents an id.

`validate(plan, types, context)` runs the checks of the spec's validations table that need nothing but the
plan, the catalog and what the call showed (`Context`), in the table's order; the first failure refuses the
call or drops the field:

- V1: each step's shape, a known tool (an extraction plan offers the write tools only: it needs no read), the
  arguments against the tool's input schema and nothing more, and every id and `$n` reference
  (`invalid_params`, MCP's -32602).
- V3, the pure part: a pointer names a segment shown in this call or returned by a read tool, a reading the
  segment showed, and words the segment showed with ids (`pointer_unresolved`: the pointer is dropped, never
  repaired; a call left with no evidence is refused). That the segment still exists, and the exact span, are
  the resolver's (`pisa.perception.store.resolve`), which `span` gives its offsets.
- V4: a segment labelled as an instruction, or of origin `signature` or `boilerplate`, supports nothing; a
  `quoted` or `forwarded` one only an event whose relation is `restates` (`evidence_not_allowed`).
- V5, the pure part: in an extraction plan every write has a pointer into the observation under read
  (`evidence_not_local`). Whether another pointer lies in an observation that supports an endpoint needs the
  store.
- V6: the node type exists; the edge type exists, is not a proposal-only type, and its ends fit by class or
  type (`unknown_type`, `type_mismatch`); attributes are among the type's codes (else the attribute is
  dropped, `type_mismatch`); a `role` label is a role of the matter's playbook whose node types fit the other
  end, a free label is letters, digits and spaces, and no other edge has a label (`bad_label`).
- V7, the pure part: a facet's name is one the type may hold (`GraphTypes.facets_of`: an entity type's own,
  any entity facet for an event) (else the facet is dropped, `type_mismatch`).
  Its strength, its copy and a key conflict are the tool's.
- V8: an event of a kind whose author is the user needs a pointer to the user's own new words in a capture
  proven to be the user's (`wrong_author`); one proven only `owner_likely` is held (`held`). A restatement
  states nothing new and is not held to it.
- V10: `when` is a pointer to words, never a date. The input schemas carry it: no write tool takes a date.

Every refusal is a code, an optional finer `detail` code and a JSON Pointer into the arguments: never a value.

**The pointer** is `{"segment": "s3", "from": "s3.2.4", "to": "s3.2.9"}`: a segment id, and the first and the
last word it points at, both included, by the ids of `pisa.perception.tools.words` (sentence 2, words 4 to 9).
`from` alone runs to the segment's last word, `to` alone from its first; neither is the whole segment. Code
copies the span: `span(shown, pointer)` is the one place a pointer's words become offsets.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from pisa.catalog.graph import GraphTypes
from pisa.perception import tools
from pisa.perception.tools import words as wordmod

REF = re.compile(r"^n[1-9][0-9]*$")
_REFERENCE = re.compile(r"^\$(n[1-9][0-9]*)$")
CODES = (
    "invalid_params",
    "pointer_unresolved",
    "evidence_not_allowed",
    "evidence_not_local",
    "unknown_type",
    "type_mismatch",
    "bad_label",
    "wrong_author",
)
# The argument fields that hold ids, per tool: (field, what it names).
ID_FIELDS: Mapping[str, tuple[tuple[str, str], ...]] = {
    "graph.search": (("near", "node"),),
    "graph.neighbors": (("node", "node"),),
    "graph.timeline": (("node", "node"),),
    "graph.create_node": (),
    "graph.create_edge": (("from", "node"), ("to", "node")),
    "graph.propose_merge": (("a", "node"), ("b", "node")),
    "graph.retract": (("edge", "edge"),),
}
# What a step's result is, for a `$n` reference to it.
MAKES = {"graph.create_node": "node", "graph.create_edge": "edge"}
_RESTATES = "restates"
_NOT_EVIDENCE = frozenset({"signature", "boilerplate"})
_RESTATE_ONLY = frozenset({"quoted", "forwarded"})


@dataclass(frozen=True)
class Shown:
    """What the call showed of one segment, as typed facts (never its text)."""

    local: bool  # a segment of the observation under read (`s1`, ...); False: one a read tool returned
    author: str
    origin: str
    trust: str  # the trust level of its observation
    # the sentences and words it showed with ids, as offsets into its text (`words.split`); None: none shown
    words: wordmod.Words | None = None
    descriptions: tuple[str, ...] = ()  # the readings it showed (`d1`, ...)
    instruction: bool = False  # the describer labelled it as text addressed to a program


@dataclass(frozen=True)
class Context:
    """What the call showed: the segments, the candidate nodes (id -> node type) and the edges it may name."""

    segments: Mapping[str, Shown]
    candidates: Mapping[str, str] = field(default_factory=dict)
    edges: frozenset[str] = frozenset()
    extraction: bool = True


@dataclass(frozen=True)
class Refusal:
    ref: str  # the step's ref; "" when the step has none
    code: str  # one of CODES
    field: str = ""  # a JSON Pointer into the arguments; "" for the call
    detail: str = ""  # a finer code (the schema checker's, or the reference problem)
    dropped: bool = False  # only the field is dropped: the call stands
    held: bool = False  # the call is held for the user, not refused outright


@dataclass(frozen=True)
class Step:
    ref: str
    tool: str
    arguments: Mapping[str, Any]  # with dropped fields removed
    accepted: bool
    refusals: tuple[Refusal, ...]
    node_type: str | None = None  # the type a create_node step makes


@dataclass(frozen=True)
class Checked:
    steps: tuple[Step, ...]

    @property
    def refusals(self) -> tuple[Refusal, ...]:
        return tuple(r for s in self.steps for r in s.refusals)

    @property
    def ok(self) -> bool:
        """Every step accepted and nothing dropped."""
        return all(s.accepted for s in self.steps) and not self.refusals


class _Refused(Exception):
    def __init__(self, refusal: Refusal) -> None:
        super().__init__(refusal.code)
        self.refusal = refusal


def allowed_tools(extraction: bool) -> tuple[str, ...]:
    return tools.WRITE_TOOLS if extraction else tools.names()


def step_schema(name: str) -> dict[str, Any]:
    """The schema of one step that calls tool `name` (its arguments refer to `#/$defs`)."""
    arguments = {k: v for k, v in tools.input_schema(name).items() if k != "$defs"}
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["ref", "tool", "arguments"],
        "properties": {
            "ref": {"type": "string", "pattern": REF.pattern},
            "tool": {"const": name},
            "arguments": arguments,
        },
    }


def plan_schema(extraction: bool = True) -> dict[str, Any]:
    """The structured output of a call that returns a plan: `{"plan": [step, ...]}`."""
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["plan"],
        "properties": {
            "plan": {"type": "array", "items": {"oneOf": [step_schema(n) for n in allowed_tools(extraction)]}}
        },
        "$defs": tools.defs(),
    }


# -- the checks --------------------------------------------------------------------------------------------


class _Run:
    def __init__(self, types: GraphTypes, context: Context) -> None:
        self.types = types
        self.context = context
        self.done: dict[str, Step] = {}  # ref -> step, in plan order

    # V1: references --------------------------------------------------------------------------------------

    def resolve_id(self, ref: str, path: str, value: str, wants: str) -> str:
        """The node type an id names (for an edge: the edge's own ref or id)."""
        m = _REFERENCE.match(value)
        if value.startswith("$") and m is None:
            raise _Refused(Refusal(ref, "invalid_params", path, "bad_ref"))
        if m is not None:
            earlier = self.done.get(m.group(1))
            if earlier is None:
                raise _Refused(Refusal(ref, "invalid_params", path, "bad_ref"))
            if MAKES.get(earlier.tool) != wants:
                raise _Refused(Refusal(ref, "invalid_params", path, "bad_ref"))
            if not earlier.accepted:
                raise _Refused(Refusal(ref, "invalid_params", path, "refused_ref"))
            return earlier.node_type or ""
        if wants == "node":
            if value not in self.context.candidates:
                raise _Refused(Refusal(ref, "invalid_params", path, "unknown_node"))
            return self.context.candidates[value]
        if value not in self.context.edges:
            raise _Refused(Refusal(ref, "invalid_params", path, "unknown_edge"))
        return ""

    # V3, V4 ---------------------------------------------------------------------------------------------

    def pointer_problem(self, pointer: Mapping[str, Any]) -> tuple[str, str] | None:
        shown = self.context.segments.get(pointer["segment"])
        if shown is None:
            return "pointer_unresolved", "segment_not_shown"
        description = pointer.get("description")
        if description is not None and description not in shown.descriptions:
            return "pointer_unresolved", "description_not_shown"
        found = span(shown, pointer)
        if isinstance(found, Refusal):
            return found.code, found.detail
        return None

    def evidence_problem(self, pointer: Mapping[str, Any], restates: bool) -> str | None:
        shown = self.context.segments[pointer["segment"]]
        if shown.instruction:
            return "instruction"
        if shown.origin in _NOT_EVIDENCE:
            return shown.origin
        if shown.origin in _RESTATE_ONLY and not restates:
            return shown.origin
        return None

    def restates(self, name: str, args: Mapping[str, Any]) -> bool:
        if name == "graph.create_node":
            attrs = args.get("attrs")
            return isinstance(attrs, Mapping) and attrs.get("relation") == _RESTATES
        if name == "graph.create_edge":
            if args.get("type") == _RESTATES:
                return True
            m = _REFERENCE.match(str(args.get("from", "")))
            earlier = self.done.get(m.group(1)) if m else None
            return earlier is not None and self.restates(earlier.tool, earlier.arguments)
        return False

    # one step -------------------------------------------------------------------------------------------

    def step(self, index: int, raw: Any) -> Step:
        notes: list[Refusal] = []
        if not (
            isinstance(raw, Mapping)
            and set(raw) == {"ref", "tool", "arguments"}
            and isinstance(raw["ref"], str)
            and isinstance(raw["tool"], str)
        ):
            return Step("", "", {}, False, (Refusal("", "invalid_params", f"/{index}", "step_shape"),))
        ref, name, args = raw["ref"], raw["tool"], raw["arguments"]
        if not REF.match(ref) or ref in self.done:
            detail = "duplicate_ref" if ref in self.done else "bad_ref"
            return Step("", name, {}, False, (Refusal("", "invalid_params", f"/{index}/ref", detail),))
        try:
            if name not in allowed_tools(self.context.extraction):
                raise _Refused(Refusal(ref, "invalid_params", "", "unknown_tool"))
            found = tools.check_arguments(name, args)
            if found:
                code, path = found[0]
                raise _Refused(Refusal(ref, "invalid_params", path, code))
            args = dict(args)
            ends = {
                f: self.resolve_id(ref, f"/{f}", args[f], wants) for f, wants in ID_FIELDS[name] if f in args
            }
            args = self.pointers(ref, name, args, notes)
            node_type = self.types_check(ref, name, args, ends, notes)
            self.author(ref, name, args, node_type)
        except _Refused as refused:
            step = Step(ref, name, raw["arguments"], False, (*notes, refused.refusal))
        else:
            step = Step(ref, name, args, True, tuple(notes), node_type)
        self.done[ref] = step
        return step

    def pointers(self, ref: str, name: str, args: dict[str, Any], notes: list[Refusal]) -> dict[str, Any]:
        """V3, V4 and V5 over the pointers of `args`: drop the ones that fail, refuse a call left with no
        evidence, or with none in the observation under read."""
        if "evidence" not in args:
            return args
        restates = self.restates(name, args)

        def keep(pointer: Mapping[str, Any], path: str) -> bool:
            problem = self.pointer_problem(pointer)
            if problem is None:
                reason = self.evidence_problem(pointer, restates)
                if reason is not None:
                    problem = ("evidence_not_allowed", reason)
            if problem is not None:
                notes.append(Refusal(ref, problem[0], path, problem[1], dropped=True))
                return False
            return True

        evidence = [p for i, p in enumerate(args["evidence"]) if keep(p, f"/evidence/{i}")]
        if not evidence:
            code = notes[-1].code if notes else "pointer_unresolved"
            raise _Refused(Refusal(ref, code, "/evidence"))
        args["evidence"] = evidence
        if "facets" in args:
            args["facets"] = [
                f for i, f in enumerate(args["facets"]) if keep(f["value"], f"/facets/{i}/value")
            ]
        if "when" in args and not keep(args["when"], "/when"):
            del args["when"]
        if self.context.extraction and not any(self.context.segments[p["segment"]].local for p in evidence):
            raise _Refused(Refusal(ref, "evidence_not_local", "/evidence"))
        return args

    def types_check(
        self, ref: str, name: str, args: dict[str, Any], ends: Mapping[str, str], notes: list[Refusal]
    ) -> str | None:
        """V6 and V7's facet names. Returns the node type a create_node makes."""
        g = self.types
        if name == "graph.create_node":
            decl = g.node_type(args["type"])
            if decl is None:
                raise _Refused(Refusal(ref, "unknown_type", "/type"))
            attrs = dict(args.get("attrs", {}))
            for key, value in list(attrs.items()):
                if key not in decl.attrs or value not in decl.attrs[key]:
                    notes.append(
                        Refusal(ref, "type_mismatch", f"/attrs/{_escape(key)}", "attr", dropped=True)
                    )
                    del attrs[key]
            if "attrs" in args:
                args["attrs"] = attrs
            facets = []
            allowed = g.facets_of(args["type"])
            for i, facet in enumerate(args.get("facets", ())):
                if facet["name"] in allowed:
                    facets.append(facet)
                else:
                    notes.append(Refusal(ref, "type_mismatch", f"/facets/{i}/name", "facet", dropped=True))
            if "facets" in args:
                args["facets"] = facets
            return args["type"]
        if name == "graph.create_edge":
            edge = g.edges.get(args["type"])
            if edge is None:
                raise _Refused(Refusal(ref, "unknown_type", "/type"))
            if edge.proposal:
                raise _Refused(Refusal(ref, "type_mismatch", "/type", "proposal_only"))
            a, b = ends["from"], ends["to"]
            for path, type_, allowed in (("/from", a, edge.from_), ("/to", b, edge.to)):
                if not _fits(g, type_, allowed):
                    raise _Refused(Refusal(ref, "type_mismatch", path))
            if (edge.same_type and a != b) or (edge.same_class and g.node_class(a) != g.node_class(b)):
                raise _Refused(Refusal(ref, "type_mismatch", "/to"))
            self.label(ref, args, edge.label, a, b)
            return None
        if name == "graph.propose_merge":
            a, b = ends["a"], ends["b"]
            if args["a"] == args["b"]:
                raise _Refused(Refusal(ref, "type_mismatch", "/b", "same_node"))
            if g.node_class(a) != "entity" or a != b:
                raise _Refused(Refusal(ref, "type_mismatch", "/b"))
        return None

    def label(self, ref: str, args: Mapping[str, Any], kind: str | None, a: str, b: str) -> None:
        label = args.get("label")
        if kind is None:
            if label is not None:
                raise _Refused(Refusal(ref, "bad_label", "/label", "no_label"))
            return
        if label is None or not label.strip():
            raise _Refused(Refusal(ref, "bad_label", "/label", "missing"))
        if kind == "free":
            if not all(c.isalnum() or c == " " for c in label):
                raise _Refused(Refusal(ref, "bad_label", "/label", "free_label"))
            return
        matter = self.types.matter_of(a)
        if matter is None or label not in matter.roles:
            raise _Refused(Refusal(ref, "bad_label", "/label", "role"))
        if b not in matter.role_types(label):
            raise _Refused(Refusal(ref, "type_mismatch", "/to", "role"))

    def author(self, ref: str, name: str, args: Mapping[str, Any], node_type: str | None) -> None:
        """V8."""
        if name != "graph.create_node" or node_type is None or self.restates(name, args):
            return
        head, _, kind = node_type.partition(".")
        event = self.types.events.get(kind) if head == "event" else None
        if event is None or event.author != "owner":
            return
        own = [
            s
            for p in args["evidence"]
            if (s := self.context.segments[p["segment"]]).author == "owner" and s.origin == "new"
        ]
        if any(s.trust == "owner_proven" for s in own):
            return
        held = any(s.trust == "owner_likely" for s in own)
        raise _Refused(Refusal(ref, "wrong_author", "/evidence", held=held))


def span(segment_shown: Shown, pointer: Mapping[str, Any]) -> tuple[int | None, int | None] | Refusal:
    """The offsets a pointer's words name in the text its segment showed: (start of `from`, end of `to`),
    end excluded, for the resolver's `start` and `end`. (None, None) for a pointer with no words: the whole
    segment. A word the segment did not show, one of another segment, or `from` after `to` is a refusal
    (`pointer_unresolved`, its `ref` and `field` for the caller to fill)."""
    first, last = pointer.get("from"), pointer.get("to")
    if first is None and last is None:
        return None, None
    sentences = segment_shown.words
    if sentences is None or not sentences:
        return Refusal("", "pointer_unresolved", detail="no_words")
    at: list[tuple[int, int]] = []
    for value in (first, last):
        if value is None:
            at.append((-1, -1))
            continue
        parsed = wordmod.parse(value) if isinstance(value, str) else None
        if parsed is None or parsed[0] != pointer.get("segment"):
            return Refusal("", "pointer_unresolved", detail="word_unknown")
        _, sentence, word = parsed
        if sentence > len(sentences) or word > len(sentences[sentence - 1]):
            return Refusal("", "pointer_unresolved", detail="word_unknown")
        at.append((sentence - 1, word - 1))
    (fs, fw), (ls, lw) = at
    if first is None:
        fs, fw = 0, 0
    if last is None:
        ls, lw = len(sentences) - 1, len(sentences[-1]) - 1
    if (fs, fw) > (ls, lw):
        return Refusal("", "pointer_unresolved", detail="word_order")
    return sentences[fs][fw][0], sentences[ls][lw][1]


def _escape(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def _fits(g: GraphTypes, node_type: str, allowed: Sequence[str]) -> bool:
    return "*" in allowed or node_type in allowed or g.node_class(node_type) in allowed


def validate(plan: Any, types: GraphTypes, context: Context) -> Checked:
    """Check every step of `plan` in order. A step that refers to a refused step is refused too."""
    if not isinstance(plan, list):
        return Checked((Step("", "", {}, False, (Refusal("", "invalid_params", "", "plan_shape"),)),))
    run = _Run(types, context)
    return Checked(tuple(run.step(i, raw) for i, raw in enumerate(plan)))


def steps_of(output: Any) -> Any:
    """The plan inside a call's structured output `{"plan": [...]}` (anything else is returned as is, and
    `validate` refuses it)."""
    if isinstance(output, Mapping) and set(output) == {"plan"}:
        return output["plan"]
    return output


__all__ = [
    "CODES",
    "ID_FIELDS",
    "REF",
    "Checked",
    "Context",
    "Refusal",
    "Shown",
    "Step",
    "allowed_tools",
    "plan_schema",
    "span",
    "step_schema",
    "steps_of",
    "validate",
]
