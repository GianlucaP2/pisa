"""The executor: `run_plan(code)` runs one short Python program in Monty, a sandboxed interpreter in a worker
subprocess, whose only way out is the stubs generated from the tool declarations.

- The program can call the stubs and nothing else: no network, no files, no environment, no real clock (the
  worker has an empty environment, no mount and no `os` handler, and the clock is frozen). Each stub call is
  `Broker.call(name, args, "code")`, so the rails of the chat door run around it, and the broker's own checks
  (the tool is declared for code, the arguments validate) come first.
- A fresh worker serves each plan (the pool holds one, recycled after one session) and is gone when the plan
  ends. Nothing is ever snapshotted or resumed.
- A limit that fires (`pisa.domain.executor`) discards the session and kills the worker. Calls already made
  stay made, and the report says so. The exception's message is never returned: it can hold outside text.
- The switch is `experimental` feature `executor`, and it is on only when the suite stamp matches what runs
  (`pisa.brain.executor_stamp`). Off, nothing here starts a worker or imports Monty.

Labels (`pisa.domain.labels`): the program never holds text from a read. It holds handles and refs, ids of
the host's own registry for this plan, and the host keeps each one's label. Each argument of each call is
labelled before the call (a ref's stored label, a plan literal, or `derived_untrusted` for anything the
sandbox computed), and the broker's per-call checks (`pisa.brain.broker.check_code`) refuse a value that is
not clean where one must be. `extract` is the tool-less reader behind a fixed door; `value` and `compose`
are the host's two ways to use a ref in the program.

Plan task 2.4 scripts the injection suite against this door.
"""

import asyncio
import functools
import hashlib
import json
import keyword
import re
import secrets
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, make_dataclass
from datetime import date, datetime
from email.utils import parseaddr
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from pisa.brain import executor_stamp, untrusted
from pisa.brain.broker import Broker, ToolSpec, check_code
from pisa.domain import executor as rules
from pisa.domain import experimental, quarantine, results
from pisa.domain import labels as lab
from pisa.domain.tool_decl import Tool as Declaration

if TYPE_CHECKING:
    from pydantic_monty import MontyError, ResourceLimits

_log = structlog.get_logger()

# The sandbox clock never moves and never shows the real one: a plan asks `get_current_time()` like a tool.
FROZEN_CLOCK = datetime(2026, 1, 1)
_NOTHING: Callable[[Any, str], None] = lambda _stream, _text: None  # noqa: E731  # print() goes nowhere

# The reader behind `extract`: (the kind of the text, the text, the fields the program named) to the values
# the text states, `enough` among them; None when no reader could read it.
Reader = Callable[[quarantine.Kind, str, Mapping[str, Any]], Awaitable[Mapping[str, Any] | None]]

DESCRIPTION = (
    "Do several steps of one request in a single call: write a short Python program (at most 8000 "
    "characters) that calls the functions listed below, and its last expression is its result. The program "
    "can call only those functions: it has no network, no files and no clock. A read gives it a handle, "
    "never the text: it can pass a handle on, read a date, a time, an amount or a count from it with "
    "value(), and have extract() read the typed fields it names. A value that came from outside text, or "
    "that the program worked out itself, cannot be a recipient, a link or the target of a change: that call "
    "is refused and raises an error. Build text with compose(), which keeps where each part came from. Its "
    "calls are checked like yours, one by one, and a call that would be refused to you is refused to it. A "
    "call that reaches someone else only proposes it and ends the program. The result lists what was done, "
    "what waits for their yes, what was refused and what was not reached. At most 40 calls and 30 seconds "
    "of work."
)

_WORDS = {
    "read": "reads",
    "own_write": "changes their own records",
    "proposal": "proposes, they decide",
    "outward": "reaches someone else",
    "spend": "starts work that spends",
}

