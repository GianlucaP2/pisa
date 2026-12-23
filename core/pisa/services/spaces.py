"""Spaces, stored and changed (migration 0052). A space is its title, its blocks in order and its revision;
every change is a new revision of one or more ops, each kept with its inverse (`space_ops`), so the history
reads back and an undo group (a turn's ops, or one change of the owner's) goes back at once.

A change names the revision it was made on: a stale one is refused (409 `space_conflict`, with the current
revision). Code checks the facts of what pisa writes (`Grounding`): a place is one this turn's tools found or
one the space has already, and a Google place (`space_place_unknown` otherwise); a link is a page this turn
read; a label is his own only when he said it. What code fills is filled on read, never stored: the legs'
minutes, metres and line, a schedule item's hours and the events' content (`SpaceFacts`, injected).

After every change `changed(space_id, revision)` tells the apps (`pisa.space.changed`). Logs carry ids, codes
and counts, never a block's words.
"""

import uuid
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from pisa.domain import spaces as rules
from pisa.domain.errors import PisaError
from pisa.domain.owner import Owner
from pisa.domain.places import FACT_MARK, ON_THE_CARD
from pisa.logging import get_logger
from pisa.ports.spaces import Grounding
from pisa.services import conversation_history as history
from pisa.services import space_routes
from pisa.services.places import GOOGLE_COORDS_TTL

_log = get_logger("pisa.spaces")

Hours = Literal["open", "closed", "unknown"]


class FillLegs(Protocol):
    """`services.space_routes.fill_legs`: each leg's minutes, metres and line from Google's Routes API."""

    async def __call__(
        self, legs: list[dict[str, Any]], coords: dict[str, tuple[float, float]], *, http: Any, key: str
    ) -> list[dict[str, Any]]: ...


class ItemHours(Protocol):
    """`domain.space_hours.item_hours`: open, closed or unknown at `start`, over Google's periods."""

    def __call__(self, periods: Any, start: datetime, tz: ZoneInfo) -> Hours: ...


class Hydrate(Protocol):
    """`services.events.hydrate`: Ticketmaster's content for these event ids, fetched again on open."""

    async def __call__(self, tm_event_ids: list[str]) -> list[dict[str, Any]]: ...


@dataclass
class SpaceFacts:
    """What code fills when a space is read, injected (the routes and events services). None: not filled
    (the fields stay absent; a schedule item's hours say unknown)."""

    fill_legs: FillLegs | None = None
    item_hours: ItemHours | None = None
    hydrate: Hydrate | None = None
    http: Any = None  # the client `fill_legs` calls Google with
    # the key the legs' calls carry (his or the operator's), None while Google isn't his routes provider
    key: Callable[[], Awaitable[str | None]] | None = None
    periods: Callable[[str], Awaitable[Any]] | None = None  # a place's Google opening periods (Details)
    places: Any = None  # the places service: a marked place's name read again (`conversation_history`)
    # one read's scope: within it a place's Details are read once (`PlacesService.one_read`)
    one_read: Callable[[], AbstractContextManager[Any]] | None = None
    # why a place's name can't be read now, known without a call: "review", "off" (details switched off,
    # or no provider set up for them) or "cap" (his monthly cap); None: a read would be tried
    names_off: Callable[[], Awaitable[str | None]] | None = None


# the label on every space (EU AI Act Art. 50)
AI_LABEL = {"it-IT": "Composto da pisa (IA)", "en-US": "Made by pisa (AI)"}
# contract 2.16: the offer on a space's PDF to name its stops that have no label of his
NAME_STOPS = {
    "it-IT": "Dai un nome alle tappe senza nome",
    "en-US": "Name your unnamed stops",
}
# a PDF slot whose place has no label of his: the link's query holds this word, so the place id alone picks
# the place (Google's terms: no Places name in a PDF)
PDF_QUERY_WORD = "place"


# what the app and the model read when a space refuses (message, action)
WORDS: dict[str, tuple[str, str]] = {
    "gone": ("There is no space with that id.", "Open the Spaces list again"),
    "conflict": (
        "The space changed since that revision.",
        "Read the space again and make the change on its current revision",
    ),
    "refused": ("", "Change the op and send it again"),
    "no_title": ("A space needs a title.", "Give it a few words"),
    "not_this_turn": (
        "{n} place id(s) were not found this turn and are not in the space.",
        "Use a place id from map_search or place_details this turn",
    ),
    "not_google": ("A space takes Google places only.", "Find the place on Google's map"),
    "link": ("A link must be a page read this turn.", "Leave the link out"),
    "nothing": ("There is nothing to undo in this space.", ""),
    "later": ("A later change makes this one impossible to undo.", ""),
    "name_unread": ("pisa couldn't check a place's name just now: nothing was changed.", "Try again shortly"),
    "names_off": (
        "pisa can't check the place names in this block: place details are off in Settings → Places, so "
        "nothing was changed.",
        "Switch place details on, or change a block with no place in it",
    ),
    "names_cap": (
        "pisa can't check the place names in this block: this month's maps cap is reached, so nothing was "
        "changed.",
        "Raise the monthly cap in Settings → Places, or change a block with no place in it",
    ),
    "names_review": (
        "This demo server reads no place names, so a block with places can't take new words: nothing was "
        "changed.",
        "Change a block with no place in it",
    ),
}
# why his words on a block with places can't be checked (`SpaceFacts.names_off`): the code and its words
_NAMES_OFF = {
    "off": ("place_provider_not_configured", "names_off"),
    "cap": ("places_cap_reached", "names_cap"),
    "review": ("connector_off", "names_review"),
}
# a block's fields that hold ids, times and choices, never his words: an op with only these needs no name
_NOT_WORDS = frozenset({
    "type", "block_id", "item_id", "group", "place_id", "place_ids", "from", "to", "mode", "start", "end",
    "at", "due", "tm_event_id", "event_id", "drawing_id", "map_block_id", "of", "bind", "depends_on", "url",
    "label_by_owner",
})  # fmt: skip


