"""Spaces: one lasting surface a topic or a task, composed by pisa from one block vocabulary and changed by
small ops (add, update, move, remove, tick), each with its inverse. Pure rules, no I/O.

Code checks the contract and the facts, never the layout: which blocks, in which order and groups, is pisa's
choice. A block's facts are code's where code has them: a leg's minutes, metres and line, and a schedule
item's `hours`, are filled when the space is read (never stored, never the model's); a place is pisa's place
id of a Google place (`space_place_unknown` otherwise), and an event Ticketmaster's id alone. A space keeps
words and times: of a place only its id (Google's terms), never mail text.
"""

import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from pisa.domain.lexicon.dates import iso_day_or_none, iso_moment_or_none
from pisa.domain.places import MARKED_PLACE, mark_place, unread_label
from pisa.domain.views import BLOCK_KEYS, STRING_MAX

GROUP_BLOCKS_MAX = 24  # blocks a group (no group: one group of its own)
OPS_MAX = 24  # ops a change
ITEMS_MAX = 40  # items a checklist, schedule, timeline or events block
PLACES_MAX = 20  # a places strip's ids, a map's pins
LEGS_MAX = 12
LINKS_MAX = 12
DEPENDS_MAX = 8
TITLE_MAX = 120
SPACES_LISTED = 100
HISTORY_MAX = 200
Actor = Literal["pisa", "owner"]
OpName = Literal["add", "update", "move", "remove", "tick"]
OP_NAMES: tuple[OpName, ...] = ("add", "update", "move", "remove", "tick")
START = "start"  # `after` for the first place
# the fields code fills when a space is read: never stored, never taken from an op (an app echoing a filled
# block sends them back)
CODE_LEG_FIELDS = ("minutes", "distance_m", "polyline", "code")
CODE_ITEM_FIELDS = ("hours",)
CODE_EVENT_FIELDS = ("event",)
_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_TM_ID = r"^[A-Za-z0-9_-]{1,64}$"
_UUID = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
_BIND = re.compile(r"^(now|location|agenda:\d{4}-\d{2}-\d{2})$")

Short = Annotated[str, StringConstraints(min_length=1, max_length=TITLE_MAX)]
Id = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,40}$")]
PlaceId = Annotated[str, StringConstraints(pattern=_UUID)]
TmId = Annotated[str, StringConstraints(pattern=_TM_ID)]