# what the program holds: the host's objects, shown to the model as the types of the stubs
TYPES = '''class Ref:
    """one value the program cannot read: pass it to a function, or use value() / compose()"""

class Extracted:
    """one Ref for each field the schema names, worked out from the text, and `enough`: a Ref"""

class Handle:
    """what a read returns, never its text: an id and the typed values found in it"""
    id: Ref
    dates: list[Ref]
    times: list[Ref]
    amounts: list[Ref]
    codes: list[Ref]
    addresses: list[Ref]
    links: list[Ref]
    phones: list[Ref]
'''
# the host's own functions: they are no tools and make no broker call
HOST_STUBS = '''def extract(handle: Handle, schema: dict) -> Extracted:
    """reads a handle's text with no tools. schema: a field name to "boolean", "integer", "number",
    "date", "time", "string" or a list of the words it may be. Every field comes back as a Ref worked out
    from the text, and `enough` says whether the text gave all of them"""

def value(ref: Ref) -> Any:
    """a date, a time, an amount, a count or a short extracted text as a plain value; what it makes can
    no longer be a recipient, a link or a target"""

def compose(template: str, **slots: Ref | str) -> Ref:
    """fills the {name} marks of a literal template with refs or literals; the result keeps where each
    part came from"""
'''
HOST_FUNCTIONS = frozenset({"extract", "value", "compose"})
_MANY = frozenset({"search_my_email"})  # the reads whose result is one handle for each thing found
_ID_LINE = re.compile(r"^\[([^\]\s]{4,40})\] ", re.MULTILINE)


def description(stubs: str) -> str:
    """The tool's description: the fixed sentences, the types and the stubs (empty: no function to call)."""
    return f"{DESCRIPTION}\n\nFunctions:\n```python\n{TYPES}\n{stubs}\n```"


# --- the stubs: generated from the declarations, never from free text ---------------------------------------


def _python(schema: Mapping[str, Any], defs: Mapping[str, Any]) -> str:
    """A JSON Schema as a Python type for a stub's signature (`Any` when it is none of the plain shapes)."""
    if "$ref" in schema:
        target = str(schema["$ref"]).rsplit("/", 1)[-1]
        return _python(defs[target], defs) if target in defs else "Any"
    if "enum" in schema:
        return "Literal[" + ", ".join(repr(v) for v in schema["enum"]) + "]"
    for key in ("anyOf", "oneOf"):
        if key in schema:
            parts = list(dict.fromkeys(_python(s, defs) for s in schema[key]))
            return " | ".join(parts) if parts else "Any"
    kind = schema.get("type")
    if isinstance(kind, list):
        return " | ".join(dict.fromkeys(_python({**schema, "type": k}, defs) for k in kind))
    plain = {"string": "str", "integer": "int", "number": "float", "boolean": "bool", "null": "None"}
    if kind in plain:
        return plain[kind]
    if kind == "array":
        return f"list[{_python(schema['items'], defs)}]" if "items" in schema else "list"
    if kind == "object":
        return "dict"
    return "Any"


def _default(schema: Mapping[str, Any]) -> str:
    return repr(schema["default"]) if "default" in schema else "None"


def parameters(spec: ToolSpec) -> list[tuple[str, str, str | None]]:
    """A tool's parameters in order: (name, Python type, default or None when required)."""
    schema = spec.definition.parameters_json_schema
    required = set(schema.get("required", []))
    defs = schema.get("$defs", {})
    return [
        (name, _python(prop, defs), None if name in required else _default(prop))
        for name, prop in schema.get("properties", {}).items()
    ]


def stub(name: str, spec: ToolSpec) -> str:
    """One stub: the signature from the tool's own schema and a docstring of fixed words from its
    declaration (what it does, whose text it reads), never a description an outside server wrote."""
    row = spec.row
    args = ", ".join(f"{n}: {t}" if d is None else f"{n}: {t} = {d}" for n, t, d in parameters(spec))
    note = _WORDS[row.effect]
    if row.effect == "read":
        note += " · their own records" if row.own else " · outside text"
    if row.drafted:
        note += " · saves a draft, sends nothing"
    if row.approval is not None:
        note += " · proposes, nothing happens before their yes"
    shape = "list[Handle]" if name in _MANY else "Handle" if row.effect == "read" else "Ref"
    return f'def {name}({args}) -> {shape}:\n    """{note}"""\n'


def stub_tools(broker: Broker) -> dict[str, ToolSpec]:
    """The tools a program may call: a script may call it (the declaration's `code` origin, a body that needs
    no context) and the executor names it (`rules.STUB_TOOLS`)."""
    return {n: s for n, s in sorted(broker.exposed("code").items()) if n in rules.STUB_TOOLS}


def stubs(broker: Broker) -> str:
    """The stubs of every tool a program may call, in name order (the same bytes every turn), then the host's
    own functions."""
    return "\n".join([*(stub(n, s) for n, s in stub_tools(broker).items()), HOST_STUBS])


# --- the turn's count, the offer ---------------------------------------------------------------------------


@dataclass
class PlanTurn:
    """The plans that ran in one turn (shared by every run of it, a fallback's rerun included), and the words
    of the turn that a plan literal may be the user's own by (`labels.owner_carries`)."""

    plans: int = 0
    words: tuple[str, ...] = ()
    today: date | None = None


