"""Labels: where a value that a program (`run_plan`) holds came from. Pure rules, no I/O.

A label is kept by the host; the sandbox never holds it and cannot change it. Two levels matter for policy:
clean (`owner`, `plan`, `pisa_store`, `same_thread`) and not clean (`untrusted`, `derived_untrusted`). A value
made from several values takes the lowest level among them.

The rule for an outward field (the conservative one): it is clean only if it is a plan literal (equal to a
whole constant of the program's own syntax tree) or a host-minted ref with a clean stored label. Anything
computed in the sandbox is `derived_untrusted`, whatever it was computed from.

`FIELD_RULES` says which fields of which tools must be clean (class C: refused otherwise) and which are only
shown with their marker (class S: a card made of a not-clean value is held).
"""

import ast
import unicodedata
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

from pisa.domain import quarantine

Kind = Literal["owner", "plan", "pisa_store", "same_thread", "untrusted", "derived_untrusted"]
CLEAN: frozenset[Kind] = frozenset({"owner", "plan", "pisa_store", "same_thread"})
# lowest first: derived = outside < thread < records < pisa < owner (a tie goes to `derived_untrusted`)
_RANK: dict[Kind, int] = {
    "derived_untrusted": 0, "untrusted": 1, "same_thread": 2, "pisa_store": 3, "plan": 4, "owner": 5,
}  # fmt: skip
THE_PROGRAM = "the program"  # the source of a value no single source made
SOURCE_MAX = quarantine.SOURCE_MAX


@dataclass(frozen=True)
class Label:
    kind: Kind
    src: str | None = None  # the source as Pisa may say it (a plain name or a host); only when not clean

    @property
    def clean(self) -> bool:
        return self.kind in CLEAN


OWNER = Label("owner")
PLAN = Label("plan")
STORE = Label("pisa_store")
THREAD = Label("same_thread")


def untrusted(src: str) -> Label:
    return Label("untrusted", src[:SOURCE_MAX])


def derived(src: str | None = None) -> Label:
    return Label("derived_untrusted", (src or THE_PROGRAM)[:SOURCE_MAX])


def lowest(labels: Iterable[Label]) -> Label:
    """The label of a value made from these: the lowest level among them. Several different sources of a
    not-clean result are named as `the program`."""
    parts = list(labels)
    if not parts:
        return PLAN
    low = min(parts, key=lambda lab: _RANK[lab.kind])
    if low.clean:
        return low
    sources = {lab.src for lab in parts if not lab.clean}
    kind: Kind = "derived_untrusted" if any(lab.kind == "derived_untrusted" for lab in parts) else low.kind
    if len(sources) == 1:
        return Label(kind, next(iter(sources)))
    return Label(kind, THE_PROGRAM)


# --- plan literals ------------------------------------------------------------------------------------------

Literal_ = tuple[type, Any]


