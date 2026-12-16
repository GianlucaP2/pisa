"""The Google content a 0.1.17 server kept in its conversations (D-183, E1's S1): a one-off job, not SQL, as
it reads the places' names in the kept tool results (migration 0048 cleared them from `places`).

Before 0.1.18 a turn kept Google's full tool results (`messages.model_messages`), replies naming Google's
places (`messages.content`) and research findings with Google's reviews and ratings (`research_findings`).
This job leaves each such conversation's rows of then (written before 0048 was applied) as a 0.1.18 turn
keeps them (`conversation_history.keepable_model`, `keepable_findings`): a Google tool result is its places'
ids (`KEPT_RESULT`), each Google name is its place's mark, and Google's reviews and ratings go. The rows are
rewritten, never deleted: their ids, the user's words and pisa's own stay. A conversation with no Google
place is not written. `place_insights` built on Google's content: migration 0050 deletes them.

Idempotent, run at the worker's start (as `change_backfill`): a conversation is picked only while one of its
rows of then still holds a Google tool result that is not the receipt, or findings with Google's facts, so
a second run finds none. The names of Google's places come from the conversation's own tool results (the
formats 0.1.17's tools wrote) and findings: a reply naming a place only another conversation found keeps it,
and a value a reply restated (a rating, an hour, an address) is masked only where the row still holds the
tool result it came from (`conversation_history.turn_values`), else it stays."""

import copy
import json
import re
from datetime import datetime
from typing import Any

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from pisa.domain.places import mark_place
from pisa.logging import get_logger
from pisa.services.conversation_history import (
    GOOGLE_TOOLS,
    KEPT_NONE,
    KEPT_RESULT,
    _unnamer,
    google_places,
    keepable_findings,
    keepable_model,
    mask_values,
    turn_values,
)

_log = get_logger("pisa.google_legacy")
LEGACY_BEFORE = "0048_places_google_retention.sql"  # the rows written before it are 0.1.17's
_ID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_UUID = re.compile(_ID)
# where 0.1.17's tools wrote a place's name beside its id (`brain/research_tools.py`, `brain/place_tools.py`)
_LISTED = re.compile(
    rf"^\d+\. (?P<name>[^\n]+?)(?:, [^\n]*)? \(id (?P<id>{_ID})\)$", re.MULTILINE
)  # map_search
_TIMED = re.compile(rf"^(?P<name>[^\n:]+): [^\n]* \(id (?P<id>{_ID})\)$", re.MULTILINE)  # walk_times
_DETAILS_NAME = re.compile(r"^Name: (?P<name>[^\n]+)$", re.MULTILINE)  # place_details
_DETAILS_ID = re.compile(rf"^Place id: (?P<id>{_ID})$", re.MULTILINE)
_OPEN_AT = re.compile(r"^(?P<name>[^\n]+?)(?: is (?:open|closed) on |: its hours are unknown)", re.MULTILINE)
_MARK = mark_place("")[:-1]  # "⟦place:": a name already marked

# The conversations whose rows of then hold a Google tool's result that is not the receipt, about a Google
# place (its id in the result, or in the call's arguments).
_PICK_MESSAGES = """
WITH parts AS (
    SELECT m.id, m.conversation_id, p FROM messages m
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(m.model_messages) = 'array' THEN m.model_messages ELSE '[]' END) msg
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(msg->'parts') = 'array' THEN msg->'parts' ELSE '[]' END) p
    WHERE m.created_at < %(before)s AND m.model_messages IS NOT NULL
)
SELECT r.conversation_id FROM parts r
WHERE r.p->>'part_kind' = 'tool-return' AND r.p->>'tool_name' = ANY(%(tools)s)
AND NOT starts_with(coalesce(r.p->>'content', ''), replace(%(kept)s, '{tool}', r.p->>'tool_name'))
AND EXISTS (
    SELECT 1 FROM regexp_matches(
        coalesce(r.p->>'content', '') || ' ' || coalesce((
            SELECT string_agg((c.p->'args')::text, ' ') FROM parts c WHERE c.id = r.id
            AND c.p->>'part_kind' = 'tool-call' AND c.p->>'tool_call_id' = r.p->>'tool_call_id'), ''),
        %(id)s, 'g') u
    JOIN places g ON g.id = u[1]::uuid WHERE g.google_place_id IS NOT NULL)
"""
# The conversations whose findings of then keep a Google place's review, facts or unmarked name.
_PICK_FINDINGS = """
SELECT f.conversation_id FROM research_findings f WHERE f.created_at < %(before)s AND (
    EXISTS (SELECT 1 FROM jsonb_object_keys(
        CASE WHEN jsonb_typeof(f.data->'reviews') = 'object' THEN f.data->'reviews' ELSE '{}' END) k
        JOIN places g ON g.id::text = k WHERE g.google_place_id IS NOT NULL)
    OR EXISTS (SELECT 1 FROM jsonb_array_elements(
        CASE WHEN jsonb_typeof(f.data->'shown') = 'array' THEN f.data->'shown' ELSE '[]' END) r
        JOIN places g ON g.id::text = r->>'place_id' WHERE g.google_place_id IS NOT NULL
        AND (NOT starts_with(coalesce(r->>'name', %(mark)s), %(mark)s)
             OR r ?| array['rating', 'open', 'price', 'lat', 'lon']))
    OR EXISTS (SELECT 1 FROM jsonb_array_elements(
        CASE WHEN jsonb_typeof(f.data->'seen') = 'array' THEN f.data->'seen' ELSE '[]' END) r
        JOIN places g ON g.id::text = r->>'place_id' WHERE g.google_place_id IS NOT NULL
        AND (NOT starts_with(coalesce(r->>'name', %(mark)s), %(mark)s)
             OR coalesce(r->>'rating', r->>'rating_count', r->>'open_now', r->>'price_level') IS NOT NULL))
)
"""