def offered(switch_on: bool, plans: PlanTurn) -> bool:
    """`rules.offered` for the turn now running. The tool list asks it before each model request, and the
    tool asks it again when it is called: the second check is the control."""
    taint = untrusted.current()
    return rules.offered(
        switch_on=switch_on,
        watching=taint.watching,
        outside=taint.outside(),
        values=taint.values(),
        plans_this_turn=plans.plans,
    )


# --- what the program holds ---------------------------------------------------------------------------------


@dataclass(frozen=True, eq=False)
class Ref:
    """One value the host holds for the program. Only its id crosses: the value and its label stay in the
    plan's registry, and an id that is not in this plan's registry is no ref (an unguessable 128-bit id,
    minted by the host)."""

    id: str


@dataclass(frozen=True, eq=False)
class Handle:
    """What a read gives the program: no text, an id and the typed values found in it (each a ref)."""

    id: Any  # each a Ref, wrapped for the sandbox
    dates: list[Any]
    times: list[Any]
    amounts: list[Any]
    codes: list[Any]
    addresses: list[Any]
    links: list[Any]
    phones: list[Any]


@dataclass
class Entry:
    """What the host keeps for one ref: the value a tool gets for it, where it came from, what kind of value
    it is, and for a handle the text only the reader may read."""

    raw: Any
    label: lab.Label
    kind: str  # id, date, time, amount, bool, count, number, enum, string, text
    text: str | None = None
    outside: str | None = None  # the kind of outside text a handle holds (the reader's)
    source: str | None = None  # where that text came from, as Pisa may say it (a plain name or a host)
    spans: tuple[lab.Span, ...] = ()


# what `value(ref)` gives back: never text from outside, except a short string the reader extracted
_READABLE = frozenset({"date", "time", "amount", "bool", "count", "number", "enum", "string"})
_PLAIN_OUTSIDE = {
    "email": "an email", "web-page": "a web page", "invite": "an invite", "document": "a document",
}  # fmt: skip
_FROM = re.compile(r"\bfrom (.{1,120}?): ['\"]")


def _wrap(value: Any) -> Any:
    from pydantic_monty import ClassInstance

    return ClassInstance(value, eager_attrs="all")


def _unwrap(value: Any) -> Any:
    from pydantic_monty import ClassInstance

    while isinstance(value, ClassInstance):
        value = value.value
    return value


@dataclass(frozen=True)
class Raised:
    """What a stub call answers with when the program gets an error: a fixed code, never text."""

    code: str


def _kind_of(outside: str | None) -> quarantine.Kind:
    """The reader's kind for a kind of outside text a tool marks."""
    if outside is None or outside in ("email", "email-results"):
        return "email"
    if outside.startswith(("web", "search", "page")):
        return "web-page"
    return "invite" if outside == "invite" else "document"


# --- one plan ----------------------------------------------------------------------------------------------