class SpaceError(Exception):
    """A change code refuses: a closed `code` (`validation_failed`, `space_place_unknown`, `not_found`) and
    what was wrong, in words for the model or the app."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


def _iso(value: str | None) -> bool:
    return value is None or iso_moment_or_none(value) is not None or iso_day_or_none(value) is not None


class ChecklistItem(_Strict):
    item_id: Id | None = None
    text: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    done: bool = False
    owner: Annotated[str, StringConstraints(min_length=1, max_length=60)] | None = None
    due: Annotated[str, StringConstraints(min_length=10, max_length=40)] | None = None


class TimelineItem(_Strict):
    item_id: Id | None = None
    at: Annotated[str, StringConstraints(min_length=10, max_length=40)]
    end: Annotated[str, StringConstraints(min_length=10, max_length=40)] | None = None
    label: Annotated[str, StringConstraints(min_length=1, max_length=60)]
    detail: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None
    lane: Annotated[str, StringConstraints(min_length=1, max_length=40)] | None = None
    depends_on: Annotated[list[Id], Field(max_length=DEPENDS_MAX)] | None = None


class ScheduleItem(_Strict):
    item_id: Id | None = None
    start: Annotated[str, StringConstraints(min_length=10, max_length=40)]
    end: Annotated[str, StringConstraints(min_length=10, max_length=40)] | None = None
    title: Short
    place_id: PlaceId | None = None
    label: Short | None = None  # his own name for the place (a PDF names a place only by it)
    label_by_owner: bool = False  # he typed the label or confirmed it as his own
    event_id: Annotated[str, StringConstraints(min_length=1, max_length=1100)] | None = None


class EventItem(_Strict):
    tm_event_id: TmId


class Pin(_Strict):
    place_id: PlaceId
    n: Annotated[int, Field(ge=1, le=99)]


class EventPin(_Strict):
    tm_event_id: TmId


class Leg(_Strict):
    from_: PlaceId = Field(alias="from")
    to: PlaceId
    mode: Literal["walk", "transit", "drive", "bicycle"]


class SourceLink(_Strict):
    url: Annotated[str, StringConstraints(max_length=2000, pattern=r"^https://\S+$")]
    title: Short
    attribution: Short | None = None


class Checklist(_Strict):
    type: Literal["checklist"]
    title: Short | None = None
    items: Annotated[list[ChecklistItem], Field(min_length=1, max_length=ITEMS_MAX)]


class Timeline(_Strict):
    type: Literal["timeline"]
    items: Annotated[list[TimelineItem], Field(min_length=1, max_length=ITEMS_MAX)]


class Schedule(_Strict):
    type: Literal["schedule"]
    title: Short | None = None
    items: Annotated[list[ScheduleItem], Field(min_length=1, max_length=ITEMS_MAX)]


class Events(_Strict):
    type: Literal["events"]
    title: Short | None = None
    items: Annotated[list[EventItem], Field(min_length=1, max_length=ITEMS_MAX)]


class MapBlock(_Strict):
    type: Literal["map"]
    pins: Annotated[list[Pin], Field(max_length=PLACES_MAX)] = []
    event_pins: Annotated[list[EventPin], Field(max_length=PLACES_MAX)] = []
    legs: Annotated[list[Leg], Field(max_length=LEGS_MAX)] = []
    here: bool = False


class Places(_Strict):
    type: Literal["places"]
    place_ids: Annotated[list[PlaceId], Field(min_length=1, max_length=PLACES_MAX)]
    map_block_id: Id | None = None


class Progress(_Strict):
    type: Literal["progress"]
    of: Id
    bind: Annotated[list[str], Field(min_length=1, max_length=3)]


class Sources(_Strict):
    type: Literal["sources"]
    links: Annotated[list[SourceLink], Field(min_length=1, max_length=LINKS_MAX)]


class Drawing(_Strict):
    type: Literal["drawing"]
    drawing_id: Annotated[str, StringConstraints(pattern=_UUID)]


NEW_TYPES: dict[str, type[_Strict]] = {
    "checklist": Checklist, "timeline": Timeline, "schedule": Schedule, "events": Events, "map": MapBlock,
    "places": Places, "progress": Progress, "sources": Sources, "drawing": Drawing,
}  # fmt: skip
# today's sheet blocks, kept as they are (their keys: `domain.views.BLOCK_KEYS`); timeline is the new one
SHEET_TYPES = tuple(k for k in BLOCK_KEYS if k not in NEW_TYPES)
BLOCK_TYPES = (*SHEET_TYPES, *NEW_TYPES)
ITEM_BLOCKS = ("checklist", "timeline", "schedule")  # blocks whose items carry an item_id


@dataclass
class Block:
    """A block as stored: its stable id, its optional group and its body (its type and fields)."""

    block_id: str
    body: dict[str, Any]
    group: str | None = None

    def wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"block_id": self.block_id, **self.body}
        if self.group is not None:
            out["group"] = self.group
        return out


# the words of a tap on a space ("ask pisa about this"); the title is his or
# pisa's own, the label quarantined as a drawing's
ASK_WORDS = {"it-IT": "Sullo spazio «{title}»: {label}", "en-US": "On the space «{title}»: {label}"}


TAP_WORDS = ("title", "text", "label", "detail")  # an element's own words, as a tap's label names it
TAP_MARKS_MAX = 8


def ask_words(
    title: str, label: str, lang: str, his: dict[str, str], element: dict[str, Any] | None = None
) -> str:
    """His turn's words for a tap on a space: a place marked in its title is his label for it (`his`, see
    `his_labels`), else the fixed word. A tapped `element` (a block or an item) at a place or an event is
    named by its own words as kept and the marks of its places and events (`tap_label`), never by the app's
    label: that is what the app showed, Google's or Ticketmaster's words."""
    shown = plain_names(title, his, lang)
    clean = " ".join(shown.replace("«", " ").replace("»", " ").split())[:TITLE_MAX] or "-"
    named = tap_label(element) if element is not None else None
    return ASK_WORDS.get(lang, ASK_WORDS["en-US"]).format(title=clean, label=named or label)


def tap_label(element: dict[str, Any]) -> str | None:
    """A tapped block's or item's label, when it names a place or an event: its own words as kept (a Google
    or Ticketmaster name in them is a mark) and the marks of the places and events it names; None when it
    names neither."""
    places = sorted(place_ids(element)) if element.get("type") else []
    places = [str(element["place_id"])] if element.get("place_id") else places
    rows = [element, *(element.get("items") or [])] if element.get("type") == "events" else [element]
    events = [str(r["tm_event_id"]) for r in rows if isinstance(r, dict) and r.get("tm_event_id")]
    events += [str(p["tm_event_id"]) for p in element.get("event_pins") or [] if p.get("tm_event_id")]
    words = [str(element[k]) for k in TAP_WORDS if isinstance(element.get(k), str) and element[k].strip()]
    said = " ".join(words)
    if not places and not events and not MARKED_PLACE.search(said) and not MARKED_EVENT.search(said):
        return None
    marks = [m for m in [*map(mark_place, places), *map(mark_event, events)] if m not in said]
    return " ".join([*words, *marks[:TAP_MARKS_MAX]])


def his_labels(bodies: list[dict[str, Any]]) -> dict[str, str]:
    """His own labels for the places of these blocks (a schedule item's, `label_by_owner`), by place id."""
    items = [i for b in bodies if b.get("type") == "schedule" for i in b.get("items") or []]
    return {str(i["place_id"]): str(i["label"]) for i in items
            if i.get("place_id") and i.get("label_by_owner") and i.get("label")}  # fmt: skip


def plain_names(text: str, his: dict[str, str], lang: str) -> str:
    """Text with no Google or Ticketmaster name in it (a PDF, an export, a tap's words): each marked place
    as his label, else the fixed word (`unread_label`); each marked event as the fixed word."""
    word = unread_label(lang)
    return plain_events(MARKED_PLACE.sub(lambda m: his.get(m.group(1), word), text), lang)


# Where a Ticketmaster event's name, venue or price was written in what pisa keeps (a reply, a space's text):
# its id, marked, since Ticketmaster's content is for the session only. Read back it is named again from a
# fresh read (`services.events.hydrate`), else a fixed word; the model reads the id (`as_event_ids`).
EVENT_PARTS = ("name", "venue", "price")
MARKED_EVENT = re.compile("\u27e6event:([A-Za-z0-9_-]{1,64})(?::(venue|price))?\u27e7")
# an event pisa can't name (gone from Ticketmaster, or a file he keeps)
EVENT_WORDS = {
    "it-IT": {"name": "un evento", "venue": "il luogo dell'evento", "price": "il prezzo su Ticketmaster"},
    "en-US": {"name": "an event", "venue": "the event's venue", "price": "the price on Ticketmaster"},
}


def mark_event(tm_event_id: str, part: str = "name") -> str:
    return f"\u27e6event:{tm_event_id}{'' if part == 'name' else ':' + part}\u27e7"


def event_word(part: str | None, lang: str) -> str:
    return EVENT_WORDS.get(lang, EVENT_WORDS["en-US"])[part or "name"]


def plain_events(text: str, lang: str) -> str:
    """Text with each marked event as the fixed word."""
    return MARKED_EVENT.sub(lambda m: event_word(m.group(2), lang), text)


def as_event_ids(value: Any) -> Any:
    """`value` (text, or JSON of it) with each marked event as its id, for the model."""
    if isinstance(value, str):
        return MARKED_EVENT.sub(lambda m: f"event {m.group(1)}" + (f" ({m.group(2)})" if m.group(2) else ""),
                                value)  # fmt: skip
    if isinstance(value, list):
        return [as_event_ids(v) for v in value]
    if isinstance(value, dict):
        return {k: as_event_ids(v) for k, v in value.items()}
    return value


def new_id(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:10]}"


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    return []