async def scrub(conn: AsyncConnection) -> int:
    """Rewrite the rows of then of each conversation that still holds Google's content, each conversation in
    its own transaction (`conn` in autocommit). How many conversations were rewritten."""
    row = await (
        await conn.execute("SELECT applied_at FROM schema_migrations WHERE name = %s", (LEGACY_BEFORE,))
    ).fetchone()
    if row is None:
        return 0
    params = {"before": row[0], "tools": sorted(GOOGLE_TOOLS), "kept": KEPT_NONE, "mark": _MARK, "id": _ID}
    picked = {
        r[0]
        for query in (_PICK_MESSAGES, _PICK_FINDINGS)
        for r in await (await conn.execute(query.encode(), params)).fetchall()
    }
    rewritten = 0
    for conversation_id in sorted(picked):
        async with conn.transaction():
            rewritten += await _conversation(conn, conversation_id, row[0])
    if picked:
        _log.info("google_legacy_scrubbed", conversations=rewritten, picked=len(picked))
    return rewritten


async def _conversation(conn: AsyncConnection, conversation_id: Any, before: datetime) -> int:
    messages = await (
        await conn.execute(
            "SELECT id, role, content, model_messages FROM messages WHERE conversation_id = %s "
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
    names: dict[str, str] = {}
    for _, _, _, model in messages:
        for pid, name in result_names(model):
            names.setdefault(pid, name)
    for _, data in findings:
        for item in [*(data.get("shown") or []), *(data.get("seen") or [])] if isinstance(data, dict) else []:
            if isinstance(item, dict) and item.get("place_id") and item.get("name"):
                names.setdefault(str(item["place_id"]), str(item["name"]))
    names = {pid: n for pid, n in names.items() if not n.startswith(_MARK)}
    unnamed = _unnamer(names, await google_places(conn, names))
    changed = 0
    for message_id, role, content, model in messages:
        values = await turn_values(conn, model, names)  # only where its own tool results are still here
        kept_model = (
            await _receipts(conn, await keepable_model(conn, model, names, values)) if model else model
        )
        kept_content = mask_values(unnamed(content), values) if role == "assistant" else content
        if kept_model != model or kept_content != content:
            await conn.execute(
                "UPDATE messages SET content = %s, model_messages = %s WHERE id = %s",
                (kept_content, Jsonb(kept_model) if kept_model is not None else None, message_id),
            )
            changed = 1
    for finding_id, data in findings:
        kept = await keepable_findings(conn, data, names) if isinstance(data, dict) else data
        if kept != data:
            await conn.execute(
                "UPDATE research_findings SET data = %s WHERE id = %s", (Jsonb(kept), finding_id)
            )
            changed = 1
    return changed


def _parts(model: Any) -> list[dict[str, Any]]:
    return [
        part
        for message in (model if isinstance(model, list) else [])
        if isinstance(message, dict)
        for part in message.get("parts") or []
        if isinstance(part, dict)
    ]


def _text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)


def _calls(model: Any) -> dict[str, str]:
    """Each tool call's arguments as text, by its call id."""
    return {
        str(p.get("tool_call_id")): _text(p.get("args"))
        for p in _parts(model)
        if p.get("part_kind") == "tool-call"
    }


def result_names(model: Any) -> list[tuple[str, str]]:
    """(place id, name) wherever a 0.1.17 tool result wrote a place's name beside its id."""
    found: list[tuple[str, str]] = []
    calls = _calls(model)
    for part in _parts(model):
        if part.get("part_kind") != "tool-return":
            continue
        tool, text = str(part.get("tool_name") or ""), _text(part.get("content"))
        if tool == "map_search":
            found += [(m["id"], m["name"]) for m in _LISTED.finditer(text)]
        elif tool == "walk_times":
            found += [(m["id"], m["name"]) for m in _TIMED.finditer(text)]
        elif tool == "place_details":
            name, pid = _DETAILS_NAME.search(text), _DETAILS_ID.search(text)
            if name and pid:
                found.append((pid["id"], name["name"]))
        elif tool == "open_at":  # its result names the place, its call gave the id
            asked = set(_UUID.findall(calls.get(str(part.get("tool_call_id")), "")))
            name = _OPEN_AT.search(text)
            if name and len(asked) == 1:
                found.append((asked.pop(), name["name"]))
    return found


async def _receipts(conn: AsyncConnection, model: Any) -> Any:
    """A Google tool's result about a Google place asked by its id (open_at, travel_time), which
    `keepable_model` left as it was (its text holds no id): the receipt, with the ids the call asked about."""
    out = copy.deepcopy(model)
    calls = _calls(out)
    for part in _parts(out):
        tool = str(part.get("tool_name") or "")
        if part.get("part_kind") != "tool-return" or tool not in GOOGLE_TOOLS:
            continue
        if _text(part.get("content")).startswith(KEPT_NONE.format(tool=tool)):
            continue
        asked = list(dict.fromkeys(_UUID.findall(calls.get(str(part.get("tool_call_id")), ""))))
        google = await google_places(conn, asked)
        if ids := [pid for pid in asked if pid in google]:
            places = "; ".join(f"{i}. {mark_place(pid)}" for i, pid in enumerate(ids, start=1))
            part["content"] = KEPT_RESULT.format(tool=tool, places=places)
    return out
