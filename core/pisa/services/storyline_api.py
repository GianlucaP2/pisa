"""Storylines for the app (contract 2.6, `/v1/storylines`, read only): the cards as structure, not as the
model's English text, and a storyline's events in order with their evidence.

The text of a quote, a name, a key or a label is the other side's: it is returned as written and the schema
marks it as outside text. Nothing here writes, and the logs carry ids only.
"""

import uuid
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from pisa.domain import cards
from pisa.domain.errors import PisaError
from pisa.domain.tasks import rfc3339
from pisa.services import storylines
from pisa.services.forse import _ROLE, evidence_item, kind_label
from pisa.services.storyline_views import key_of, ref_of

State = Literal["open", "closed", "all"]

_EVIDENCE = (
    "SELECT e.item_id::text AS item_id, e.chunk_ids, e.quote, e.actor, e.basis, e.confidence, e.grade, "
    "e.origin, i.source, i.source_ref, "
    "i.occurred_at AS item_at, i.purge_at, m.subject, m.from_name, m.from_address, "
    "(SELECT c.author FROM source_chunk c WHERE c.item_id = e.item_id AND c.idx = e.chunk_ids[1]) AS author "
    "FROM storyline_event se JOIN item_event e ON e.id = se.event_id "
    "JOIN source_item i ON i.id = se.item_id "
    "LEFT JOIN email_messages m ON i.source = 'mail' AND m.id = i.source_ref "
)


def _not_found() -> PisaError:
    return PisaError("not_found", "There is no such storyline.", "Refresh the list")


async def _card(
    conn: AsyncConnection, sid: str, tz: str, italian: bool, now: datetime, *, events: bool
) -> dict[str, Any] | None:
    got = await storylines.read(conn, sid)
    if got is None:
        return None
    head = await (
        await conn.execute(
            "SELECT state, next_actor, created_at FROM storyline WHERE id = %s", (uuid.UUID(sid),)
        )
    ).fetchone()
    assert head is not None
    pl = got.plan
    zone = ZoneInfo(tz)
    task = next((a for a in pl.actions if a.status == "task" and a.kind == pl.next_action), None) or next(
        (a for a in pl.actions if a.status == "task"), None
    )
    task_id = None
    if task is not None and got.entity_id is not None:
        found = await (
            await conn.execute(
                "SELECT id::text FROM tasks WHERE entity_id = %s AND intent = %s AND status = 'open' "
                "ORDER BY created_at LIMIT 1",
                (uuid.UUID(got.entity_id), task.key),
            )
        ).fetchone()
        task_id = found[0] if found else None
    dates: list[dict[str, Any]] = []
    last = max((e.at for e in got.events), default=None)
    if last is not None:
        dates.append({"kind": "last_event", "at": rfc3339(last, tz)})
    for a in pl.actions:
        if a.after is not None:
            dates.append({"kind": "not_before", "at": rfc3339(a.after.astimezone(zone), tz)})
        if a.before is not None:
            dates.append({"kind": "window_closes", "at": rfc3339(a.before.astimezone(zone), tz)})
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        _EVIDENCE
        + "WHERE se.storyline_id = %s AND se.undone_at IS NULL AND NOT se.shown AND se.pending IS NULL "
        "ORDER BY se.occurred_at DESC, se.id DESC LIMIT 1",
        (uuid.UUID(sid),),
    )
    row = await cur.fetchone()
    first = await (
        await conn.execute(
            "SELECT i.source FROM storyline_event se JOIN source_item i ON i.id = se.item_id "
            "WHERE se.storyline_id = %s ORDER BY se.occurred_at, se.id LIMIT 1",
            (uuid.UUID(sid),),
        )
    ).fetchone()
    card = {
        "id": sid,
        "ref": ref_of(sid),
        "playbook": got.playbook,
        "playbook_label": cards.playbook_word(got.playbook, italian),
        "key": await key_of(conn, got.entity_id),
        "counterpart": await storylines.opener(conn, sid) or None,
        "state": head[0],
        "standing": got.standing,
        "waiting_on": head[1] if head[1] in ("owner", "other") else "none",
        "next_move": {
            "key": task.key,
            "label": cards.action_word(task.key, got.playbook, italian),
            "task_id": task_id,
        }
        if task is not None
        else None,
        "dates": dates,
        "last_evidence": evidence_item(row, tz, now) if row is not None else None,
        "source": first[0] if first else None,
        "ai": True,
    }
    if events:
        card["events"] = await _events(conn, sid, tz, italian, now)
    return card


async def _events(
    conn: AsyncConnection, sid: str, tz: str, italian: bool, now: datetime
) -> list[dict[str, Any]]:
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        "SELECT se.id::text AS id, se.kind, se.occurred_at AS at, se.undone_at, se.shown, se.pending, "
        "e.actor, e.quote, "
        "e.item_id::text AS item_id, e.chunk_ids, "
        "e.basis, e.confidence, e.grade, e.origin, i.source, i.source_ref, i.occurred_at AS item_at, "
        "i.purge_at, m.subject, m.from_name, m.from_address, "
        "(SELECT c.author FROM source_chunk c WHERE c.item_id = e.item_id "
        "AND c.idx = e.chunk_ids[1]) AS author "
        "FROM storyline_event se LEFT JOIN item_event e ON e.id = se.event_id "
        "LEFT JOIN source_item i ON i.id = se.item_id "
        "LEFT JOIN email_messages m ON i.source = 'mail' AND m.id = i.source_ref "
        "WHERE se.storyline_id = %s ORDER BY se.occurred_at, se.id",
        (uuid.UUID(sid),),
    )
    out = []
    for r in await cur.fetchall():
        out.append(
            {
                "id": r["id"],
                "kind": r["kind"],
                "kind_label": kind_label(r["kind"], r["actor"], italian),
                "actor": r["actor"] or "other",
                "occurred_at": rfc3339(r["at"], tz) if r["at"] else None,
                "proposed": r["shown"],
                "pending": r["pending"],
                "evidence": evidence_item(r, tz, now) if r["source"] is not None and r["item_id"] else None,
                "undone_at": rfc3339(r["undone_at"], tz) if r["undone_at"] else None,
            }
        )
    return out


