"""The approval card's provenance per field (contract 2.6, `ApprovalDetail.field_provenance`). Pure rules.

Every field of an approval's payload that the user decides on has one mark: where the value came from, as
Pisa's code knows it (never a client, never the model). The marks are written once, when the approval is
made, and are not in the digest: the signature binds the values the phone shows, and a value that must be
clean (a recipient, a link, an attachment, a target, a calendar) never becomes an approval when it is not.

Two paths write them. From code (`via = code`) the broker's labels (`pisa.domain.labels`); from the chat
(`via = chat`) what the turn knows: a value the turn's outside values hold and the user's words do not is
`outside` with its source, a value in their words is `owner`, a reply's recipients are `thread`, ids are
`records`, the rest is `pisa`.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pisa.domain import labels as lab

Origin = Literal["owner", "pisa", "records", "thread", "outside", "derived", "system"]
ORIGINS: tuple[Origin, ...] = ("owner", "pisa", "records", "thread", "outside", "derived", "system")
Via = Literal["chat", "code"]
Shape = Literal["plain", "items", "spans"]
LABEL_MAX = 80
# lowest first (`system` is left out of every comparison)
_ORDER: tuple[Origin, ...] = ("derived", "outside", "thread", "records", "pisa", "owner")
_OF_LABEL: dict[lab.Kind, Origin] = {
    "owner": "owner", "plan": "pisa", "pisa_store": "records", "same_thread": "thread",
    "untrusted": "outside", "derived_untrusted": "derived",
}  # fmt: skip

Mark = dict[str, Any]  # {"origin": Origin, "label": str | None}
Entry = dict[str, Any]  # a FieldProvenance: {"origin", "label", "items", "spans"}


@dataclass(frozen=True)
class Path:
    path: str  # a key of the contract payload; "body.summary" is the key `summary` of `body`
    shape: Shape
    cls: Literal["C", "S", "K"]  # must be clean, shown, set by code


_EVENT_CREATE = (
    Path("calendar_id", "plain", "C"),
    Path("body.summary", "plain", "S"),
    Path("body.start", "plain", "S"),
    Path("body.end", "plain", "S"),
    Path("body.location", "plain", "S"),
    Path("body.recurrence", "plain", "S"),
)
# the closed set of paths per approval kind, in the order they are written
PATHS: Mapping[str, tuple[Path, ...]] = {
    "email_send": (
        Path("to", "items", "C"),
        Path("cc", "items", "C"),
        Path("subject", "plain", "S"),
        Path("body", "spans", "S"),
        Path("attachments", "items", "C"),
    ),
    "calendar_create": _EVENT_CREATE,
    "calendar_move": (
        Path("calendar_id", "plain", "K"),
        Path("event_id", "plain", "C"),
        Path("start", "plain", "S"),
        Path("end", "plain", "S"),
        Path("notified", "items", "K"),
    ),
    "calendar_cancel": (
        Path("calendar_id", "plain", "K"),
        Path("event_id", "plain", "C"),
        Path("notified", "items", "K"),
    ),
    "setting_change": (Path("setting", "plain", "S"), Path("value", "plain", "S")),
    # a space's new events on one card: one mark per event, the lowest of its title's, times' and place's
    "calendar_create_batch": (Path("space_id", "plain", "K"), Path("drafts", "items", "S")),
}
# a class C path never holds one of these (a server that wrote one has a bug: the app shows the card as not
# approvable)
NOT_CLEAN: frozenset[Origin] = frozenset({"outside", "derived"})


def mark(origin: Origin, label: str | None = None) -> Mark:
    """A mark: a label only for `outside` and `derived`, at most `LABEL_MAX` characters."""
    shown = (label or lab.THE_PROGRAM)[:LABEL_MAX] if origin in NOT_CLEAN else None
    return {"origin": origin, "label": shown}


def of_label(label: lab.Label) -> Mark:
    return mark(_OF_LABEL[label.kind], label.src)


def lowest(marks: Sequence[Mark]) -> Mark:
    """The lowest of several marks (`system` ignored; none: `system`)."""
    real = [m for m in marks if m["origin"] != "system"]
    if not real:
        return mark("system")
    low = min(real, key=lambda m: _ORDER.index(m["origin"]))
    if low["origin"] not in NOT_CLEAN:
        return mark(low["origin"])
    sources = {m["label"] for m in real if m["origin"] in NOT_CLEAN}
    return mark(low["origin"], next(iter(sources)) if len(sources) == 1 else lab.THE_PROGRAM)


def plain(m: Mark) -> Entry:
    return {"origin": m["origin"], "label": m["label"], "items": None, "spans": None}


def of_items(marks: Sequence[Mark]) -> Entry:
    low = lowest(marks) if marks else mark("system")
    return {"origin": low["origin"], "label": low["label"], "items": list(marks), "spans": None}


def of_spans(text: str, spans: Sequence[lab.Span]) -> Entry:
    """A text with several origins: sorted spans that cover the whole text, none when it has one origin."""
    marks = [of_label(s.label) for s in spans]
    low = lowest(marks) if marks else mark("pisa")
    distinct = {(m["origin"], m["label"]) for m in marks}
    if len(distinct) <= 1:
        return plain(low)
    cover = [{"start": s.start, "end": s.end, **of_label(s.label)} for s in spans]
    if cover and (cover[0]["start"] != 0 or cover[-1]["end"] != len(text)):
        return plain(low)
    return {"origin": low["origin"], "label": low["label"], "items": None, "spans": cover}


# --- reading a payload by path ------------------------------------------------------------------------------


def lookup(payload: Mapping[str, Any], path: str) -> tuple[bool, Any]:
    """(present, value) of a path of the contract payload."""
    node: Any = payload
    for key in path.split("."):
        if not isinstance(node, Mapping) or key not in node:
            return False, None
        node = node[key]
    return True, node


Profile = Callable[[Path, Any], Entry]


def build(kind: str, payload: Mapping[str, Any], profile: Profile) -> dict[str, Entry]:
    """The `field_provenance` of one approval: an entry for every listed path that is present in the payload,
    and no other."""
    out: dict[str, Entry] = {}
    for path in PATHS.get(kind, ()):
        present, value = lookup(payload, path.path)
        if present and value is not None:
            out[path.path] = profile(path, value)
    return out


def outside_values(
    kind: str, payload: Mapping[str, Any], entries: Mapping[str, Entry]
) -> list[tuple[Any, str]]:
    """(what, source) of each value a field marked `outside` or `derived` carries (an address, a link, a
    phone number, an amount, a date), once each, in the order of the contract's paths: what the card's
    read-out names before the yes. A mark with spans or items speaks for its own part of the value only."""
    from pisa.domain import quarantine

    found: list[tuple[Any, str]] = []
    for path in PATHS.get(kind, ()):
        present, value = lookup(payload, path.path)
        entry = entries.get(path.path)
        if not present or value is None or entry is None:
            continue
        parts: list[tuple[str, Mark]] = []
        if entry.get("items") is not None:
            parts = [(str(v), m) for v, m in zip(value, entry["items"], strict=False)]
        elif entry.get("spans") is not None and isinstance(value, str):
            parts = [(value[s["start"] : s["end"]], s) for s in entry["spans"]]
        else:
            text = (
                str(value.get("dateTime") or value.get("date") or "")
                if isinstance(value, Mapping)
                else str(value)
            )
            parts = [(text, entry)]
        for text, m in parts:
            if m["origin"] not in NOT_CLEAN:
                continue
            carried = quarantine.carried(text)
            for what in quarantine.WHATS:
                if any(w == what for w, _ in carried) and (what, m["label"]) not in found:
                    found.append((what, m["label"]))
    return found


def after_outside(entries: Mapping[str, Entry], *, influenced: bool = False) -> bool:
    """Whether any origin is `outside` or `derived`, or the plan was influenced by a value that was not
    clean."""
    if influenced:
        return True
    for entry in entries.values():
        parts = [entry, *(entry.get("items") or ()), *(entry.get("spans") or ())]
        if any(p["origin"] in NOT_CLEAN for p in parts):
            return True
    return False


def problems(kind: str, payload: Mapping[str, Any], entries: Mapping[str, Entry]) -> list[str]:
    """What is wrong with a stored `field_provenance`: a path not listed or missing, an array whose items
    differ in length, spans that do not cover the text, a class C path with a not-clean origin, an origin that
    is not one of the seven. Empty when it is as the contract says."""
    found: list[str] = []
    listed = {p.path: p for p in PATHS.get(kind, ())}
    present = {p for p in listed if lookup(payload, p)[0] and lookup(payload, p)[1] is not None}
    if set(entries) != present:
        found.append(f"paths: {sorted(set(entries) ^ present)}")
    for path, entry in entries.items():
        rule = listed.get(path)
        if rule is None or entry.get("origin") not in ORIGINS:
            found.append(f"{path}: origin")
            continue
        if rule.cls == "C" and entry["origin"] in NOT_CLEAN:
            found.append(f"{path}: a not-clean origin on a field that must be clean")
        if (entry["origin"] in NOT_CLEAN) != (entry.get("label") is not None):
            found.append(f"{path}: label")
        value = lookup(payload, path)[1]
        items = entry.get("items")
        if rule.shape == "items" and (items is None or len(items) != len(value)):
            found.append(f"{path}: items")
        if rule.shape != "items" and items is not None:
            found.append(f"{path}: items on a plain field")
        spans = entry.get("spans")
        if spans is not None:
            if rule.shape != "spans" or not isinstance(value, str) or not _covers(spans, len(value)):
                found.append(f"{path}: spans")
    return found


def _covers(spans: Sequence[Mapping[str, Any]], size: int) -> bool:
    at = 0
    for s in spans:
        if s["start"] != at or s["end"] <= s["start"]:
            return False
        at = s["end"]
    return at == size


# --- the profiles -------------------------------------------------------------------------------------------

# the stub arguments each payload path is made from, by tool (code path)
CODE_ARGS: Mapping[tuple[str, str], tuple[str, ...]] = {
    ("calendar_create", "calendar_id"): ("calendar",),
    ("calendar_create", "body.summary"): ("title",),
    ("calendar_create", "body.start"): ("start",),
    ("calendar_create", "body.end"): ("end", "duration_min"),
    ("calendar_create", "body.location"): ("place",),
    ("calendar_create", "body.recurrence"): ("repeat", "until"),
    ("calendar_move", "event_id"): ("event",),
    ("calendar_move", "start"): ("start", "day"),
    ("calendar_cancel", "event_id"): ("event",),
}


def code_profile(kind: str, call: lab.CodeCall) -> Profile:
    """A plan's call: the label of the argument a path is made from; an id the call gave none for is
    `records`, what the call's code sets is `system`."""

    def profile(path: Path, value: Any) -> Entry:
        if path.cls == "K":
            return of_items([mark("system")] * len(value)) if path.shape == "items" else plain(mark("system"))
        names = CODE_ARGS.get((kind, path.path), ())
        given = [call.args[n] for n in names if n in call.args]
        if not given:
            if path.path in ("body.end", "end"):
                return plain(mark("system"))  # computed from a default length, or the length kept
            return plain(mark("records" if path.cls == "C" else "pisa"))
        return plain(of_label(lab.lowest(given)))

    return profile