def _sheet_block(body: dict[str, Any]) -> dict[str, Any]:
    kind = str(body["type"])
    extra = set(body) - BLOCK_KEYS[kind] - {"type"}
    if extra:
        raise SpaceError("validation_failed", f"{kind} takes only {sorted(BLOCK_KEYS[kind])}")
    if any(len(s) > STRING_MAX for s in _strings(body)):
        raise SpaceError("validation_failed", f"{kind}: a string over {STRING_MAX} characters")
    if kind in ("image", "link") and not str(body.get("url") or "").startswith("https://"):
        raise SpaceError("validation_failed", f"{kind}.url: an https link")
    return dict(body)


def _errors(err: ValidationError) -> str:
    first = err.errors()[0]
    where = ".".join(str(p) for p in first["loc"])
    return f"{where}: {first['msg']}"[:200]


def _without(rows: Any, drop: tuple[str, ...]) -> Any:
    if not isinstance(rows, list):
        return rows
    return [{k: v for k, v in r.items() if k not in drop} if isinstance(r, dict) else r for r in rows]


def code_free(kind: Any, fields: dict[str, Any]) -> dict[str, Any]:
    """A block's fields (a body, an update's fields) with none of what code fills on read: a map's legs'
    minutes, metres, line and code, a schedule item's hours, an events item's content."""
    out = dict(fields)
    if kind == "map" and "legs" in out:
        out["legs"] = _without(out["legs"], CODE_LEG_FIELDS)
    elif kind in ("schedule", "events") and "items" in out:
        out["items"] = _without(out["items"], CODE_ITEM_FIELDS if kind == "schedule" else CODE_EVENT_FIELDS)
    return out