async def list_storylines(
    conn: AsyncConnection,
    *,
    state: State,
    limit: int,
    cursor: str | None,
    tz: str,
    italian: bool,
    now: datetime,
) -> dict[str, Any]:
    if cursor is not None and not cursor.isdigit():
        raise PisaError("validation_failed", "That cursor is not one Pisa gave.", "Start again without it")
    start = int(cursor or 0)
    states = {
        "open": ["open", "waiting"],
        "closed": ["done", "cancelled"],
        "all": ["open", "waiting", "done", "cancelled"],
    }[state]
    rows = await (
        await conn.execute(
            "SELECT id::text FROM storyline WHERE state = ANY(%s) ORDER BY updated_at DESC, id "
            "LIMIT %s OFFSET %s",
            (states, limit + 1, start),
        )
    ).fetchall()
    found = [await _card(conn, sid, tz, italian, now, events=False) for (sid,) in rows[:limit]]
    return {
        "storylines": [c for c in found if c is not None],
        "next_cursor": str(start + limit) if len(rows) > limit else None,
    }


async def get_storyline(
    conn: AsyncConnection, storyline_id: str, *, tz: str, italian: bool, now: datetime
) -> dict[str, Any]:
    try:
        uuid.UUID(storyline_id)
    except ValueError:
        raise _not_found() from None
    card = await _card(conn, storyline_id, tz, italian, now, events=True)
    if card is None:
        raise _not_found()
    return card


async def task_evidence(conn: AsyncConnection, task_id: str, tz: str, now: datetime) -> dict[str, Any]:
    """The evidence a task rests on: the events that made and changed it, newest first. `not_found` for a
    task with none (a manual one)."""
    try:
        ident = uuid.UUID(task_id)
    except ValueError:
        raise PisaError("not_found", "That task has no evidence.", "Check the id") from None
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        "SELECT e.item_id::text AS item_id, e.chunk_ids, e.quote, e.actor, e.basis, e.confidence, e.grade, "
        "e.origin, i.source, i.source_ref, "
        "i.occurred_at AS item_at, i.purge_at, m.subject, m.from_name, m.from_address, "
        "(SELECT c.author FROM source_chunk c WHERE c.item_id = e.item_id "
        "AND c.idx = e.chunk_ids[1]) AS author "
        "FROM task_evidence te JOIN item_event e ON e.id = te.event_id "
        "JOIN source_item i ON i.id = e.item_id "
        "LEFT JOIN email_messages m ON i.source = 'mail' AND m.id = i.source_ref "
        "WHERE te.task_id = %s AND te.undone_at IS NULL ORDER BY te.created_at DESC",
        (ident,),
    )
    rows = await cur.fetchall()
    if not rows:
        raise PisaError("not_found", "That task has no evidence.", "Check the id")
    return {"ai": True, "items": [evidence_item(r, tz, now) for r in rows]}


async def item_evidence(
    conn: AsyncConnection, item_id: str, chunks: list[str], tz: str, now: datetime
) -> dict[str, Any]:
    """An item and only the chunks an evidence cites, in the item's order ("Open the message"). Once the
    item's text is purged, `available` is false and every text is null. 404 `not_found` for an unknown item or
    a chunk it does not hold."""
    gone = PisaError("not_found", "There is no such item or chunk.", "Refresh the view")
    try:
        ident = uuid.UUID(item_id)
        wanted = sorted({int(c[1:]) for c in chunks if c[:1] == "c" and c[1:].isdigit()})
    except ValueError:
        raise gone from None
    if len(wanted) != len(set(chunks)):
        raise gone
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        "SELECT i.id::text AS id, i.source, i.occurred_at, i.purge_at, m.subject, m.from_name, "
        "m.from_address "
        "FROM source_item i LEFT JOIN email_messages m ON i.source = 'mail' AND m.id = i.source_ref "
        "WHERE i.id = %s",
        (ident,),
    )
    head = await cur.fetchone()
    if head is None:
        raise gone
    await cur.execute(
        "SELECT idx, author, origin, text FROM source_chunk WHERE item_id = %s AND idx = ANY(%s) "
        "ORDER BY idx",
        (ident, wanted),
    )
    found = await cur.fetchall()
    if len(found) != len(wanted):
        raise gone
    kept = head["purge_at"] > now
    return {
        "item": {
            "id": head["id"],
            "source": head["source"],
            "occurred_at": rfc3339(head["occurred_at"], tz),
            "label": head["subject"],
            "purge_at": rfc3339(head["purge_at"], tz),
            "available": kept,
        },
        "chunks": [
            {
                "id": f"c{c['idx']}",
                "author": {
                    "role": _ROLE.get(c["author"], "unknown"),
                    "name": (head["from_name"] or head["from_address"])
                    if c["author"] == "counterpart"
                    else None,
                },
                "origin": c["origin"],
                "text": c["text"] if kept else None,
            }
            for c in found
        ],
    }
