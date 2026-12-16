"""The phone's and Apple's map results a server kept in its conversations before 0051 (Apple's terms, DPLA
Attachment 6: no Apple Map Data, coordinates or points of interest, on the server): a one-off job, not SQL,
as it reads the places' names in the kept tool results (0051 cleared them from `places`).

Before 0051 a turn kept the full results of `map_search` and `place_details` whatever map answered, the
replies naming their places and the research findings about them. Migration 0051 cleared what `places` kept
of Apple's and the phone's; this job leaves each conversation's rows of then (written before 0051 was
applied) as the Google job (`google_legacy`) leaves Google's: such a result is its places' ids
(`KEPT_RESULT`), each of their names is its place's mark, and each value a reply restated from a result the
row still holds (`conversation_history.turn_values`) is the fact mark. The findings keep the ids and pisa's
own words, never a name, a position or the place's details; the cards a turn showed (`messages.shown`)
keep each such place's mark and no position (`conversation_history.keepable`). Read back, a mark with no
OpenStreetMap name or note of the owner's reads as pisa's neutral label (`places.unread_label`), never
Google's. Rows are rewritten, never deleted.

Only what was Apple's or the phone's is touched: a result is theirs when its own words say the map it came
from (`map_search`: "places found on apple's map", "on the phone's map"), and their places are those such a
result names, never one OpenStreetMap also knows (0051 kept its name and position). A `place_details` result
of then never said its map (0.1.17's and 0.1.18's: the card's lines, "Attributes (Google)" for Google's
only, its "Place id" line, in a block "from the map"): it is theirs when the place it is about is one such a
result named, in any conversation of then (its receipt too, after a first run), and is no Google or
OpenStreetMap place. A place with no provider's id is no sign of Apple's: his own typed places and Google
places whose id was retired are such places, and stay. The replies, the findings and the cards shown are
rewritten for those places only; OpenStreetMap's results, and Google's (the Google job's), stay. A details
result whose source none of this tells is left as it is and counted (`unclassified`, the doctor's
`UNCLASSIFIED_KEY`).

Idempotent, run at the worker's start after the Google job: a conversation is picked only while one of its
rows of then holds such a result that is not a receipt (its findings and cards are rewritten with it, in
the same transaction), so a second run finds none, and a server whose Google job already ran (0.1.18,
which records nothing of its own but rewrites what it picks) still picks these. While one is picked,
`pisa doctor` says so (`DOCTOR_KEY`)."""

import copy
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

import psycopg
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from pisa.domain.places import mark_place
from pisa.logging import get_logger
from pisa.services.conversation_history import KEPT_NONE as GOOGLE_KEPT
from pisa.services.conversation_history import (
    Values,
    _unnamer,
    _walk,
    keepable,
    keepable_findings,
    mask_values,
    turn_names,
    turn_values,
)
from pisa.services.google_legacy import _MARK, _UUID, _parts, _text, result_names

_log = get_logger("pisa.apple_legacy")
LEGACY_BEFORE = "0051_apple_off.sql"  # the rows written before it may hold the phone's and Apple's results
TOOLS = ("map_search", "place_details")
# what the model reads of such a result in a later turn (as Google's `KEPT_RESULT`)
KEPT_NONE = "{tool}: the phone's and Apple's map results aren't kept."
KEPT_RESULT = KEPT_NONE + " The places it gave, in order: {places}."
# map_search's own words for the map it read (0.1.17's `research_tools.MAP_NAMES`)
_FROM_APPLE = r"places found on (?:apple|Apple|the phone)'s map"
_FROM_APPLE_RX = re.compile(_FROM_APPLE)
DOCTOR_KEY = "apple_legacy_kept"
UNCLASSIFIED_KEY = "apple_legacy_unclassified"
_GOOGLE_ATTRIBUTES = "\nAttributes (Google): "  # 0.1.17's and 0.1.18's place_details, a Google place's only
_DETAILS_ID = re.compile(rf"^Place id: ({_UUID.pattern})$", re.MULTILINE)  # place_details' own last line