def kept_op(op: dict[str, Any]) -> dict[str, Any]:
    """An op (or an inverse's) as the history gives it: none of what code fills on read, whatever the block
    (an op an older server kept may hold it)."""
    if op.get("op") == "add" and isinstance(op.get("block"), dict):
        return {**op, "block": code_free(op["block"].get("type"), op["block"])}
    if op.get("op") == "update" and isinstance(op.get("fields"), dict):
        return {**op, "fields": code_free("events", code_free("schedule", code_free("map", op["fields"])))}
    return op


def check_block(raw: dict[str, Any], make_id: Callable[[str], str] = new_id) -> dict[str, Any]:
    """The block's body as code keeps it: its type and fields checked; every item given an id (the model's
    when it gave one); what code fills on read (a leg's minutes, metres and line, an item's hours) dropped."""
    body = {k: v for k, v in raw.items() if k not in ("block_id", "group")}
    kind = body.get("type")
    if kind not in BLOCK_TYPES:
        raise SpaceError(
            "validation_failed", f"{str(kind)[:20]!r} is no block type: one of {list(BLOCK_TYPES)}"
        )
    if kind in SHEET_TYPES:
        return _sheet_block(body)
    body = code_free(kind, body)
    try:
        model = NEW_TYPES[str(kind)].model_validate(body)
    except ValidationError as err:
        raise SpaceError("validation_failed", f"{kind}: {_errors(err)}") from None
    out = model.model_dump(mode="json", by_alias=True, exclude_none=True)
    if kind in ITEM_BLOCKS:
        seen: set[str] = set()
        for item in out["items"]:
            item.setdefault("item_id", make_id("i"))
            if item["item_id"] in seen:
                raise SpaceError("validation_failed", f"{kind}: item ids are unique")
            seen.add(item["item_id"])
            for key in ("at", "end", "start", "due"):
                if not _iso(item.get(key)):
                    raise SpaceError("validation_failed", f"{kind}.{key}: an ISO date or date-time")
        if kind == "timeline":
            for item in out["items"]:
                if set(item.get("depends_on") or []) - seen:
                    raise SpaceError("validation_failed", "timeline.depends_on: names items of this timeline")
    if kind == "progress" and not all(_BIND.match(b) for b in out["bind"]):
        raise SpaceError("validation_failed", "progress.bind: now, location or agenda:YYYY-MM-DD")
    return out


