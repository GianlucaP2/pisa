"""The space tools: open a space (and show it), read it, change it by small ops. A space is the task's state
(a trip, a project, a week of meetings) that pisa composes freely from one block vocabulary; code checks the
contract and the facts, never the layout. open_space and read_space are offered on every turn, spoken or
typed (tier `voice`); change_space loads once one of them returned a space in the turn. No word of the
user's decides either.

A turn's changes are one undo group (its turn id). What pisa writes is grounded by code (`Grounding`): a place
this turn's tools found (Google's) or one the space has; a link this turn read; a label is his own only when
he said it. A turn that read his mail writes nothing in a space (a space keeps words and times, never mail
text). After other outside text this turn (a page, a search, events, a space's blocks pisa wrote) a change
only adds blocks, or changes the blocks this turn added, in a space his words or this turn's open_space
named: anything else waits for his yes (`space_ask_him`). `read_space` gives the space as stored, as a data
block (its words may come from pages pisa read): the legs' times and the hours code fills are on the phone,
never in a conversation."""

import json
import re
from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, Field
from pydantic_ai import Agent

from pisa.brain.present_tools import Focus, Presenter
from pisa.brain.profile_tools import ProfileTurn
from pisa.brain.registry import tool
from pisa.brain.untrusted import current, data_block
from pisa.domain import decisions
from pisa.domain.errors import PisaError
from pisa.domain.places import as_place_ids, as_the_card
from pisa.domain.spaces import as_event_ids
from pisa.domain.tool_output import RESULT, TEXT
from pisa.logging import get_logger
from pisa.ports.spaces import Grounding, SpacesData

_log = get_logger("pisa.brain.spaces")
MAIL_KINDS = frozenset({"email", "email-results"})  # what this turn read of his mail
SPACE_TEXT_MAX = 12000  # read_space's block, at most
# after outside text, a change that waits for his yes (model-read)
ASK_HIM = (
    "Not changed: space_ask_him: this turn read outside text, so a change to what was already in a "
    "space, or to a space he didn't name, waits for his yes. Ask him in words; adding blocks is fine."
)
# what the space tools answer the model
SAID = {
    "no_ref": "Not opened: give its title or its space_id.",
    "not_opened": "Not opened: {code}: {message}",
    "opened": "Space {title!r}: space_id {space_id}, revision {revision}.",
    "no_screen": " No screen in this turn.",
    "no_space": "No space: {code}: {message}",
    "mail": "Not changed: this turn read his mail, and a space never keeps mail text. Say it in words.",
    "ask_him": ASK_HIM,
    "stale": " The space is at revision {revision}: read_space and change it again.",
    "not_changed": "Not changed: {code}: {message}.{stale}",
    "new_ids": " New block ids: {ids}.",
    "labels": " {n} label(s) kept as pisa's, not his: his words this turn don't say them.",
    "changed": "Changed: space {space_id} is at revision {revision}.{notes}",
}


class SpaceOpIn(BaseModel):
    op: Literal["add", "update", "move", "remove", "tick"]
    after: str | None = Field(default=None, description="add, move: a block_id, or start; none: the end")
    block: dict[str, Any] | None = Field(default=None, description="add: the block (type and its fields)")
    block_id: str | None = None
    fields: dict[str, Any] | None = Field(
        default=None, description="update: the fields to set (null drops one)"
    )
    item_id: str | None = None
    done: bool | None = None


def describe(space: dict[str, Any]) -> str:
    """The space as plain lines: its id, revision and title, then each block as compact JSON."""
    head = f"space_id {space['space_id']}, revision {space['revision']}: {space['title']}"
    lines = [head] + [json.dumps(b, ensure_ascii=False, separators=(",", ":")) for b in space["blocks"]]
    text = "\n".join(lines)
    return text if len(text) <= SPACE_TEXT_MAX else text[:SPACE_TEXT_MAX] + "\n(cut)"


TITLE_NAMED_MIN = 3  # a shorter title is never named by his words


def named_in(title: str, words: str) -> bool:
    """His words name the space: its whole title, as a whole word or phrase, in any case; a title shorter
    than `TITLE_NAMED_MIN` never counts."""
    name = " ".join(title.split()).casefold()
    if len(name) < TITLE_NAMED_MIN:
        return False
    said = " ".join(words.split()).casefold()
    return re.search(rf"(?<!\w){re.escape(name)}(?!\w)", said) is not None