def literals(code: str) -> frozenset[Literal_]:
    """Every string, number, boolean and `None` constant of the program (parsed, never run). An f-string's
    fragments are not constants: its result is never a literal. A type travels with the value, so `1`,
    `True` and `1.0` are three constants. A program that does not parse has none."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return frozenset()
    found: set[Literal_] = set()
    fragments = {id(c) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for c in ast.walk(n)
                 if isinstance(c, ast.Constant)}  # fmt: skip
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and id(node) not in fragments:
            if node.value is None or isinstance(node.value, str | int | float | bool):
                found.add((type(node.value), node.value))
    return frozenset(found)


def is_literal(value: Any, known: Collection[Literal_]) -> bool:
    """A value equal to a whole constant of the program (a string matches whole and exactly, never a
    substring, never case-folded, never a concatenation of two constants)."""
    return value is None or (isinstance(value, str | int | float | bool) and (type(value), value) in known)


def _plain(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def owner_carries(text: str, words: Iterable[str], today: date | None = None) -> bool:
    """The user's own words of this turn carry the value: an address, a link, a phone number, an amount or a
    date they wrote (`quarantine.in_words`), or, for other text, the literal is a substring of their words
    after normalisation."""
    said = [w for w in words if w]
    if not said or not text.strip():
        return False
    found = quarantine.carried(text, today)
    if found and all(quarantine.in_words(what, value, said, today) for what, value in found):
        return True
    needle = _plain(text)
    return bool(needle) and any(needle in _plain(w) for w in said)


def of_literal(text: Any, words: Iterable[str], today: date | None = None) -> Label:
    """`owner` when their words carry a plan literal, else `plan`."""
    return OWNER if isinstance(text, str) and owner_carries(text, words, today) else PLAN


# --- the fields ---------------------------------------------------------------------------------------------

Reason = Literal[
    "recipient_untrusted", "link_untrusted", "target_untrusted", "amount_untrusted", "attachment_untrusted",
    "value_untrusted", "schema_untrusted",
]  # fmt: skip
REASONS: tuple[str, ...] = (
    "recipient_untrusted", "link_untrusted", "target_untrusted", "amount_untrusted", "attachment_untrusted",
    "value_untrusted", "schema_untrusted",
)  # fmt: skip


@dataclass(frozen=True)
class Rule:
    """A class C field: only these labels fill it; any other refuses the call with `reason`."""

    reason: Reason
    accepts: frozenset[Kind]


# A recipient: the user's words, their records (a correspondent they wrote to), the thread. A `plan` literal
# is accepted here and then meets the tool's own known-recipient rule (`_new_recipient`), which the broker
# does not replace.
RECIPIENT = Rule("recipient_untrusted", frozenset({"owner", "pisa_store", "same_thread", "plan"}))
TARGET = Rule("target_untrusted", frozenset({"owner", "pisa_store", "plan"}))
CALENDAR = Rule("target_untrusted", frozenset({"owner", "pisa_store", "plan"}))

FIELD_RULES: Mapping[tuple[str, str], Rule] = {
    ("draft_email", "to"): RECIPIENT,
    ("edit_draft", "add_recipient"): RECIPIENT,
    ("move_event", "event"): TARGET,
    ("cancel_event", "event"): TARGET,
    ("create_event", "calendar"): CALENDAR,
    ("create_event", "replaces"): TARGET,
}
# the arguments of a draft that carry text a stranger could read: every link in it must be clean
TEXT_FIELDS: Mapping[str, tuple[str, ...]] = {
    "draft_email": ("text",),
    "draft_reply": ("text",),
    "edit_draft": ("text",),
}


def violation(tool: str, field: str, label: Label) -> Reason | None:
    """The reason a class C field refuses this label, or None (class S fields and unnamed ones: None)."""
    rule = FIELD_RULES.get((tool, field))
    if rule is not None and label.kind not in rule.accepts:
        return rule.reason
    return None


def links_in(text: str) -> list[str]:
    return list(quarantine.extract(text).get("link", ()))


# --- composed text ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Span:
    start: int  # code points, inclusive
    end: int  # exclusive
    label: Label


def compose_text(
    template: str, template_label: Label, slots: Mapping[str, tuple[str, Label]]
) -> tuple[str, list[Span]] | None:
    """`template` with its `{name}` marks filled from `slots` ((text, label) each), and which characters came
    from which label. None when the template names a slot that is not given, or is not a plain mark."""
    import string

    out = ""
    spans: list[Span] = []

    def add(piece: str, label: Label) -> None:
        nonlocal out
        if not piece:
            return
        start = len(out)
        out += piece
        if spans and spans[-1].label == label and spans[-1].end == start:
            spans[-1] = Span(spans[-1].start, len(out), label)
        else:
            spans.append(Span(start, len(out), label))

    try:
        parts = list(string.Formatter().parse(template))
    except ValueError:
        return None
    for literal, name, spec, conversion in parts:
        add(literal, template_label)
        if name is None:
            continue
        if not name.isidentifier() or spec or conversion or name not in slots:
            return None
        text, label = slots[name]
        add(text, label)
    return out, spans


@dataclass(frozen=True)
class CodeCall:
    """What a call of a plan carries, for the approval it may make: the plan, the tool, the label of each
    argument (the lowest of its leaves), the spans of a composed text argument, and whether the plan was
    influenced by a value that was not clean (it read one: `value(ref)`)."""

    plan_id: str
    tool: str
    args: Mapping[str, Label]
    spans: Mapping[str, tuple[Span, ...]]
    influenced: bool = False