def chat_profile(
    kind: str,
    *,
    known: Mapping[Any, str],
    words: Sequence[str],
    today: Any,
    reply: bool = False,
) -> Profile:
    """The chat's turn: a value in the user's words is `owner`; one of the turn's outside values that their
    words do not carry is `outside`, its source named; a reply's recipients are `thread`; ids are `records`;
    what the code sets is `system`; the rest is `pisa`. `known`: the turn's outside values, (what, value) to
    where each came from."""
    from pisa.domain import quarantine

    def text_mark(text: str) -> Mark:
        found = [
            source
            for what, value, source in quarantine.found_in(text, known, today)
            if not quarantine.in_words(what, value, words, today)
        ]
        if found:
            return mark("outside", plain_source(found[0]))
        return mark("owner" if lab.owner_carries(text, words, today) else "pisa")

    def profile(path: Path, value: Any) -> Entry:
        if path.cls == "K":
            return of_items([mark("system")] * len(value)) if path.shape == "items" else plain(mark("system"))
        if path.path in ("event_id", "calendar_id", "attachments"):
            return (
                of_items([mark("records")] * len(value)) if path.shape == "items" else plain(mark("records"))
            )
        if path.path == "drafts":  # a batch's events
            return of_items([lowest([text_mark(t) for t in _event_texts(v)]) for v in value])
        if path.shape == "items":  # a recipient list
            return of_items(
                [
                    mark("thread")
                    if reply
                    else mark("owner" if lab.owner_carries(str(v), words, today) else "records")
                    for v in value
                ]
            )
        if isinstance(value, Mapping):
            return plain(text_mark(str(value.get("dateTime") or value.get("date") or "")))
        if isinstance(value, str):
            return plain(text_mark(value))
        return plain(mark("pisa"))

    return profile