def _error(code: str, key: str, **values: Any) -> PisaError:
    message, action = WORDS[key]
    return PisaError(code, message.format(**values), action)  # type: ignore[arg-type]


def _uuid(space_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(space_id)
    except ValueError:
        raise _error("not_found", "gone") from None


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.")


def conflict(revision: int) -> PisaError:
    message, action = WORDS["conflict"]
    return PisaError("space_conflict", message, action, extra={"revision": revision})


def _refused(err: rules.SpaceError) -> PisaError:
    return PisaError(err.code, err.message, WORDS["refused"][1])  # type: ignore[arg-type]


def _group_key(row: dict[str, Any]) -> str:
    return f"turn:{row['turn_id']}" if row["turn_id"] else f"rev:{row['revision']}"


class SpaceService:
    def __init__(
        self, pool: AsyncConnectionPool[AsyncConnection], *, owner: Owner, clock: Callable[[], datetime],
        facts: SpaceFacts | None = None,
    ) -> None:  # fmt: skip
        self._pool, self._owner, self._clock = pool, owner, clock
        self.facts = facts or SpaceFacts()
        # the apps are told of every change (`pisa.space.changed`); set by the API process
        self.changed: Callable[[str, int], object] | None = None
        # a schedule changed: a calendar card still waiting for this space is voided (`CalendarBatch`)
        self.drafts_changed: Callable[[str], Awaitable[object]] | None = None

    # --- reads ----------------------------------------------------------------------------------------

    async def listed(self) -> list[dict[str, Any]]:
        """The spaces, last changed first: id, title, revision, when, the label and how many blocks."""
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "SELECT s.id::text AS space_id, s.title, s.revision, s.ai_label, s.created_at, s.updated_at, "
                "(SELECT count(*) FROM space_blocks b WHERE b.space_id = s.id)::int AS blocks "
                "FROM spaces s ORDER BY s.updated_at DESC LIMIT %s",
                (rules.SPACES_LISTED,),
            )
            rows = list(await cur.fetchall())
        with self._one_read():  # a place marked in a title is named again, once a place
            titles = self._shown(
                await history.named_again([r["title"] for r in rows], *self._naming(), self.facts.hydrate)
            )
        return [{**r, "title": t} for r, t in zip(rows, titles, strict=True)]

    async def find(self, title: str, grounding: Grounding | None = None) -> dict[str, Any] | None:
        """The space with this title (case and spaces aside), the latest changed; with `grounding`, pisa's
        title as it would keep it (`_title`)."""
        key = " ".join((await self._title(title, grounding)).split()).casefold()
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "SELECT id::text AS space_id, title, revision FROM spaces "
                "WHERE lower(regexp_replace(title, '\\s+', ' ', 'g')) = %s ORDER BY updated_at DESC LIMIT 1",
                (key,),
            )
            return await cur.fetchone()

    async def _head(self, conn: AsyncConnection, key: uuid.UUID, *, lock: bool = False) -> dict[str, Any]:
        cur = conn.cursor(row_factory=dict_row)
        query = "SELECT id::text AS space_id, title, revision, ai_label, created_at, updated_at FROM spaces "
        if lock:
            await cur.execute(query + "WHERE id = %s FOR UPDATE", (key,))
        else:
            await cur.execute(query + "WHERE id = %s", (key,))
        head = await cur.fetchone()
        if head is None:
            raise _error("not_found", "gone")
        return head

    async def _blocks(self, conn: AsyncConnection, key: uuid.UUID) -> list[rules.Block]:
        rows = await (
            await conn.execute(
                "SELECT block_id, grp, body FROM space_blocks WHERE space_id = %s ORDER BY position", (key,)
            )
        ).fetchall()
        return [rules.Block(str(r[0]), dict(r[2]), r[1]) for r in rows]

    async def stored(self, space_id: str) -> tuple[dict[str, Any], list[rules.Block]]:
        """The space as stored: its head and its blocks (nothing filled)."""
        key = _uuid(space_id)
        async with self._pool.connection() as conn:
            return await self._head(conn, key), await self._blocks(conn, key)

    async def read(self, space_id: str, *, filled: bool = True) -> dict[str, Any]:
        """The space as the app sees it: the stored blocks, with what code fills now (the legs, the hours,
        the events; not with `filled` False: pisa's own read, which also says which blocks pisa wrote,
        `pisa_blocks`). Nothing filled is kept."""
        head, blocks = await self.stored(space_id)
        wired = [b.wire() for b in blocks]
        if filled:
            with self._one_read():  # one Details call a place, one routes call a leg; nothing kept after
                await self._fill(wired)
                # a marked place (in a block or the title) is named again from a fresh read, as a kept
                # conversation is
                shown = await history.named_again(
                    {"title": head["title"], "blocks": wired}, *self._naming(), self.facts.hydrate
                )
            shown = self._shown(shown)
            return {**head, **shown}
        return {**head, "blocks": wired, "pisa_blocks": await self._pisa_wrote(head["space_id"], blocks)}

    async def _pisa_wrote(self, space_id: str, blocks: list[rules.Block]) -> list[str]:
        """Of these blocks, those pisa added or changed (his own are his words: never outside text)."""
        async with self._pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT DISTINCT coalesce(op->'block'->>'block_id', op->>'block_id') FROM space_ops "
                    "WHERE space_id = %s AND actor = 'pisa' AND op->>'op' IN ('add', 'update')",
                    (_uuid(space_id),),
                )
            ).fetchall()
        wrote = {str(r[0]) for r in rows}
        return [b.block_id for b in blocks if b.block_id in wrote]

    def _one_read(self) -> AbstractContextManager[Any]:
        return self.facts.one_read() if self.facts.one_read is not None else nullcontext()

    def _naming(self) -> tuple[Any, str]:
        return self.facts.places, self._owner.tag

    def _shown(self, value: Any) -> Any:
        """A Google value's fact mark as the card's words."""
        card = ON_THE_CARD.get(self._owner.tag, ON_THE_CARD["en-US"])
        return history.walk(value, lambda t: t.replace(FACT_MARK, card))

    # --- what code fills on read ----------------------------------------------------------------------

    async def _fill(self, blocks: list[dict[str, Any]]) -> None:
        facts = self.facts
        maps = [b for b in blocks if b["type"] == "map" and b.get("legs")]
        if maps and facts.fill_legs is not None and facts.key is not None:
            key = await facts.key()
            if not key:  # Google isn't his provider for routes: no call
                for b in maps:
                    b["legs"] = space_routes.provider_off(b["legs"])
            else:
                await self._fill_legs(maps, key)
        tz = self._owner.zone
        for b in blocks:
            if b["type"] == "schedule":
                for item in b["items"]:
                    if item.get("place_id"):
                        item["hours"] = await self._hours(str(item["place_id"]), item["start"], tz)
        events = [b for b in blocks if b["type"] == "events"]
        if events and facts.hydrate is not None:
            ids = [str(i["tm_event_id"]) for b in events for i in b["items"]]
            try:
                found = {str(e.get("tm_event_id")): e for e in await facts.hydrate(ids)}
            except Exception as err:
                _log.warning("space_events_failed", cause=type(err).__name__, events=len(ids))
                found = {}
            for b in events:
                b["items"] = [{**i, "event": found[i["tm_event_id"]]} if i["tm_event_id"] in found else i
                              for i in b["items"]]  # fmt: skip

    async def _hours(self, place_id: str, start: str, tz: ZoneInfo) -> Hours:
        facts = self.facts
        if facts.item_hours is None or facts.periods is None:
            return "unknown"
        at = datetime.fromisoformat(start)
        at = at if at.tzinfo is not None else at.replace(tzinfo=tz)
        try:
            periods = await facts.periods(place_id)
        except Exception as err:  # no hours read: unknown, never made up
            _log.warning("space_hours_failed", cause=type(err).__name__)
            return "unknown"
        return facts.item_hours(periods, at, tz) if periods else "unknown"

    async def _fill_legs(self, maps: list[dict[str, Any]], key: str) -> None:
        """The maps' legs from Google: a leg's end with no usable coordinates is read first (a Details call,
        in this read's memo; a pin on no leg never is); a leg asked twice (same from, to and mode) goes out
        once."""
        facts = self.facts
        assert facts.fill_legs is not None
        ids = {str(leg[k]) for b in maps for leg in b["legs"] for k in ("from", "to")}
        coords = await self.coords(ids)
        coords |= await self._read_coords(ids - set(coords))
        done: dict[tuple[str, str, str], dict[str, Any]] = {}
        for b in maps:
            new = list({_leg_key(leg): leg for leg in b["legs"] if _leg_key(leg) not in done}.values())
            if new:
                try:
                    filled = await facts.fill_legs(new, coords, http=facts.http, key=key)
                except Exception as err:  # a failed route leaves the leg's fields empty, never invented
                    _log.warning("space_legs_failed", cause=type(err).__name__, legs=len(new))
                    continue
                done |= {_leg_key(leg): f for leg, f in zip(new, filled, strict=True)}
            b["legs"] = [dict(done[k]) if (k := _leg_key(leg)) in done else leg for leg in b["legs"]]

    async def _read_coords(self, place_ids: set[str]) -> dict[str, tuple[float, float]]:
        """Google's coordinates of these places read again now (Details, under the cap), for the call only."""
        places = self.facts.places
        found: dict[str, tuple[float, float]] = {}
        if places is None:
            return found
        for pid in sorted(place_ids):
            try:
                read = await places.fresh(uuid.UUID(pid))
            except Exception as err:  # not read: the leg says it has no coordinates
                _log.warning("space_coords_failed", cause=type(err).__name__)
                continue
            if read is not None and read.get("lat") is not None and read.get("lon") is not None:
                found[pid] = (float(read["lat"]), float(read["lon"]))
        return found

    async def coords(self, place_ids: set[str]) -> dict[str, tuple[float, float]]:
        """The places' coordinates pisa may use: Google's, at most 30 days old (its terms), for a call
        only."""
        ids = [uuid.UUID(p) for p in place_ids]
        async with self._pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT id::text, lat, lon FROM places WHERE id = ANY(%s) AND lat IS NOT NULL "
                    "AND coords_source = 'google' AND coords_at >= %s",
                    (ids, self._clock() - GOOGLE_COORDS_TTL),
                )
            ).fetchall()
        return {str(r[0]): (float(r[1]), float(r[2])) for r in rows}

    # --- changes --------------------------------------------------------------------------------------

    async def _title(self, title: str, grounding: Grounding | None) -> str:
        """The title as kept: pisa's (`grounding` given) with each Google place's name this turn knew as its
        mark and each Google value as the fact mark, as its words in a block; a title he said this turn, or
        one he typed (no `grounding`), as written."""
        clean = " ".join(title.split())[: rules.TITLE_MAX]
        said = " ".join((grounding.words if grounding else "").split()).casefold()
        if grounding is None or not clean or clean.casefold() in said:
            return clean
        async with self._pool.connection() as conn:
            google = await history.google_places(conn, grounding.names)
            values = await history.reads_values(conn, grounding.reads, grounding.names)
        marked = history.mask_values(history.unnamed(clean, grounding.names, google), values)
        while len(marked) > rules.TITLE_MAX and " " in marked:  # a mark is never cut: the last word goes
            marked = marked.rsplit(" ", 1)[0]
        return marked if len(marked) <= rules.TITLE_MAX else clean

    async def create(self, title: str, lang: str, *, grounding: Grounding | None = None) -> dict[str, Any]:
        """A new, empty space (revision 0). pisa's title (`grounding`) keeps a Google name as its mark."""
        clean = await self._title(title, grounding)
        if not clean:
            raise _error("validation_failed", "no_title")
        now = self._clock()
        label = AI_LABEL.get(lang, AI_LABEL["en-US"])
        space_id = uuid.uuid4()
        async with self._pool.connection() as conn:
            await conn.execute(
                "INSERT INTO spaces (id, title, revision, ai_label, created_at, updated_at) "
                "VALUES (%s, %s, 0, %s, %s, %s)",
                (space_id, clean, label, now, now),
            )
        _log.info("space_created", space_id=str(space_id))
        return {"space_id": str(space_id), "title": clean, "revision": 0}

    async def change(
        self, space_id: str, base_revision: int, ops: list[dict[str, Any]], *, actor: rules.Actor,
        turn_id: str | None = None, grounding: Grounding | None = None, system: bool = False,
    ) -> dict[str, Any]:  # fmt: skip
        """Apply the ops as one new revision, on `base_revision` (409 `space_conflict` otherwise). pisa's
        changes are checked against `grounding`; the owner's name only Google places pisa holds, and his
        words keep the names of the space's Google places as their marks (an app echoing a filled block
        stores no Google name). `system`: pisa's own write-back outside a turn (no turn id): never an undo
        group. Returns the new revision and the ops as kept (their block ids)."""
        key = _uuid(space_id)
        now = self._clock()
        turn_id = None if system else (turn_id or (rules.new_id("t") if actor == "pisa" else None))
        if actor == "owner":
            ops = await self._his_marked(key, ops)
        async with self._pool.connection() as conn, conn.transaction():
            head = await self._head(conn, key, lock=True)
            if base_revision != head["revision"]:
                _log.info("space_conflict", space_id=space_id, actor=actor)
                raise conflict(head["revision"])
            blocks = await self._blocks(conn, key)
            downgraded = 0
            if actor == "pisa":
                g = grounding or Grounding()
                had = {lb for b in blocks for lb in rules.labels(b.body)}
                ops, downgraded = _his_labels(ops, had, g.words)
                # D-183: Google's place names in pisa's words are kept as their places' marks (his are his)
                google = await history.google_places(conn, g.names)
                values = await history.reads_values(conn, g.reads, g.names)
                ops = _marked(ops, g.names, google, values)
            try:
                applied = rules.apply(blocks, ops)
            except rules.SpaceError as err:
                _log.info("space_refused", space_id=space_id, actor=actor, code=err.code)
                raise _refused(err) from None
            await self._ground(conn, blocks, applied, actor, grounding)
            revision = head["revision"] + 1
            await self._write(conn, key, applied.blocks, revision, now)
            for n, (op, inverse) in enumerate(zip(applied.ops, applied.inverses, strict=True)):
                await conn.execute(
                    "INSERT INTO space_ops (space_id, revision, n, actor, turn_id, op, inverse, at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                    (key, revision, n, actor, turn_id or None, Jsonb(op), Jsonb(inverse), now),
                )
        _log.info("space_changed", space_id=space_id, actor=actor, ops=len(applied.ops), revision=revision)
        self._tell(space_id, revision)
        await self._drafts(space_id, blocks, applied.blocks)
        return {"space_id": space_id, "revision": revision, "ops": applied.ops, "downgraded": downgraded}

    async def _his_marked(self, key: uuid.UUID, ops: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """His ops with the names of the Google places they may echo, read fresh, as their marks; his labels
        (`label_by_owner`) stay as written. Only an add or an update with words of his reads, and only the
        places marked in the stored block it changes and those the update brings (an add: the places of its
        block); a tick, a move or a remove never does. Fails closed: a name that can't be read refuses his
        change (503 `try_again`, or why it won't be read: details off, the cap, review mode), never stores
        what may be it."""
        places = self.facts.places
        worded = [o for o in ops if o.get("op") in ("add", "update") and (_has_words(o) or _place_labels(o))]
        if places is None or not worded:
            return ops
        async with self._pool.connection() as conn:
            bodies = {b.block_id: b.body for b in await self._blocks(conn, key)}
            ids: set[str] = set()
            for op in worded:
                if op["op"] == "add" and isinstance(op.get("block"), dict):
                    ids |= rules.place_ids(op["block"]) | set(history.marked_ids(op["block"]))
                elif op["op"] == "update":  # the block's places, and those the update brings
                    body = bodies.get(str(op.get("block_id")), {})
                    raw = op.get("fields")
                    fields: dict[str, Any] = raw if isinstance(raw, dict) else {}
                    ids |= set(history.marked_ids(body)) | set(history.marked_ids(fields))
                    try:
                        ids |= rules.place_ids({**fields, "type": body.get("type")})
                    except (AttributeError, KeyError, TypeError):  # not the contract: refused when applied
                        pass
            google = await history.google_places(conn, ids)
        if not google:
            return ops
        names: dict[str, str] = {}
        with self._one_read():
            for pid in sorted(google):
                try:
                    read = await places.fresh(uuid.UUID(pid))
                except Exception as err:  # not read: fails closed below
                    _log.warning("space_name_failed", cause=type(err).__name__)
                    read = None
                if read is None or not read.get("name"):  # its name may be in his words: never stored so
                    why = await self.facts.names_off() if self.facts.names_off is not None else None
                    raise _error(*_NAMES_OFF.get(why or "", ("try_again", "name_unread")))
                names[pid] = str(read["name"])
        return _marked(_prefilled(ops, names), names, google, history.NO_VALUES)

    async def _ground(
        self, conn: AsyncConnection, before: list[rules.Block], applied: rules.Applied, actor: rules.Actor,
        grounding: Grounding | None,
    ) -> None:  # fmt: skip
        """The facts of the blocks the change wrote: its places and its links."""
        had_places = {p for b in before for p in rules.place_ids(b.body)}
        had_links = {u for b in before for u in rules.links(b.body)}
        changed = {o["block"]["block_id"] if o["op"] == "add" else o["block_id"] for o in applied.ops
                   if o["op"] in ("add", "update")}  # fmt: skip
        written = [b for b in applied.blocks if b.block_id in changed]
        new_places = {p for b in written for p in rules.place_ids(b.body)} - had_places
        if actor == "pisa":
            g = grounding or Grounding()
            unknown = {p for p in new_places if p not in g.places}
            if unknown:
                raise _error("space_place_unknown", "not_this_turn", n=len(unknown))
            other = {p for p in new_places if g.places[p] != "google"}
            if other:
                raise _error("space_place_unknown", "not_google")
            pages = {_host(u) for u in g.pages}
            outside = {u for b in written for u in rules.links(b.body)} - had_links
            if any(_host(u) not in pages for u in outside):
                raise _error("validation_failed", "link")
        if new_places:
            rows = await (
                await conn.execute(
                    "SELECT id::text FROM places WHERE id = ANY(%s) AND google_place_id IS NOT NULL",
                    ([uuid.UUID(p) for p in new_places],),
                )
            ).fetchall()
            if {p for p in new_places} - {str(r[0]) for r in rows}:
                raise _error("space_place_unknown", "not_google")

    async def _write(
        self, conn: AsyncConnection, key: uuid.UUID, blocks: list[rules.Block], revision: int, now: datetime
    ) -> None:
        await conn.execute("DELETE FROM space_blocks WHERE space_id = %s", (key,))
        for position, b in enumerate(blocks):
            await conn.execute(
                "INSERT INTO space_blocks (space_id, block_id, grp, position, body) "
                "VALUES (%s, %s, %s, %s, %s)",
                (key, b.block_id, b.group, position, Jsonb(b.body)),
            )
        await conn.execute(
            "UPDATE spaces SET revision = %s, updated_at = %s WHERE id = %s", (revision, now, key)
        )

    def _tell(self, space_id: str, revision: int) -> None:
        if self.changed is not None:
            try:
                self.changed(space_id, revision)
            except Exception as err:  # telling the apps never undoes the change
                _log.warning("space_changed_not_told", cause=type(err).__name__)

    async def _drafts(self, space_id: str, before: list[rules.Block], after: list[rules.Block]) -> None:
        """A change to the schedule's items (not a created event's id written in): the drafts changed."""
        if self.drafts_changed is None or _schedules(before) == _schedules(after):
            return
        try:
            await self.drafts_changed(space_id)
        except Exception as err:  # the change stands; a card left waiting is still checked by its digest
            _log.warning("space_drafts_not_told", cause=type(err).__name__)

    async def undo(self, space_id: str) -> dict[str, Any]:
        """Undo the latest group not undone yet (a turn's ops, or one change of the owner's): its inverses,
        last first, as a new revision of the owner's. 409 `undo_expired` when there is nothing to undo."""
        key = _uuid(space_id)
        now = self._clock()
        async with self._pool.connection() as conn, conn.transaction():
            head = await self._head(conn, key, lock=True)
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "SELECT revision, n, turn_id, inverse FROM space_ops WHERE space_id = %s AND NOT undone "
                "AND NOT undo AND NOT (actor = 'pisa' AND turn_id IS NULL) ORDER BY revision DESC, n DESC",
                (key,),
            )
            rows = list(await cur.fetchall())
            if not rows:
                raise _error("undo_expired", "nothing")
            group = _group_key(rows[0])
            taken = [r for r in rows if _group_key(r) == group]
            inverse = [op for r in taken for op in reversed(r["inverse"])]
            blocks = await self._blocks(conn, key)
            try:
                applied = rules.apply(blocks, inverse, restore=True)
            except rules.SpaceError as err:  # a later change of another group took what it names
                raise _error("undo_expired", "later") from err
            revision = head["revision"] + 1
            await self._write(conn, key, applied.blocks, revision, now)
            for r in taken:
                await conn.execute(
                    "UPDATE space_ops SET undone = true WHERE space_id = %s AND revision = %s AND n = %s",
                    (key, r["revision"], r["n"]),
                )
            for n, (op, back) in enumerate(zip(applied.ops, applied.inverses, strict=True)):
                await conn.execute(
                    "INSERT INTO space_ops (space_id, revision, n, actor, turn_id, op, inverse, undo, at) "
                    "VALUES (%s, %s, %s, 'owner', NULL, %s, %s, true, %s)",
                    (key, revision, n, Jsonb(op), Jsonb(back), now),
                )
        _log.info("space_undone", space_id=space_id, ops=len(applied.ops), revision=revision)
        self._tell(space_id, revision)
        await self._drafts(space_id, blocks, applied.blocks)
        return {"space_id": space_id, "revision": revision}

    async def event_reported(
        self, space_id: str, item_id: str, status: Literal["created", "failed"], event_id: str | None
    ) -> None:
        """The batched calendar approval's report for one event (`report(item_id, status, event_id)`, bound to
        its space): a created event's id goes into its schedule item, as pisa's op on the current revision (a
        system one: his next undo takes back his own last edit, not this); a failed one, or an item no longer
        there, changes nothing (the failure is said by the approval)."""
        if status != "created" or not event_id:
            return
        for _attempt in range(3):  # a change between the read and the write: read again
            head, blocks = await self.stored(space_id)
            block = next((b for b in blocks if b.body.get("type") == "schedule"
                          and any(i.get("item_id") == item_id for i in b.body["items"])), None)  # fmt: skip
            if block is None:
                _log.info("space_event_item_gone", space_id=space_id)
                return
            items = [
                {**i, "event_id": event_id} if i.get("item_id") == item_id else i for i in block.body["items"]
            ]
            try:
                update = {"op": "update", "block_id": block.block_id, "fields": {"items": items}}
                await self.change(space_id, head["revision"], [update], actor="pisa", system=True)
                return
            except PisaError as err:
                if err.code != "space_conflict":
                    raise

    async def history(self, space_id: str) -> list[dict[str, Any]]:
        """The ops, newest first: revision, who, the turn, the op and whether it was undone or undid."""
        key = _uuid(space_id)
        async with self._pool.connection() as conn:
            await self._head(conn, key)
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "SELECT revision, n, actor, turn_id, op, undone, undo, at FROM space_ops WHERE space_id = %s "
                "ORDER BY revision DESC, n LIMIT %s",
                (key, rules.HISTORY_MAX),
            )
            return list(await cur.fetchall())

    async def delete(self, space_id: str) -> None:
        """The space goes, with its blocks and its history."""
        key = _uuid(space_id)
        async with self._pool.connection() as conn:
            gone = await (
                await conn.execute("DELETE FROM spaces WHERE id = %s RETURNING id", (key,))
            ).fetchone()
        if gone is None:
            raise _error("not_found", "gone")
        _log.info("space_deleted", space_id=space_id)

    # --- out ------------------------------------------------------------------------------------------

    async def pdf_manifest(self, space_id: str, *, offer_names: bool = False) -> dict[str, Any]:
        """What the app typesets into a PDF: his words and times, and one Google Maps link a place, built from
        its place id. No Places name or address, no image, review or map (Google's terms): a place is named
        only by a label he typed or confirmed (`label_by_owner`). `offer_names` (contract 2.16): with stops at
        a place and no label of his, `name_stops` says which, for him to name in one ops change."""
        head, blocks = await self.stored(space_id)
        ids = {p for b in blocks for p in rules.place_ids(b.body)}
        google = await self._google_ids(ids)
        out: list[dict[str, Any]] = []
        unnamed: list[dict[str, Any]] = []
        for b in blocks:
            body = b.body
            kind = body["type"]
            if kind == "schedule":
                items = []
                for item in body["items"]:
                    # an item at a place: its title is pisa's and may hold the place's Google name, so only
                    # his label names it; an item at no place keeps its title
                    slot: dict[str, Any] = {"start": item["start"]}
                    if not item.get("place_id"):
                        slot["title"] = item["title"]
                    if item.get("end"):
                        slot["end"] = item["end"]
                    label = item.get("label") if item.get("label_by_owner") else None
                    if label:
                        slot["label"] = label
                    if (pid := item.get("place_id")) and pid in google:
                        slot["link"] = maps_link(google[pid], label)
                        if not label:
                            unnamed.append({"block_id": b.block_id, "item_id": item["item_id"],
                                            "place_id": pid, "start": item["start"]})  # fmt: skip
                    items.append(slot)
                out.append({"type": "schedule", "title": body.get("title"), "items": items})
            elif kind == "checklist":
                out.append({"type": "checklist", "title": body.get("title"), "items": [
                    {"text": i["text"], "done": i.get("done", False), "due": i.get("due")}
                    for i in body["items"]
                ]})  # fmt: skip
            elif kind == "timeline":
                out.append({"type": "timeline", "items": [
                    {k: i[k] for k in ("at", "end", "label", "detail", "lane") if i.get(k)}
                    for i in body["items"]
                ]})  # fmt: skip
            elif kind in ("text", "section", "list", "table", "fact"):
                out.append(dict(body))
            elif kind == "places":
                links = [maps_link(google[p], None) for p in body["place_ids"] if p in google]
                if links:
                    out.append({"type": "places", "links": links})
        out = [{k: v for k, v in b.items() if v is not None} for b in out]
        # a place pisa's words name (its mark) is his label for it, else the fixed word: never a Places name
        his = rules.his_labels([b.body for b in blocks])
        tag = self._owner.tag
        out = self._shown(history.walk(out, lambda t: rules.plain_names(t, his, tag)))
        title = self._shown(rules.plain_names(head["title"], his, tag))
        manifest = {"space_id": head["space_id"], "title": title, "revision": head["revision"],
                    "ai_label": head["ai_label"], "blocks": out}  # fmt: skip
        # offered only when naming can work: his label is checked against Google's name before it is kept
        off = self.facts.names_off
        if offer_names and unnamed and (off is None or await off() is None):
            manifest["name_stops"] = {"title": NAME_STOPS.get(tag, NAME_STOPS["en-US"]), "stops": unnamed}
        return manifest

    async def _google_ids(self, ids: set[str]) -> dict[str, str]:
        if not ids:
            return {}
        async with self._pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT id::text, google_place_id FROM places WHERE id = ANY(%s) "
                    "AND google_place_id IS NOT NULL",
                    ([uuid.UUID(p) for p in ids],),
                )
            ).fetchall()
        return {str(r[0]): str(r[1]) for r in rows}

    async def export(self) -> dict[str, Any]:
        """Every space as stored, for his data export (`family=spaces`): its blocks and its history."""
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute("SELECT id FROM spaces ORDER BY created_at, id")
            keys = [r["id"] for r in await cur.fetchall()]
        spaces = []
        for key in keys:
            head, blocks = await self.stored(str(key))
            # a place marked in the title: his label for it, else the fixed word (a file he keeps)
            his = rules.his_labels([b.body for b in blocks])
            title = rules.plain_names(head["title"], his, self._owner.tag)
            spaces.append({**head, "title": title, "blocks": [b.wire() for b in blocks],
                           "history": await self._every_op(key)})  # fmt: skip
        return {"spaces": spaces}

    async def _every_op(self, key: uuid.UUID) -> list[dict[str, Any]]:
        """Every op of the space, newest first, each with its inverse (a page of the history at a time), and
        none of what code fills on read (an op an older server kept may hold it)."""
        out: list[dict[str, Any]] = []
        last: tuple[int, int] | None = None
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            while True:
                await cur.execute(
                    "SELECT revision, n, actor, turn_id, op, inverse, undone, undo, at FROM space_ops "
                    "WHERE space_id = %s "
                    "AND (%s::int IS NULL OR revision < %s OR (revision = %s AND n > %s)) "
                    "ORDER BY revision DESC, n LIMIT %s",
                    (key, *(last[0] if last else None,) * 3, last[1] if last else None, rules.HISTORY_MAX),
                )
                rows = list(await cur.fetchall())
                out += [{**r, "op": rules.kept_op(r["op"]),
                         "inverse": [rules.kept_op(o) for o in r["inverse"]]} for r in rows]  # fmt: skip
                if len(rows) < rules.HISTORY_MAX:
                    return out
                last = (rows[-1]["revision"], rows[-1]["n"])