def place_ids(body: dict[str, Any]) -> set[str]:
    """The place ids a block names (a schedule's items, a map's pins and legs, a places strip)."""
    kind = body.get("type")
    if kind == "schedule":
        return {str(i["place_id"]) for i in body.get("items") or [] if i.get("place_id")}
    if kind == "map":
        ids = {str(p["place_id"]) for p in body.get("pins") or []}
        return ids | {str(leg[k]) for leg in body.get("legs") or [] for k in ("from", "to")}
    if kind == "places":
        return {str(p) for p in body.get("place_ids") or []}
    return set()


def links(body: dict[str, Any]) -> set[str]:
    """The https links a block shows (an image's, a link's, its sources')."""
    if body.get("type") in ("image", "link"):
        return {str(body["url"])}
    if body.get("type") == "sources":
        return {str(link["url"]) for link in body.get("links") or []}
    return set()


def labels(body: dict[str, Any]) -> set[str]:
    """The labels a schedule says are his own."""
    if body.get("type") != "schedule":
        return set()
    return {str(i["label"]) for i in body.get("items") or [] if i.get("label") and i.get("label_by_owner")}


@dataclass
class Applied:
    """A change applied: the blocks after it, each op as stored (ids filled) and its inverse ops."""

    blocks: list[Block]
    ops: list[dict[str, Any]] = field(default_factory=list)
    inverses: list[list[dict[str, Any]]] = field(default_factory=list)


def _index(blocks: list[Block], block_id: str) -> int:
    for i, b in enumerate(blocks):
        if b.block_id == block_id:
            return i
    raise SpaceError("not_found", f"no block {block_id[:40]!r} in this space")


def _after_of(blocks: list[Block], i: int) -> str:
    return blocks[i - 1].block_id if i > 0 else START


def _insert_at(blocks: list[Block], after: str | None) -> int:
    if after is None:
        return len(blocks)
    if after == START:
        return 0
    return _index(blocks, after) + 1


