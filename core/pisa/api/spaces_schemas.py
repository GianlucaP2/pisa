"""The spaces' REST shapes (`/v1/spaces`): a space, its blocks, the owner's ops, its history, the PDF manifest
and the data export (`family=spaces`)."""

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from pisa.domain import spaces as rules

BlockType = Literal[
    "text", "image", "link", "list", "fact", "section", "table", "stat", "chips", "divider", "diagram",
    "chart", "timeline", "checklist", "schedule", "events", "map", "places", "progress", "sources", "drawing",
]  # fmt: skip


class SpaceBlock(BaseModel):
    """One block: its stable id, its type, its optional group, and its type's own fields. Today's sheet blocks
    keep their fields (text, image, link, list, fact, section, table, stat, chips, divider, diagram, chart);
    the others:
    `checklist` {title?, items[{item_id, text, done, owner?, due?}]};
    `timeline` {items[{item_id, at, end?, label, detail?, lane?, depends_on?[item_id]}]};
    `schedule` {title?, items[{item_id, start, end?, title, place_id?, label?, label_by_owner, event_id?,
    hours?}]}, `hours` (open, closed, unknown) filled by code on read for an item with a place;
    `events` {title?, items[{tm_event_id, event?}]}, `event` Ticketmaster's content, fetched on read;
    `map` {pins[{place_id, n}], event_pins[{tm_event_id}], legs[{from, to, mode, minutes?, distance_m?,
    polyline?}], here}, a leg's minutes, metres and line filled by code on read (Google's Routes);
    `places` {place_ids[], map_block_id?}; `progress` {of: block_id, bind[now | location | agenda:<date>]}, a
    progress mark pisa puts over another block of the space (`of`, the one it follows: a timeline or a
    schedule, say) for the app to move on the phone, by what `bind` names: `now` the phone's clock against
    `of`'s times, `location` the phone's position against `of`'s places, `agenda:<date>` that day of his
    agenda; the server fills nothing in it and sends it as pisa wrote it, in every read of the space; an app
    that can't follow a `bind` shows the block `of` without the mark;
    `sources` {links[{url, title, attribution?}]}; `drawing` {drawing_id}. A place id is pisa's id of a Google
    place (`GET /v1/places/{id}/details`)."""

    model_config = ConfigDict(extra="allow")
    block_id: str = Field(min_length=1, max_length=40)
    type: BlockType
    group: str | None = Field(default=None, min_length=1, max_length=40)


class SpaceSummary(BaseModel):
    space_id: str
    title: str = Field(min_length=1, max_length=rules.TITLE_MAX)
    revision: int = Field(ge=0)
    ai_label: str = Field(description="the label every space carries: made by pisa, an AI (AI Act Art. 50)")
    created_at: AwareDatetime
    updated_at: AwareDatetime
    blocks: int = Field(ge=0, description="how many blocks it has")


class Spaces(BaseModel):
    spaces: list[SpaceSummary] = Field(description=f"last changed first, at most {rules.SPACES_LISTED}")


class Space(BaseModel):
    space_id: str
    title: str
    revision: int = Field(ge=0)
    ai_label: str
    created_at: AwareDatetime
    updated_at: AwareDatetime
    blocks: list[SpaceBlock] = Field(description="in the space's order")


class SpaceOp(BaseModel):
    """One op: `add` {after?, block} (after a block id, `start`, or absent for the end; the block without
    block_id: code gives it one), `update` {block_id, fields} (a field set to null goes; `group` moves it to a
    group), `move` {block_id, after}, `remove` {block_id}, `tick` {block_id, item_id, done} (a checklist's
    item)."""

    model_config = ConfigDict(extra="forbid")
    op: Literal["add", "update", "move", "remove", "tick"]
    after: str | None = None
    block: dict[str, Any] | None = None
    block_id: str | None = None
    fields: dict[str, Any] | None = None
    item_id: str | None = None
    done: bool | None = None


class SpaceOpsIn(BaseModel):
    base_revision: int = Field(ge=0, description="the revision the ops were made on; another is 409")
    ops: Annotated[list[SpaceOp], Field(min_length=1, max_length=rules.OPS_MAX)]


class SpaceChanged(BaseModel):
    space_id: str
    revision: int = Field(ge=0, description="the space's revision after the change")


class SpaceHistoryEntry(BaseModel):
    revision: int
    n: int = Field(description="the op's place in its change")
    actor: Literal["pisa", "owner"]
    turn_id: str | None = Field(description="pisa's turn (its ops are one undo group); null for the owner's")
    op: dict[str, Any]
    undone: bool
    undo: bool = Field(description="the op undid another")
    at: datetime


class SpaceHistory(BaseModel):
    items: list[SpaceHistoryEntry] = Field(description=f"newest first, at most {rules.HISTORY_MAX}")


class PdfBlock(BaseModel):
    """A block of the PDF manifest. `schedule` items {start, end?, title?, label?, link?}: a place is named
    only by his own label (`label_by_owner`), never by a Places name or address; its `link` is a Google Maps
    URL built from the place id; an item with a place has no title. `places` {links[]}; `checklist`,
    `timeline` and today's text blocks as they are. No image, review or map."""

    model_config = ConfigDict(extra="allow")
    type: Literal["schedule", "checklist", "timeline", "text", "section", "list", "table", "fact", "places"]


class PdfUnnamedStop(BaseModel):
    block_id: str = Field(description="the schedule block")
    item_id: str
    place_id: str = Field(description="pisa's id of the stop's Google place")
    start: str


class PdfNameStops(BaseModel):
    """Contract 2.16: the offer to name the stops that have no label of his. He types each label; the app
    writes them with `POST /v1/spaces/{id}/ops` (an `update` of the block's `items`, `label` and
    `label_by_owner`). A label that is Google's name of the place is not his and does not go in the PDF."""

    title: str
    stops: list[PdfUnnamedStop] = Field(min_length=1)


class SpacePdfManifest(BaseModel):
    space_id: str
    title: str
    revision: int
    ai_label: str
    blocks: list[PdfBlock]
    name_stops: PdfNameStops | None = Field(
        default=None, description="contract 2.16; absent when every stop is named, or to an older client"
    )


class SpaceExportedOp(SpaceHistoryEntry):
    inverse: list[dict[str, Any]] = Field(description="the ops that undo it (a removed block's content)")


class SpaceExported(Space):
    history: list[SpaceExportedOp] = Field(description="every op, newest first, each with its inverse")


class SpacesExport(BaseModel):
    """His spaces as data he can keep (signed from 2.15): `POST /v1/data/export {"family": "spaces"}`. Each
    space as stored (code's fills left out) with its history."""

    family: Literal["spaces"]
    generated_at: AwareDatetime
    spaces: list[SpaceExported]