def _leg_key(leg: dict[str, Any]) -> tuple[str, str, str]:
    return str(leg.get("from")), str(leg.get("to")), str(leg.get("mode"))


def _schedules(blocks: list[rules.Block]) -> list[Any]:
    """The schedule blocks as a calendar card drafts them: everything but the created events' ids."""
    return [
        (
            b.block_id,
            {**b.body, "items": [{k: v for k, v in i.items() if k != "event_id"} for i in b.body["items"]]},
        )
        for b in blocks
        if b.body.get("type") == "schedule"
    ]


def _his_labels(ops: list[dict[str, Any]], had: set[str], words: str) -> tuple[list[dict[str, Any]], int]:
    """pisa's ops with `label_by_owner` kept only on a label he said this turn or one the space has as his:
    the ops, and how many labels lost it."""
    said = " ".join(words.split()).casefold()
    lost = 0

    def items(raw: Any) -> Any:
        nonlocal lost
        if not isinstance(raw, list):
            return raw
        out = []
        for item in raw:
            label = item.get("label") if isinstance(item, dict) else None
            if (
                isinstance(label, str)
                and item.get("label_by_owner")
                and label not in had
                and (" ".join(label.split()).casefold() not in said)
            ):
                item = {**item, "label_by_owner": False}
                lost += 1
            out.append(item)
        return out

    kept = []
    for op in ops:
        if (
            op.get("op") == "add"
            and isinstance(op.get("block"), dict)
            and op["block"].get("type") == "schedule"
        ):
            op = {**op, "block": {**op["block"], "items": items(op["block"].get("items"))}}
        elif op.get("op") == "update" and isinstance(op.get("fields"), dict) and "items" in op["fields"]:
            op = {**op, "fields": {**op["fields"], "items": items(op["fields"]["items"])}}
        kept.append(op)
    return kept, lost