# The results of then whose own words say the phone's or Apple's map, and this job's receipts of them: the
# places they name are theirs.
_THEIRS = """
WITH parts AS (
    SELECT m.conversation_id, p FROM messages m
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(m.model_messages) = 'array' THEN m.model_messages ELSE '[]' END) msg
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(msg->'parts') = 'array' THEN msg->'parts' ELSE '[]' END) p
    WHERE m.created_at < %(before)s AND m.model_messages IS NOT NULL
)
SELECT r.p->>'content' FROM parts r
WHERE r.p->>'part_kind' = 'tool-return' AND r.p->>'tool_name' = ANY(%(tools)s)
AND NOT starts_with(coalesce(r.p->>'content', ''), replace(%(google)s, '{tool}', r.p->>'tool_name'))
AND (coalesce(r.p->>'content', '') ~ %(apple)s
     OR starts_with(coalesce(r.p->>'content', ''), replace(%(kept)s, '{tool}', r.p->>'tool_name')))
"""
# The conversations whose rows of then hold a map_search or place_details result, not a receipt, whose own
# words say it came from the phone's or Apple's map, or a place_details result about one of their places.
_PICK = """
WITH parts AS (
    SELECT m.conversation_id, p FROM messages m
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(m.model_messages) = 'array' THEN m.model_messages ELSE '[]' END) msg
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(msg->'parts') = 'array' THEN msg->'parts' ELSE '[]' END) p
    WHERE m.created_at < %(before)s AND m.model_messages IS NOT NULL
)
SELECT DISTINCT r.conversation_id FROM parts r
WHERE r.p->>'part_kind' = 'tool-return' AND r.p->>'tool_name' = ANY(%(tools)s)
AND NOT starts_with(coalesce(r.p->>'content', ''), replace(%(google)s, '{tool}', r.p->>'tool_name'))
AND NOT starts_with(coalesce(r.p->>'content', ''), replace(%(kept)s, '{tool}', r.p->>'tool_name'))
AND (coalesce(r.p->>'content', '') ~ %(apple)s
     OR (r.p->>'tool_name' = 'place_details'
         AND substring(coalesce(r.p->>'content', '') from 'Place id: ([0-9a-f-]{36})') = ANY(%(ids)s)))
"""
# The place_details results of then, not a receipt, that never said their map: each one's place and words.
_DETAILS = """
WITH parts AS (
    SELECT m.conversation_id, p FROM messages m
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(m.model_messages) = 'array' THEN m.model_messages ELSE '[]' END) msg
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(msg->'parts') = 'array' THEN msg->'parts' ELSE '[]' END) p
    WHERE m.created_at < %(before)s AND m.model_messages IS NOT NULL
)
SELECT r.conversation_id, substring(coalesce(r.p->>'content', '') from 'Place id: ([0-9a-f-]{36})'),
       r.p->>'content'
FROM parts r
WHERE r.p->>'part_kind' = 'tool-return' AND r.p->>'tool_name' = ANY(%(tools)s)
AND NOT starts_with(coalesce(r.p->>'content', ''), replace(%(google)s, '{tool}', r.p->>'tool_name'))
AND NOT starts_with(coalesce(r.p->>'content', ''), replace(%(kept)s, '{tool}', r.p->>'tool_name'))
AND r.p->>'tool_name' = 'place_details' AND NOT coalesce(r.p->>'content', '') ~ %(apple)s
"""
_KNOWN = (
    "SELECT id::text FROM places WHERE id::text = ANY(%s) "
    "AND (osm_id IS NOT NULL OR google_place_id IS NOT NULL)"
)
_APPLIED = "SELECT applied_at FROM schema_migrations WHERE name = %s"


def _params(before: datetime, ids: set[str] | None = None) -> dict[str, Any]:
    return {
        "before": before, "tools": list(TOOLS), "kept": KEPT_NONE, "google": GOOGLE_KEPT,
        "apple": _FROM_APPLE, "ids": sorted(ids or ()),
    }  # fmt: skip


def _named(texts: list[Any]) -> set[str]:
    return {pid for t in texts for pid in _UUID.findall(str(t or ""))}