def _group(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _ID.match(value):
        raise SpaceError("validation_failed", "group: 1 to 40 letters, digits, - or _")
    return value


def _limits(blocks: list[Block]) -> None:
    counts: dict[str | None, int] = {}
    for b in blocks:
        counts[b.group] = counts.get(b.group, 0) + 1
    if any(n > GROUP_BLOCKS_MAX for n in counts.values()):
        raise SpaceError("validation_failed", f"at most {GROUP_BLOCKS_MAX} blocks a group")
    ids = {b.block_id for b in blocks}
    for b in blocks:
        if b.body.get("type") == "progress" and b.body["of"] not in ids:
            raise SpaceError("validation_failed", "progress.of: a block of this space")
        if b.body.get("type") == "places" and b.body.get("map_block_id") not in (None, *ids):
            raise SpaceError("validation_failed", "places.map_block_id: a map block of this space")


def apply(
    blocks: list[Block], ops: list[dict[str, Any]], *, restore: bool = False,
    make_id: Callable[[str], str] = new_id,
) -> Applied:  # fmt: skip
    """Apply the ops in order (all or none: a refused op raises `SpaceError` and nothing is kept). `restore`:
    an undo's ops, whose `add` brings a block back under its own id."""
    if not ops:
        raise SpaceError("validation_failed", "a change has at least one op")
    if len(ops) > OPS_MAX:
        raise SpaceError("validation_failed", f"at most {OPS_MAX} ops a change")
    work = [Block(b.block_id, dict(b.body), b.group) for b in blocks]
    done = Applied(work)
    for op in ops:
        kept, inverse = _one(work, op, restore=restore, make_id=make_id)
        done.ops.append(kept)
        done.inverses.append(inverse)
    _limits(work)
    return done


def _one(
    blocks: list[Block], op: dict[str, Any], *, restore: bool, make_id: Callable[[str], str]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    name = op.get("op")
    if name == "add":
        raw = op.get("block")
        if not isinstance(raw, dict):
            raise SpaceError("validation_failed", "add: a block")
        block_id = str(raw.get("block_id") or "") if restore else ""
        if block_id and any(b.block_id == block_id for b in blocks):
            raise SpaceError("validation_failed", f"add: block {block_id!r} is there already")
        body = check_block(raw, make_id)
        taken = {b.block_id for b in blocks}
        while not block_id or (block_id in taken and not restore):
            block_id = make_id("b")
        block = Block(block_id, body, _group(raw.get("group")))
        at = _insert_at(blocks, op.get("after"))
        blocks.insert(at, block)
        kept = {"op": "add", "after": _after_of(blocks, at), "block": block.wire()}
        return kept, [{"op": "remove", "block_id": block.block_id}]
    block_id = str(op.get("block_id") or "")
    i = _index(blocks, block_id)
    old = blocks[i]
    before = _after_of(blocks, i)  # where it was: its inverse puts it back there
    if name == "remove":
        del blocks[i]
        return {"op": "remove", "block_id": block_id}, [{"op": "add", "after": before, "block": old.wire()}]
    if name == "move":
        after = op.get("after")
        if after == block_id:
            raise SpaceError("validation_failed", "move: after another block, or start")
        del blocks[i]
        at = _insert_at(blocks, after)
        blocks.insert(at, old)
        kept = {"op": "move", "block_id": block_id, "after": _after_of(blocks, at)}
        return kept, [{"op": "move", "block_id": block_id, "after": before}]
    if name == "update":
        fields = op.get("fields")
        if not isinstance(fields, dict) or not fields:
            raise SpaceError("validation_failed", "update: the fields to change")
        if "type" in fields and fields["type"] != old.body.get("type"):
            raise SpaceError(
                "validation_failed", "update: a block keeps its type (remove it and add another)"
            )
        if "block_id" in fields:
            raise SpaceError("validation_failed", "update: a block keeps its id")
        body = dict(old.body)
        for k, v in fields.items():
            if k == "group":
                continue
            if v is None:
                body.pop(k, None)
            else:
                body[k] = v
        group = _group(fields["group"]) if "group" in fields else old.group
        blocks[i] = Block(block_id, check_block(body, make_id), group)
        # what code fills is never kept in the history (an app echoing a filled block sends it back)
        kind = old.body.get("type")
        undo: dict[str, Any] = code_free(kind, {k: old.body.get(k) for k in fields if k != "group"})
        if "group" in fields:
            undo["group"] = old.group
        kept = {"op": "update", "block_id": block_id, "fields": code_free(kind, fields)}
        return kept, [{"op": "update", "block_id": block_id, "fields": undo}]
    if name == "tick":
        item_id, ticked = op.get("item_id"), op.get("done")
        if not isinstance(ticked, bool):
            raise SpaceError("validation_failed", "tick: done is true or false")
        if old.body.get("type") != "checklist":
            raise SpaceError("validation_failed", "tick: a checklist's item")
        items = [dict(it) for it in old.body["items"]]
        found = next((it for it in items if it["item_id"] == item_id), None)
        if found is None:
            raise SpaceError("not_found", f"no item {str(item_id)[:40]!r} in that checklist")
        was = bool(found.get("done"))
        found["done"] = ticked
        blocks[i] = Block(block_id, {**old.body, "items": items}, old.group)
        kept = {"op": "tick", "block_id": block_id, "item_id": item_id, "done": ticked}
        return kept, [{"op": "tick", "block_id": block_id, "item_id": item_id, "done": was}]
    raise SpaceError("validation_failed", f"op is one of {list(OP_NAMES)}")