def _items(op: dict[str, Any]) -> list[Any]:
    """The items an add's block or an update's fields carry."""
    body = op.get("block") if op.get("op") == "add" else op.get("fields")
    items = body.get("items") if isinstance(body, dict) else None
    return items if isinstance(items, list) else []


def _place_labels(op: dict[str, Any]) -> bool:
    """Does an add or an update carry a label he confirmed on an item at a place?"""
    return any(isinstance(i, dict) and i.get("label_by_owner") and i.get("place_id") for i in _items(op))


def _prefilled(ops: list[dict[str, Any]], names: dict[str, str]) -> list[dict[str, Any]]:
    """His ops with a label he confirmed that is his place's Google name as read now (the app pre-fills it)
    not his: a label is his only when he typed or changed it."""

    def norm(text: Any) -> str:
        return " ".join(str(text).split()).casefold()

    def item(value: Any) -> Any:
        if not (isinstance(value, dict) and value.get("label_by_owner") and value.get("place_id")):
            return value
        name = names.get(str(value["place_id"]))
        return (
            {**value, "label_by_owner": False} if name and norm(value.get("label")) == norm(name) else value
        )

    out = []
    for op in ops:
        key = "block" if op.get("op") == "add" else "fields"
        if _place_labels(op):
            op = {**op, key: {**op[key], "items": [item(i) for i in op[key]["items"]]}}
        out.append(op)
    return out