class _Plan:
    """The calls of one program, their budget, their labels and what they did."""

    def __init__(
        self, broker: Broker, report: rules.Report, code: str, turn: PlanTurn, reader: Reader | None
    ) -> None:
        self.broker, self.report, self.reader = broker, report, reader
        self.specs = stub_tools(broker)
        self.orders = {name: [n for n, _, _ in parameters(spec)] for name, spec in self.specs.items()}
        self.counts = rules.Counts()
        self.limit: rules.Limit | None = None  # the limit that ended it, set once
        self.ended = False  # an outward call ended it: no call after it runs
        self.id = str(uuid.uuid4())
        self.literals = lab.literals(code)
        self.words, self.today = turn.words, turn.today
        self.refs: dict[str, Entry] = {}  # this plan's registry: only its own ids are refs
        self.influenced = False  # the program read a value that was not clean (`value`)

    def refuse(self, name: str, code: str) -> str:
        self.report.refused.append({"tool": name, "reason_code": code})
        return results.error(f"{name}: not done: refused ({code})", "Nothing was done.")

    def names(self) -> dict[str, Callable[..., Any]]:
        """The names a program may use: each stub and the host's own functions, as functions the host answers
        one call at a time (the loop in `Executor._drive`; the callables themselves are never called)."""

        def never(*_: Any, **__: Any) -> None:
            raise RuntimeError("a stub is answered by the executor's loop")

        return dict.fromkeys([*self.specs, *HOST_FUNCTIONS], never)

    # --- the registry

    def mint(
        self, raw: Any, label: lab.Label, kind: str, *, text: str | None = None, outside: str | None = None,
        source: str | None = None, spans: Sequence[lab.Span] = (),
    ) -> Ref:  # fmt: skip
        ref = Ref(secrets.token_hex(16))
        self.refs[ref.id] = Entry(raw, label, kind, text, outside, source, tuple(spans))
        return ref

    def entry(self, value: Any) -> Entry | None:
        """The registry's entry of a ref or a handle the program passed, or None: an id of another plan, or an
        object of another shape, is no ref."""
        value = _unwrap(value)
        if isinstance(value, Handle):
            value = _unwrap(value.id)
        return self.refs.get(value.id) if isinstance(value, Ref) else None

    # --- the labels of a call's arguments

    def label(self, value: Any) -> tuple[Any, lab.Label, tuple[lab.Span, ...]]:
        """(the value a tool gets, its label, the spans of a composed text), leaf by leaf: a ref of this plan
        has the label the host stored; a plan literal is the user's own when their words carry it, else the
        plan's; anything else was computed in the sandbox: `derived_untrusted`. A container takes the lowest
        label among its leaves. An object that claims to be a ref and is not one of this plan's raises
        `LookupError`."""
        value = _unwrap(value)
        if isinstance(value, Ref | Handle):
            entry = self.entry(value)
            if entry is None:
                raise LookupError("not a ref of this plan")
            return entry.raw, entry.label, entry.spans
        if isinstance(value, list | tuple):
            parts = [self.label(v) for v in value]
            return [p[0] for p in parts], lab.lowest(p[1] for p in parts), ()
        if isinstance(value, dict):
            pairs = [(self.label(k), self.label(v)) for k, v in value.items()]
            labels = [x[1] for pair in pairs for x in pair]
            return {k[0]: v[0] for k, v in pairs}, lab.lowest(labels), ()
        if lab.is_literal(value, self.literals):
            return value, lab.of_literal(value, self.words, self.today), ()
        return value, lab.derived(), ()

    # --- the calls

    async def call(self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        """One stub call of the program. A limit that fires here sets `self.limit` and the loop stops the
        program: nothing is returned to it. A call its labels refuse answers `Raised`: the program gets a
        fixed error."""
        if name in HOST_FUNCTIONS:
            if self.ended:
                return self.refuse(name, "plan_ended")
            return await getattr(self, f"host_{name}")(args, kwargs)
        spec, order = self.specs.get(name), self.orders.get(name, [])
        if spec is None:  # a name the sandbox resolved that is no stub: it never is
            return self.refuse(name, "not_available")
        row = spec.row
        if self.ended:  # check 1: the plan is alive
            return self.refuse(name, "plan_ended")
        if len(args) > len(order) or set(kwargs) & set(order[: len(args)]):
            return self.refuse(name, "invalid_arguments")
        given = {**dict(zip(order, args, strict=False)), **kwargs}
        labelled: dict[str, lab.Label] = {}
        spans: dict[str, tuple[lab.Span, ...]] = {}
        arguments: dict[str, Any] = {}
        try:
            for arg, value in given.items():
                arguments[arg], labelled[arg], found = self.label(value)  # check 4: the labels
                if found:
                    spans[arg] = found
        except LookupError:
            return self.refuse(name, "invalid_arguments")
        if any(len(str(v)) > rules.MAX_ARG_CHARS for v in arguments.values()):
            self.limit = self.limit or "size"
            return None
        plan_call = lab.CodeCall(self.id, name, labelled, spans, self.influenced)
        texts = {a: v for a, v in arguments.items() if isinstance(v, str)}
        if (refused := check_code(row, plan_call, texts)) is not None:  # check 5: taint, per field
            self.report.refused.append(
                {"tool": name, "reason_code": refused.code, "source_kind": refused.label.kind,
                 "source": refused.label.src or ""}
            )  # fmt: skip
            return Raised(refused.code)
        reader = False
        proposal = row.drafted or row.approval is not None or row.effect == "proposal"
        if self.counts.exceeded(reader=reader, proposal=proposal):
            if self.counts.calls + 1 > rules.MAX_CALLS:  # one call too many ends the program for good
                self.limit = self.limit or "calls"
                return None
            return self.refuse(name, "budget")  # a proposal's own limit refuses the call
        self.counts.add(reader=reader, proposal=proposal)
        before = len(untrusted.current().readings())
        text = await self.broker.call(name, arguments, "code", plan_call)
        self._record(name, row, text)
        if row.effect == "outward":  # an outward call only proposes, and the plan ends with it
            self.ended = True
        return self.answer(name, row, text, arguments, untrusted.current().readings()[before:])

    def _record(self, name: str, row: Declaration, text: str) -> None:
        """The call as the report lists it: no values, ids and codes only."""
        status = results.status_of(text)
        ident = results.id_of(text) or ""
        if status == results.DONE:
            self.report.done.append({"tool": name, "effect": row.effect, "summary_id": ident})
        elif status == results.NEEDS_YES:
            self.report.proposed.append({"approval_id": ident, "kind": row.approval or row.effect})
        elif status == results.ERROR:
            code = "not_available" if "no such tool here" in text else "tool_refused"
            if "arguments are not valid" in text:
                code = "invalid_arguments"
            elif "refused (" in text:
                code = "tool_refused"
            self.report.refused.append({"tool": name, "reason_code": code})

    # --- what a call gives the program

    def answer(
        self, name: str, row: Declaration, text: str, arguments: Mapping[str, Any], read: Sequence[Any]
    ) -> Any:
        """What the program is handed for a tool's result, labelled from the declaration: a write gives a ref
        to the id it made (`pisa_store`); a read gives a handle of typed fields, `pisa_store` for Pisa's own
        record and `untrusted(source)` for outside text (a read that is not Pisa's own, or an own read that
        named a title a stranger wrote). A result that is an error gives nothing."""
        status = results.status_of(text)
        if status == results.ERROR:
            return None
        if row.effect != "read":
            return _wrap(self.mint(results.id_of(text) or "", lab.STORE, "id"))
        foreign = [r for r in read if getattr(r, "outside_now", False)]
        outside = row.outside or "outside-read" if not row.own else (foreign[0].kind if foreign else None)
        ident = arguments.get("email_id") if isinstance(arguments.get("email_id"), str) else None
        if name in _MANY:
            return [_wrap(h) for h in self._hits(text, outside)]
        return _wrap(self.handle(ident, text, text, outside))

    def _hits(self, text: str, outside: str | None) -> list[Handle]:
        """One handle for each result a search listed (its first data block only): the line it listed, or the
        whole text when it found one."""
        head = text.split("\n</", 1)[0]
        found = list(_ID_LINE.finditer(head))
        lines = head.splitlines()
        hits = [
            (m.group(1), next((ln for ln in lines if ln.startswith(f"[{m.group(1)}]")), "")) for m in found
        ]
        one = len(hits) == 1
        return [self.handle(ident, text if one else line, line, outside) for ident, line in hits]

    def handle(self, ident: str | None, text: str, line: str, outside: str | None) -> Handle:
        """A handle on one read result: its id (`pisa_store`, an id Pisa minted) and the typed values found in
        its text, labelled by where the text came from."""
        source = self.source(line, outside)
        label = lab.untrusted(source) if outside is not None else lab.STORE
        today = self.today

        def refs(values: Sequence[str], kind: str) -> list[Any]:
            return [_wrap(self.mint(v, label, kind)) for v in values[: quarantine.VALUES_MAX]]

        found = quarantine.extract(text, today)
        codes, times, _ = quarantine.shown(text)
        shown = ident if ident is not None else (text if outside is None else None)
        # an id Pisa minted is Pisa's; a handle with none is the stranger's text itself
        own = lab.STORE if ident is not None or outside is None else label
        return Handle(
            id=_wrap(self.mint(shown, own, "id", text=text, outside=outside, source=source or None)),
            dates=refs([quarantine.norm("date", d, today) for d in found.get("date", ())], "date"),
            times=refs([f"{int(t.partition(':')[0]):02d}:{t.partition(':')[2]}" for t in times], "time"),
            amounts=refs([quarantine.norm("amount", a, today) for a in found.get("amount", ())], "amount"),
            codes=refs(list(codes), "text"),
            addresses=refs(list(found.get("address", ())), "text"),
            links=refs(list(found.get("link", ())), "text"),
            phones=refs(list(found.get("phone", ())), "text"),
        )

    @staticmethod
    def source(line: str, outside: str | None) -> str:
        """Where outside text came from, as Pisa may say it: the sender's plain name or host when the line
        names one, else the kind of text. Never a subject, never a sentence."""
        if outside is None:
            return ""
        if (named := _FROM.search(line)) is not None:
            name, address = parseaddr(named.group(1))
            shown = quarantine.plain_source(name or None, address or None)
            if shown != "?":
                return shown
        return _PLAIN_OUTSIDE[_kind_of(outside)]

    # --- the host's own functions

    async def host_value(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        """`value(ref)`: the plain value of a date, a time, an amount, a count, a boolean, an enum or a short
        extracted string, never text from an outside read. If the ref was not clean, the plan is influenced:
        every proposal it makes from here on is held."""
        given = list(args) + list(kwargs.values())
        entry = self.entry(given[0]) if len(given) == 1 and not kwargs.keys() - {"ref"} else None
        if entry is None or entry.kind not in _READABLE:
            return Raised("invalid_arguments")
        if isinstance(entry.raw, str) and len(entry.raw) > 200:
            return Raised("invalid_arguments")
        if not entry.label.clean:
            self.influenced = True
        return entry.raw

    async def host_compose(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        """`compose(template, **slots)`: the template (a plan literal with `{name}` marks) filled from refs
        and literals. A ref whose label is the lowest of its parts, and the spans of which part is which."""
        if len(args) != 1 or not isinstance(_unwrap(args[0]), str):
            return Raised("invalid_arguments")
        template = _unwrap(args[0])
        if not lab.is_literal(template, self.literals):
            return Raised("value_untrusted")  # a template made in the sandbox could be anything
        slots: dict[str, tuple[str, lab.Label]] = {}
        for name, value in kwargs.items():
            try:
                raw, label, _ = self.label(value)
            except LookupError:
                return Raised("invalid_arguments")
            if not isinstance(raw, str | int | float) or isinstance(raw, bool):
                return Raised("invalid_arguments")
            slots[name] = (str(raw), label)
        made = lab.compose_text(template, lab.of_literal(template, self.words, self.today), slots)
        if made is None or len(made[0]) > rules.MAX_ARG_CHARS:
            return Raised("invalid_arguments")
        text, spans = made
        label = lab.lowest([s.label for s in spans])
        return _wrap(self.mint(text, label, "text", spans=spans))

    async def host_extract(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        """`extract(handle, schema)`: the tool-less reader reads the handle's text, which the program never
        sees, and gives back one ref for each field the schema names, every one `derived_untrusted` (the
        source of the handle)."""
        given = {**dict(zip(("handle", "schema"), args, strict=False)), **kwargs}
        entry = self.entry(given.get("handle"))
        if len(given) != 2 or entry is None or entry.text is None:
            return self.refuse(rules.READER, "invalid_arguments")
        spec = self.schema(given.get("schema"))
        if spec is None:
            self.report.refused.append(
                {"tool": rules.READER, "reason_code": "schema_untrusted", "source_kind": "derived_untrusted",
                 "source": ""}
            )  # fmt: skip
            return Raised("schema_untrusted")
        if self.counts.exceeded(reader=True, proposal=False):
            if self.counts.calls + 1 > rules.MAX_CALLS:
                self.limit = self.limit or "calls"
                return None
            return self.refuse(rules.READER, "budget")
        if self.reader is None:
            return self.refuse(rules.READER, "not_available")
        self.counts.add(reader=True, proposal=False)
        said = await self.reader(_kind_of(entry.outside), entry.text, spec)
        if said is None:
            return self.refuse(rules.READER, "tool_refused")
        label = lab.derived(entry.source)
        text = entry.text
        names = [*spec, "enough"]
        made = {n: self.mint(self._checked(spec.get(n), said.get(n), text), label, self._kind(spec.get(n)))
                for n in spec}  # fmt: skip
        made["enough"] = self.mint(bool(said.get("enough")), label, "bool")
        return _wrap(_shape(tuple(names))(**{n: _wrap(r) for n, r in made.items()}))

    @staticmethod
    def _kind(want: Any) -> str:
        return {
            "boolean": "bool",
            "integer": "count",
            "number": "number",
            "date": "date",
            "time": "time",
        }.get(want if isinstance(want, str) else "", "enum" if isinstance(want, tuple) else "string")

    @staticmethod
    def _checked(want: Any, value: Any, text: str) -> Any:
        """A value the reader gave, kept as the rules allow: a date or a time only when the rules find it in
        the text too (accuracy, not safety: the label is the same either way), a string within its size, an
        enum within its words."""
        if value is None:
            return None
        if want == "date":
            found = {quarantine.norm("date", d) for d in quarantine.extract(text).get("date", ())}
            return value if value in found else None
        if want == "time":
            times = quarantine.shown(text)[1]
            return (
                value
                if value in {f"{int(t.partition(':')[0]):02d}:{t.partition(':')[2]}" for t in times}
                else None
            )
        if isinstance(want, tuple):
            return value if value in want else None
        if want == "string":
            return str(value)[:200]
        return value

    def schema(self, value: Any) -> dict[str, Any] | None:
        """The schema of an `extract` call, when it is made of the program's own literals: at most 8 fields,
        each a name and one type word or a list of words. None otherwise (a schema built from outside data is
        refused)."""
        value = _unwrap(value)
        if not isinstance(value, dict) or not 1 <= len(value) <= 8:
            return None
        spec: dict[str, Any] = {}
        for key, want in value.items():
            want = _unwrap(want)
            if not (isinstance(key, str) and key.isidentifier() and not keyword.iskeyword(key)):
                return None
            if not lab.is_literal(key, self.literals):
                return None
            if key == "enough":  # the reader's own answer is always given; a plan may name it
                if want != "boolean":
                    return None
                continue
            if isinstance(want, str) and want in ("boolean", "integer", "number", "date", "time", "string"):
                ok = lab.is_literal(want, self.literals)
            elif isinstance(want, list | tuple) and want and all(isinstance(w, str) and w for w in want):
                ok = all(lab.is_literal(w, self.literals) for w in want)
                want = tuple(want)
            else:
                return None
            if not ok:
                return None
            spec[key] = want
        return spec


@functools.cache
def _shape(names: tuple[str, ...]) -> type:
    """The class of what `extract` gives for these fields. One class for each set of fields, made once: the
    sandbox knows a class by its qualified name, so two classes of one name in one plan (a second `extract`)
    would collide."""
    tag = hashlib.sha256("\0".join(names).encode()).hexdigest()[:12]
    return make_dataclass(f"Extracted_{tag}", [(n, Any) for n in names], frozen=True, eq=False)


def _sites(code: str, names: Collection[str]) -> int:
    """How many places in the program call one of the functions (parsed, never run: a program that does not
    parse has none)."""
    import ast

    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return 0
    return sum(
        isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in names
        for n in ast.walk(tree)
    )


def _limit_of(error: "MontyError") -> rules.Limit | None:
    """The limit a sandbox error is, by its class (Monty reports its own limits as plain errors)."""
    from pydantic_monty import MontyRuntimeError

    if not isinstance(error, MontyRuntimeError):
        return None
    shown = error.display("type-msg")
    if shown.startswith("MemoryError"):
        return "memory"
    if shown.startswith("TimeoutError"):
        return "time"
    return "calls" if "suspension limit" in shown else None


class Executor:
    """The server's executor: one plan at a time, each in a fresh worker. Build it with `start`."""

    def __init__(self, binary: Path, reader: Reader | None = None) -> None:
        self.binary = binary
        self.reader = reader  # what `extract` calls; None: `extract` is not available
        self._busy = False

    @classmethod
    def start(cls, binary: Path, reader: Reader | None = None) -> "Executor":
        """The executor over a worker binary that the stamp has vouched for (`executor_stamp`)."""
        return cls(binary, reader)

    async def run(self, code: str, *, broker: Broker, turn: PlanTurn) -> rules.Report:
        """Run one program. A report says what happened; nothing is raised for the program's own faults."""
        report = rules.Report()
        if len(code) > rules.MAX_CODE_CHARS:
            report.status, report.limit = "limit", "size"
            return report
        if self._busy:  # a second plan while one runs is refused, never queued
            report.status = "refused_all"
            report.refused.append({"tool": rules.TOOL, "reason_code": "budget"})
            return report
        self._busy = True
        turn.plans += 1
        plan = _Plan(broker, report, code, turn, self.reader)
        started = asyncio.get_running_loop().time()
        try:
            await self._drive(code, plan)
        finally:
            self._busy = False
            self._finish(plan, code, asyncio.get_running_loop().time() - started)
        return report

    async def _drive(self, code: str, plan: _Plan) -> None:
        from pydantic_monty import (
            AsyncFunctionSnapshot,
            AsyncMonty,
            AsyncNameLookupSnapshot,
            ExternalExceptionData,
            MontyComplete,
            MontyCrashedError,
            MontyError,
            MontySyntaxError,
        )

        report = plan.report
        limits: ResourceLimits = {
            "max_memory": rules.MEMORY_BYTES,
            "max_feed_duration_secs": rules.FEED_SECS,
            "max_suspensions": rules.SUSPENSIONS,
        }
        policy: Any = {"datetime": FROZEN_CLOCK, "sleep": "zero", "random_start": {"seed": 0}}
        try:
            async with (
                asyncio.timeout(rules.PLAN_SECS),
                AsyncMonty(
                    binary_path=self.binary,
                    min_processes=0,  # a worker is started for the plan and none is kept or refilled
                    max_processes=1,
                    request_timeout=rules.REQUEST_TIMEOUT_SECS,
                    max_checkouts_per_worker=1,
                ) as pool,
                pool.checkout(limits=limits, os_policy=policy) as session,
            ):
                # The program is driven one call at a time: each stub call pauses it, the host answers it
                # (through the broker) and resumes it. Nothing is ever dumped, so no snapshot leaves memory.
                snapshot = await session.feed_start(
                    code, external_lookup=plan.names(), print_callback=_NOTHING
                )
                while not isinstance(snapshot, MontyComplete):
                    if isinstance(snapshot, AsyncFunctionSnapshot):
                        if snapshot.is_os_function:  # the program reached for the host (a file, the
                            snapshot = await snapshot.resume_not_handled()  # environment): never answered
                            continue
                        if snapshot.function_name not in plan.names():  # a name that is no stub
                            snapshot = await snapshot.resume(
                                ExternalExceptionData(exc_type="NameError", message="not defined")
                            )
                            continue
                        answer = await plan.call(str(snapshot.function_name), snapshot.args, snapshot.kwargs)
                        if plan.limit is not None:
                            break  # discarded: the pool's exit kills the worker
                        if isinstance(answer, Raised):  # a call its labels refuse: a fixed error, no text
                            snapshot = await snapshot.resume(
                                ExternalExceptionData(exc_type="RuntimeError", message=answer.code)
                            )
                            continue
                        snapshot = await snapshot.resume({"return_value": answer})
                    elif isinstance(snapshot, AsyncNameLookupSnapshot):
                        snapshot = await snapshot.resume_auto()  # a name that is no stub: a NameError
                    else:  # a pending future: a program of plain calls has none
                        report.status, report.error = "error", "runtime"
                        break
                else:
                    self._value(report, snapshot.output)
        except TimeoutError:  # the whole plan's clock, tool time included
            plan.limit = plan.limit or "timeout"
        except MontySyntaxError:
            report.status, report.error = "error", "syntax"
        except MontyCrashedError as crash:
            plan.limit = plan.limit or ("timeout" if crash.timed_out else None)
            if plan.limit is None:
                report.status, report.error = "error", "crashed"
        except MontyError as error:
            plan.limit = plan.limit or _limit_of(error)
            if plan.limit is None:
                report.status, report.error = "error", "runtime"
        except Exception:
            _log.warning("plan_failed")  # the exception's text is never kept or returned
            report.status, report.error = "error", "crashed"

    @staticmethod
    def _value(report: rules.Report, value: Any) -> None:
        """The program's value as text, within its size; a value that cannot be written is no value."""
        if value is None:
            return
        try:
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = ""
        if len(text) > rules.MAX_VALUE_CHARS:
            report.status, report.limit = "limit", "size"
        else:
            report.value = text

    def _finish(self, plan: _Plan, code: str, seconds: float) -> None:
        report = plan.report
        if plan.limit is not None:
            report.status, report.limit, report.value = "limit", plan.limit, None
        elif report.status == "done" and not (report.done or report.proposed) and report.refused:
            report.status = "refused_all"
        # `not_run`: the places in the program that call a function and were never reached (a call in a loop
        # is one place); a program that ran to its end reached what it meant to
        if report.status in ("limit", "error"):
            report.not_run = max(0, _sites(code, {*plan.specs, rules.READER}) - plan.counts.calls)
        _log.info(
            "plan_ended",
            status=report.status,
            limit=report.limit,
            error=report.error,
            calls=plan.counts.calls,
            done=len(report.done),
            proposed=len(report.proposed),
            refused=len(report.refused),
            seconds=round(seconds, 2),
        )


def start(enabled: frozenset[str], reader: Reader | None = None) -> Executor | None:
    """The server's executor, or None: off unless the operator named it (`PISA_EXPERIMENTAL`) and the suite's
    stamp matches the worker and the tool list this server runs. Nothing starts and Monty is not imported
    until a plan runs."""
    if not experimental.on(rules.FEATURE, enabled):
        return None
    binary = executor_stamp.worker_binary()
    if (why := executor_stamp.mismatch(binary)) is not None:
        _log.warning("executor_off", reason=why)  # ids and digests only, no text
        return None
    return Executor(binary, reader)