def _event_texts(draft: Any) -> list[str]:
    """A batch's event, as the texts its mark is made from: its title, start, end and place."""
    body = draft.get("body") if isinstance(draft, Mapping) else None
    if not isinstance(body, Mapping):
        return []
    texts = [str(body.get("summary") or ""), str(body.get("location") or "")]
    texts += [str((body.get(k) or {}).get("dateTime") or "") for k in ("start", "end")]
    return [t for t in texts if t]


def plain_source(label: str) -> str:
    """The source a stored label names ("from the email of Marco Rossi" -> "Marco Rossi"): a plain name or a
    host, never more."""
    from pisa.domain import quarantine

    return quarantine.plain_of(label)


def draft_entries(
    call: lab.CodeCall,
    payload: Mapping[str, Any],
    *,
    reply: bool,
    previous: Mapping[str, Entry] | None = None,
    before: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, Entry]:
    """The marks of a draft a plan's call made or edited: each recipient keeps the mark it had (`previous`,
    aligned with `before`'s lists of the draft as it was) and a new one takes the label of the argument that
    gave it (a reply's are the thread's); the subject and the attachments likewise; the body takes the label,
    and the spans, of the call's `text` when it gave one."""
    previous = previous or {}
    before = before or {}

    def kept(path: str, value: str) -> Mark | None:
        old = previous.get(path)
        listed = list(before.get(path, ()))
        if old and old.get("items") and value in listed and len(old["items"]) == len(listed):
            return old["items"][listed.index(value)]
        return None

    def new_recipient(path: str) -> Mark:
        if reply:
            return mark("thread")
        arg = "add_recipient" if call.tool == "edit_draft" else "to"
        given = call.args.get(arg)
        return of_label(given) if given is not None else mark("records")

    def profile(path: Path, value: Any) -> Entry:
        if path.path in ("to", "cc"):
            return of_items([kept(path.path, v) or new_recipient(path.path) for v in value])
        if path.path == "attachments":
            return of_items([mark("records")] * len(value))
        if path.path == "subject":
            given = call.args.get("subject")
            if given is not None:
                return plain(of_label(given))
            return (
                previous["subject"] if "subject" in previous else plain(mark("thread" if reply else "pisa"))
            )
        if "text" in call.args:
            spans = call.spans.get("text")
            if spans and sum(s.end - s.start for s in spans) == len(value):
                return of_spans(value, spans)
            return plain(of_label(call.args["text"]))
        return previous["body"] if "body" in previous else plain(mark("pisa"))

    return build("email_send", payload, profile)