def _has_words(op: dict[str, Any]) -> bool:
    """Does an add or an update carry words of his (a field beyond ids, times and choices; his own label is
    kept as written)?"""

    def words(value: Any, key: str = "") -> bool:
        if key in _NOT_WORDS:
            return False
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, list):
            return any(words(v) for v in value)
        if isinstance(value, dict):
            his = bool(value.get("label_by_owner"))
            return any(words(v, k) for k, v in value.items() if not (his and k == "label"))
        return False

    return words(op.get("block") if op.get("op") == "add" else op.get("fields"))


def _marked(
    ops: list[dict[str, Any]], names: dict[str, str], google: set[str], values: history.Values
) -> list[dict[str, Any]]:
    """pisa's ops with each Google place's name in their words as its mark, each value this turn's Google
    results carried (address, phone, rating, review count, times) as the fact mark, and each event's name,
    venue and price its Ticketmaster results carried as its event mark; a label his words gave
    (`label_by_owner`) stays as written."""
    if not google and not values.literals and not values.hours and not values.events:
        return ops

    def masked(value: Any) -> Any:
        return history.walk(history.unnamed(value, names, google), lambda t: history.mask_values(t, values))

    def item(value: Any) -> Any:
        if isinstance(value, dict) and value.get("label_by_owner") and isinstance(value.get("label"), str):
            rest = masked({k: v for k, v in value.items() if k != "label"})
            return {**rest, "label": value["label"]}
        return masked(value)

    def body(value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        out = {k: masked(v) for k, v in value.items() if k != "items"}
        if "items" in value:
            items = value["items"]
            out["items"] = [item(i) for i in items] if isinstance(items, list) else items
        return out

    kept = []
    for op in ops:
        if op.get("op") == "add":
            op = {**op, "block": body(op.get("block"))}
        elif op.get("op") == "update":
            op = {**op, "fields": body(op.get("fields"))}
        kept.append(op)
    return kept


def maps_link(google_place_id: str, label: str | None) -> str:
    """A Google Maps link that opens the place by its id; the query is his own label, or a fixed word."""
    query = quote(label or PDF_QUERY_WORD, safe="")
    place = quote(google_place_id, safe="")
    return f"https://www.google.com/maps/search/?api=1&query={query}&query_place_id={place}"