def add_space_tools(
    agent: Agent[None, str],
    spaces: SpacesData,
    screen: Callable[[], Presenter | None],
    turn: ProfileTurn,
    reads: Callable[[], list[tuple[str, str]]] = list,
    found: set[str] | None = None,
) -> None:
    """`reads`: this turn's (tool, result) so far, whose Google values pisa's words in a space never keep.
    `found`: the ids of the spaces open_space or read_space returned this turn (change_space loads then)."""
    found = found if found is not None else set()
    opened: set[str] = set()  # the spaces open_space returned this turn
    foreign: set[str] = set()  # the spaces read_space gave with blocks pisa wrote (outside text, maybe)
    added: dict[str, set[str]] = {}  # the blocks this turn's changes added, by space

    async def asks_him(space_id: str, ops: list[dict[str, Any]]) -> bool:
        """After outside text this turn (a read of his own blocks aside): does this change wait for his yes?
        Only adds, and changes to the blocks this turn added, in a space he (`named_in`) or open_space named,
        go on."""
        outside = set(current().outside_now())
        if not foreign:
            outside.discard("space")
        if not outside:
            return False
        mine = added.get(space_id, set())
        if any(o["op"] != "add" and o.get("block_id") not in mine for o in ops):
            return True
        if space_id in opened:
            return False
        try:
            title = str((await spaces.read(space_id, filled=False))["title"])
        except PisaError:
            return False  # not found: the change says so
        return not named_in(title, turn.words)

    def grounding(p: Presenter | None) -> Grounding:
        return Grounding(
            places={pid: f.get("provider") for pid, f in (p.facts() if p is not None else {}).items()},
            pages={s["url"] for s in (p.sources() if p is not None else []) if s.get("url")},
            words=turn.words,
            names=p.place_names() if p is not None else {},
            reads=reads(),
        )

    @tool(agent, "own_write", tier="voice", shows=True, output=RESULT)
    async def open_space(
        title: str = "", space_id: str = "", purpose: str = "", focus: Focus = "take"
    ) -> str:
        """Open a space of the user's on the phone, or make one: a lasting page for a task or topic (a trip,
        a project, a week of meetings) you compose with change_space. For a task that spans more than one
        answer, or when they ask.

        Args:
            title: opens the space so named, else makes it.
            space_id: an existing space's id, instead of title.
            purpose: one line in their language.
        """
        try:
            if space_id.strip():
                space = await spaces.read(space_id.strip(), filled=False)
            elif title.strip():  # pisa's title keeps a Google name as its mark, his as he said it
                g = grounding(screen())
                space = await spaces.find(title, g) or await spaces.create(title, turn.lang, grounding=g)
            else:
                return SAID["no_ref"]
        except PisaError as err:
            return SAID["not_opened"].format(code=err.code, message=err.message)
        sid, revision = str(space["space_id"]), int(space["revision"])
        found.add(sid)
        opened.add(sid)
        said = SAID["opened"].format(title=space["title"], space_id=sid, revision=revision)
        p = screen()
        if p is None:
            return said + SAID["no_screen"]
        with decisions.intending(purpose):
            ack = await p.show("open_space", "space", f"space:{sid}", purpose or str(space["title"]), focus,
                               ref={"space_id": sid, "revision": revision}, revision=revision)  # fmt: skip
        return f"{said} {ack.text()}"

    @tool(agent, "read", outside="space", tier="voice", origins=("chat",), output=TEXT)
    async def read_space(space_id: str) -> str:
        """A space as it is now (its blocks with their ids, his own changes): read it before changing it, and
        on a turn about its topic."""
        try:
            space = await spaces.read(space_id.strip(), filled=False)
        except PisaError as err:
            return SAID["no_space"].format(code=err.code, message=err.message)
        found.add(str(space["space_id"]))
        if space.get("pisa_blocks"):
            foreign.add(str(space["space_id"]))
        space = {k: v for k, v in space.items() if k != "pisa_blocks"}
        # a Google place's name is kept as its mark: the model reads its place id (place_details reads it);
        # an event's name, venue and price as its mark: the model reads its tm_event_id
        shown = as_event_ids(as_the_card(as_place_ids(space)))
        return data_block("space", describe(shown), what="the user's space, as stored").render()

    # loaded once a space is in the turn (`found`), else through the catalog
    @tool(agent, "own_write", origins=("chat",), output=RESULT)
    async def change_space(space_id: str, base_revision: int, ops: list[SpaceOpIn]) -> str:
        """Change a space by ops in order, all or none, on base_revision, the revision you read: add {after,
        block}, update {block_id, fields}, move {block_id, after}, remove {block_id}, tick {block_id, item_id,
        done}. Blocks: text, list, table, fact, section, stat, chips, divider, image, link, diagram, chart,
        timeline {items[{at, label, lane, depends_on}]}, checklist {items[{text, done, owner, due}]}, schedule
        {items[{start, end, title, place_id, label, label_by_owner}]}, events {items[{tm_event_id}]}, map
        {pins[{place_id, n}], legs[{from, to, mode}], here}, places {place_ids, map_block_id}, progress {of,
        bind}, sources {links}, drawing; any takes a group (24 blocks at most). Place ids: from this turn's
        map_search or place_details, or the space's. Code fills legs' times and hours."""
        if mail := sorted(set(current().outside_now()) & MAIL_KINDS):
            _log.info("space_change_refused", code="mail_read", kinds=len(mail))
            return SAID["mail"]
        raw = [o.model_dump(exclude_none=True) for o in ops]
        if await asks_him(space_id.strip(), raw):
            _log.info("space_change_refused", code="space_ask_him", ops=len(raw))
            return SAID["ask_him"]
        try:
            done = await spaces.change(
                space_id.strip(), base_revision, raw, actor="pisa", turn_id=turn.turn_id or None,
                grounding=grounding(screen()),
            )  # fmt: skip
        except PisaError as err:
            revision = err.extra.get("revision")
            stale = SAID["stale"].format(revision=revision) if revision is not None else ""
            return SAID["not_changed"].format(code=err.code, message=err.message, stale=stale)
        new = [o["block"]["block_id"] for o in done["ops"] if o["op"] == "add"]
        added.setdefault(space_id.strip(), set()).update(new)
        lost = done.get("downgraded") or 0
        notes = SAID["new_ids"].format(ids=", ".join(new)) if new else ""
        if lost:
            notes += SAID["labels"].format(n=lost)
        return SAID["changed"].format(space_id=space_id.strip(), revision=done["revision"], notes=notes)