async def _theirs(conn: AsyncConnection, before: datetime) -> set[str]:
    """The places a result of then from the phone's or Apple's map named (or its receipt), never one Google
    or OpenStreetMap knows: the places a details result of then may be classified by."""
    named = _named([r[0] for r in await (await conn.execute(_THEIRS.encode(), _params(before))).fetchall()])
    known = (
        {r[0] for r in await (await conn.execute(_KNOWN, (sorted(named),))).fetchall()} if named else set()
    )
    return named - known


def _theirs_sync(conn: psycopg.Connection, before: datetime) -> set[str]:
    named = _named([r[0] for r in conn.execute(_THEIRS.encode(), _params(before))])
    known = {r[0] for r in conn.execute(_KNOWN, (sorted(named),))} if named else set()
    return named - known


async def scrub(conn: AsyncConnection) -> int:
    """Rewrite the rows of then of each conversation that still holds the phone's or Apple's map results,
    each conversation in its own transaction (`conn` in autocommit). How many conversations were rewritten."""
    row = await (await conn.execute(_APPLIED, (LEGACY_BEFORE,))).fetchone()
    if row is None:
        return 0
    theirs = await _theirs(conn, row[0])
    params = _params(row[0], theirs)
    picked = {r[0] for r in await (await conn.execute(_PICK.encode(), params)).fetchall()}
    rewritten = 0
    for conversation_id in sorted(picked):
        async with conn.transaction():
            rewritten += await _conversation(conn, conversation_id, row[0], theirs)
    if picked:
        _log.info("apple_legacy_scrubbed", conversations=rewritten, picked=len(picked))
    return rewritten


def kept(conn: psycopg.Connection) -> int:
    """How many conversations still hold the phone's or Apple's map results (the doctor's `DOCTOR_KEY`)."""
    row = conn.execute(_APPLIED, (LEGACY_BEFORE,)).fetchone()
    if row is None:
        return 0
    params = _params(row[0], _theirs_sync(conn, row[0]))
    return len({r[0] for r in conn.execute(_PICK.encode(), params)})


def unclassified(conn: psycopg.Connection) -> int:
    """How many conversations of then hold a place_details result whose source can't be told (the doctor's
    `UNCLASSIFIED_KEY`): about a place no result of the phone's or Apple's map named, that neither Google nor
    OpenStreetMap knows, and with no Google attributes. Never rewritten: a place with no provider's id may be
    his own."""
    row = conn.execute(_APPLIED, (LEGACY_BEFORE,)).fetchone()
    if row is None:
        return 0
    theirs = _theirs_sync(conn, row[0])
    found = [
        (c, pid) for c, pid, text in conn.execute(_DETAILS.encode(), _params(row[0]))
        if pid and pid not in theirs and _GOOGLE_ATTRIBUTES not in str(text or "")
    ]  # fmt: skip
    ids = sorted({pid for _, pid in found})
    known = {r[0] for r in conn.execute(_KNOWN, (ids,))} if ids else set()
    return len({c for c, pid in found if pid not in known})


def _results(model: Any) -> list[dict[str, Any]]:
    """The model's map_search and place_details results that are not a receipt."""
    return [
        part
        for part in _parts(model)
        if part.get("part_kind") == "tool-return"
        and (tool := str(part.get("tool_name") or "")) in TOOLS
        and not _text(part.get("content")).startswith(
            (KEPT_NONE.format(tool=tool), GOOGLE_KEPT.format(tool=tool))
        )
    ]


async def _osm_known(conn: AsyncConnection, ids: set[str]) -> set[str]:
    """Of these place ids, those OpenStreetMap knows (0051 kept their names and positions: never Apple's)."""
    if not ids:
        return set()
    rows = await (
        await conn.execute(
            "SELECT id::text FROM places WHERE id::text = ANY(%s) AND osm_id IS NOT NULL", (sorted(ids),)
        )
    ).fetchall()
    return {r[0] for r in rows}


def _from_apple(part: dict[str, Any]) -> bool:
    """A result whose own words say it read the phone's or Apple's map."""
    return _FROM_APPLE_RX.search(_text(part.get("content"))) is not None


async def _conversation(
    conn: AsyncConnection, conversation_id: Any, before: datetime, theirs: set[str]
) -> int:
    messages = await (
        await conn.execute(
            "SELECT id, role, content, model_messages, shown FROM messages WHERE conversation_id = %s "
            "AND created_at < %s ORDER BY id FOR UPDATE",
            (conversation_id, before),
        )
    ).fetchall()
    findings = await (
        await conn.execute(
            "SELECT id, data FROM research_findings WHERE conversation_id = %s AND created_at < %s "
            "ORDER BY id FOR UPDATE",
            (conversation_id, before),
        )
    ).fetchall()
    # the places of the phone's and Apple's: those a result from their map names, never one OpenStreetMap
    # knows, and the place of a details result that is one of theirs (`theirs`); the findings and the cards
    # shown are rewritten for these only
    apple: set[str] = set()
    for _, _, _, model, _ in messages:
        for part in _results(model):
            if _from_apple(part):
                apple |= set(_UUID.findall(_text(part.get("content"))))
            elif part.get("tool_name") == "place_details":
                apple |= {pid for pid in _DETAILS_ID.findall(_text(part.get("content"))) if pid in theirs}
    apple -= await _osm_known(conn, apple)
    names: dict[str, str] = {}
    for _, _, _, model, shown in messages:
        for pid, name in result_names(model):
            names.setdefault(pid, name)
        for pid, name in turn_names({}, _frames(shown)).items():
            names.setdefault(pid, name)
    for _, data in findings:
        for item in [*(data.get("shown") or []), *(data.get("seen") or [])] if isinstance(data, dict) else []:
            if isinstance(item, dict) and item.get("place_id") and item.get("name"):
                names.setdefault(str(item["place_id"]), str(item["name"]))
    names = {pid: n for pid, n in names.items() if pid in apple and not n.startswith(_MARK)}
    unnamed = _unnamer(names, apple)
    changed = 0
    for message_id, role, content, model, shown in messages:
        values = await turn_values(conn, model, names, apple)  # only where its own results are still here
        kept_model = _keepable(model, apple, unnamed, values) if model else model
        kept_content = mask_values(unnamed(content), values) if role == "assistant" else content
        # a card's names as marks, and no position of such a place (`keepable`, as a turn keeps Google's)
        kept_shown = await keepable(conn, _frames(shown), names, apple) if shown else shown
        if kept_model != model or kept_content != content or kept_shown != shown:
            await conn.execute(
                "UPDATE messages SET content = %s, model_messages = %s, shown = %s WHERE id = %s",
                (
                    kept_content,
                    Jsonb(kept_model) if kept_model is not None else None,
                    Jsonb(kept_shown) if kept_shown is not None else None,
                    message_id,
                ),
            )
            changed = 1
    for finding_id, data in findings:
        found = await keepable_findings(conn, data, names, apple) if isinstance(data, dict) else data
        if found != data:
            await conn.execute(
                "UPDATE research_findings SET data = %s WHERE id = %s", (Jsonb(found), finding_id)
            )
            changed = 1
    return changed


def _frames(shown: Any) -> list[dict[str, Any]]:
    return [f for f in shown if isinstance(f, dict)] if isinstance(shown, list) else []


def _keepable(model: Any, apple: set[str], unnamed: Callable[[str], str], values: Values) -> Any:
    """The model messages with each result of the phone's or Apple's map its receipt, each of their places'
    names its mark, and the model's own text without the values those results gave."""
    out = copy.deepcopy(model)
    for part in _results(out):
        text = _text(part.get("content"))
        ids = [pid for pid in dict.fromkeys(_UUID.findall(text)) if pid in apple]
        if ids or _from_apple(part):
            tool = str(part["tool_name"])
            places = "; ".join(f"{i}. {mark_place(pid)}" for i, pid in enumerate(ids, start=1))
            part["content"] = (KEPT_RESULT.format(tool=tool, places=places) if ids
                               else KEPT_NONE.format(tool=tool))  # fmt: skip
    out = _walk(out, unnamed)
    for part in _parts(out):
        if part.get("part_kind") == "text" and isinstance(part.get("content"), str):
            part["content"] = mask_values(part["content"], values)
    return out
