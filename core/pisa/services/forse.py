"""The Forse lane (contract 2.6, `/v1/forse`): what Pisa is not sure enough of to act on, shown apart with its
evidence and four answers.

An item is one event the tier table sent to a lane that shows apart (`forse_item`). The user answers it:
- `yes`: the event is their act; it joins its storyline hard and is replayed, so its task is made;
- `no` with a reason code: the item ends, the code is kept as a correction (no text), nothing else changes;
- `not_now`: hidden, and back when its thread moves or at the time they gave;
- `always_sender`: `yes`, and a rule that this sender's items are shown at once (never for money, health or
  the law: the table keeps the question there).

An answer is undoable for 24 hours. Nothing here sends anything outward. The logs carry ids and codes only.
"""

import uuid
from datetime import datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from pisa.domain.cards import storyline_label
from pisa.domain.errors import PisaError
from pisa.domain.playbooks import CATALOG
from pisa.domain.tasks import rfc3339
from pisa.domain.tiering import stakes_of
from pisa.logging import get_logger
from pisa.services import corrections, storylines
from pisa.services.storyline_views import ref_of
from pisa.services.storylines import OwnerContext

_log = get_logger("pisa.forse")

State = Literal["open", "snoozed", "answered", "all"]
REASONS = ("not_a_request", "already_done", "wrong_person", "wrong_date", "wrong_kind", "other")
LIMIT_DEFAULT, LIMIT_MAX = 50, 200
PER_DAY = 5  # items the lane shows a day before "see all"
UNDO_FOR = timedelta(hours=24)
_ROLE = {"owner": "owner", "counterpart": "counterpart", "third_party": "third", "unknown": "unknown"}

_ITEM = (
    "SELECT f.id::text AS id, f.state, f.why, f.created_at, f.answered_at, f.action, f.until, f.resurface, "
    "e.id::text AS event_id, e.item_id::text AS item_id, e.chunk_ids, e.kind, e.playbook, e.actor, "
    "e.quote, e.when_expr, e.occurred_at AS happened, "
    "e.basis, e.confidence, e.grade, e.origin, e.storyline_id::text AS storyline_id, i.source, "
    "i.source_ref, i.occurred_at AS item_at, i.purge_at, m.subject, m.from_name, m.from_address, "
    "(SELECT c.author FROM source_chunk c WHERE c.item_id = e.item_id AND c.idx = e.chunk_ids[1]) AS author, "
    "s.label AS s_label, s.kind AS s_kind, s.state AS s_state, r.id::text AS rule_id, r.rule "
    "FROM forse_item f JOIN item_event e ON e.id = f.event_id JOIN source_item i ON i.id = e.item_id "
    "LEFT JOIN email_messages m ON i.source = 'mail' AND m.id = i.source_ref "
    "LEFT JOIN storyline s ON s.id = e.storyline_id "
    "LEFT JOIN sender_rule r ON r.address = lower(m.from_address) AND r.rule = 'trusted' "
)


def evidence_item(row: dict[str, Any], tz: str, now: datetime) -> dict[str, Any]:
    """One piece of evidence, as the app shows it (C2): the quote, who wrote it, where it came from. The
    quote,
    the name, the label and the basis are outside text."""
    author = row.get("author")
    role = _ROLE.get(author or "", "owner" if row["actor"] == "owner" else "unknown")
    mail = row["source"] == "mail"
    kept = row["purge_at"] > now
    return {
        "quote": row["quote"],
        "by": {
            "role": role,
            "name": (row["from_name"] or row["from_address"]) if role == "counterpart" else None,
        },
        "origin": row["origin"],
        "occurred_at": rfc3339(row["item_at"], tz),
        "source": {
            "kind": row["source"],
            "ref": row["item_id"],
            "label": row["subject"] if mail else None,
            "route": f"/v1/items/{row['item_id']}/evidence"
            + (f"?chunks={','.join(f'c{n}' for n in row['chunk_ids'])}" if row["chunk_ids"] else ""),
            "available": kept,
            "purge_at": rfc3339(row["purge_at"], tz),
        },
        "basis": row["basis"],
        "grade": row["grade"],
        "confidence": row["confidence"],
    }


def kind_label(kind: str, actor: str | None, italian: bool) -> str:
    """What an event is, in one line in the user's language: its act, of the other side or of the user."""
    words = CATALOG.locales["it" if italian else "en"].forse or CATALOG.locales["en"].forse
    assert words is not None
    decl = CATALOG.kinds.get(kind)
    act = words.acts[decl.act if decl is not None else "none"]
    return act.owner if actor == "owner" else act.other


async def _json(
    conn: AsyncConnection, row: dict[str, Any], tz: str, italian: bool, now: datetime
) -> dict[str, Any]:
    """One item as the app reads it: what a yes would make is worked out while it waits."""
    waiting = row["state"] in ("open", "snoozed")
    implied = await storylines.implied_task(conn, row["event_id"], italian) if waiting else None
    return _item_json(row, tz, italian, now, implied)


def _item_json(
    row: dict[str, Any], tz: str, italian: bool, now: datetime, implied: dict[str, Any] | None
) -> dict[str, Any]:
    words = CATALOG.locales["it" if italian else "en"].forse or CATALOG.locales["en"].forse
    assert words is not None
    state = row["state"]
    address = row["from_address"]
    return {
        "id": row["id"],
        "state": "open" if state == "snoozed" and row["until"] is not None and row["until"] <= now else state,
        "created_at": rfc3339(row["created_at"], tz),
        "kind": row["kind"],
        "kind_label": kind_label(row["kind"], row["actor"], italian),
        "playbook": row["playbook"],
        "stakes": stakes_of(CATALOG, row["playbook"], row["kind"]),
        "why_forse": list(row["why"]),
        "proposed": {
            "title": implied["title"],
            "due": {
                "kind": implied["due_kind"],
                "at": rfc3339(implied["due_at"], tz) if implied["due_at"] is not None else None,
                "expression": row["when_expr"],
            },
            "priority": 2,
        }
        if implied is not None
        else None,
        "storyline": {
            "id": row["storyline_id"],
            "ref": ref_of(row["storyline_id"]),
            "label": storyline_label(row["s_label"], row["s_kind"], italian),
            "state": row["s_state"],
        }
        if row["s_label"] is not None or row["s_state"] is not None
        else None,
        "sender": {"name": row["from_name"], "address": address} if address else None,
        "rule": {"id": row["rule_id"], "sentence": words.rule.format(sender=address)}
        if row["rule_id"]
        else None,
        "ai": True,
        "evidence": {"ai": True, "items": [evidence_item(row, tz, now)]},
    }


async def _reopen_due(conn: AsyncConnection, now: datetime) -> None:
    """A snoozed item whose time came is open again."""
    await conn.execute(
        "UPDATE forse_item SET state = 'open' WHERE state = 'snoozed' AND resurface = 'at' AND until <= %s",
        (now,),
    )


async def list_items(
    conn: AsyncConnection,
    *,
    state: State,
    limit: int,
    cursor: str | None,
    tz: str,
    italian: bool,
    now: datetime,
) -> dict[str, Any]:
    await _reopen_due(conn, now)
    wanted = {
        "open": ["open"],
        "snoozed": ["snoozed"],
        "answered": ["accepted", "rejected", "expired"],
        "all": ["open", "snoozed", "accepted", "rejected", "expired"],
    }[state]
    start = _start(cursor)
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        _ITEM + "WHERE f.state = ANY(%s) ORDER BY f.created_at DESC, f.id DESC LIMIT %s OFFSET %s",
        (wanted, limit + 1, start),
    )
    rows = await cur.fetchall()
    more = len(rows) > limit
    open_count = (
        await (await conn.execute("SELECT count(*) FROM forse_item WHERE state = 'open'")).fetchone() or (0,)
    )[0]
    day = now.astimezone(ZoneInfo(tz)).replace(hour=0, minute=0, second=0, microsecond=0)
    today = (
        await (
            await conn.execute("SELECT count(*) FROM forse_item WHERE created_at >= %s", (day,))
        ).fetchone()
        or (0,)
    )[0]
    return {
        "items": [await _json(conn, r, tz, italian, now) for r in rows[:limit]],
        "next_cursor": str(start + limit) if more else None,
        "open_count": open_count,
        "budget": {
            "per_day": PER_DAY,
            "shown_today": min(today, PER_DAY),
            "held_back": max(0, open_count - len(rows[:limit])) if state == "open" else 0,
        },
    }


def _start(cursor: str | None) -> int:
    if cursor is None:
        return 0
    if not cursor.isdigit():
        raise PisaError("validation_failed", "That cursor is not one Pisa gave.", "Start again without it")
    return int(cursor)


async def _row(conn: AsyncConnection, item_id: str, *, lock: bool = False) -> dict[str, Any]:
    try:
        ident = uuid.UUID(item_id)
    except ValueError:
        raise _not_found() from None
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(_ITEM + "WHERE f.id = %s" + (" FOR UPDATE OF f" if lock else ""), (ident,))
    row = await cur.fetchone()
    if row is None:
        raise _not_found()
    return row


def _not_found() -> PisaError:
    return PisaError("not_found", "There is no such item in the Forse lane.", "Refresh the lane")


async def get_item(
    conn: AsyncConnection, item_id: str, *, tz: str, italian: bool, now: datetime
) -> dict[str, Any]:
    await _reopen_due(conn, now)
    return await _json(conn, await _row(conn, item_id), tz, italian, now)


def _decided(row: dict[str, Any], tz: str) -> PisaError:
    return PisaError(
        "forse_decided",
        "This item was already answered.",
        "Refresh the lane",
        # the error body's own `action` is the hint, so what was answered is under `decided`
        extra={
            "decided": {
                "action": row["action"],
                "at": rfc3339(row["answered_at"], tz) if row["answered_at"] else None,
            }
        },
    )


def _undo(item_id: str) -> dict[str, str]:
    return {"method": "POST", "path": f"/v1/forse/{item_id}/undo"}


async def answer(
    conn: AsyncConnection,
    item_id: str,
    body: dict[str, Any],
    *,
    now: datetime,
    owner: OwnerContext,
    italian: bool,
) -> dict[str, Any]:
    """Apply one of the four actions, in the caller's transaction. The answer: `item`, and, by action, `task`
    (its id; the route reads it), `undo`, `resurfaces`, `rule`."""
    action = body["action"]
    row = await _row(conn, item_id, lock=True)
    if row["state"] not in ("open", "snoozed"):
        raise _decided(row, owner.tz)
    reason, until = body.get("reason"), body.get("until")
    if isinstance(until, str):
        try:
            until = datetime.fromisoformat(until)
        except ValueError:
            raise PisaError("validation_failed", "`until` is not an RFC 3339 time.", "Send a time") from None
        if until.tzinfo is None:
            until = until.replace(tzinfo=ZoneInfo(owner.tz))
    if action == "no" and reason not in REASONS:
        raise PisaError(
            "validation_failed",
            "A no needs a reason: one of " + ", ".join(REASONS) + ".",
            "Send a reason",
        )
    if action == "not_now" and until is not None and until <= now:
        raise PisaError("validation_failed", "The time to come back is in the past.", "Choose a later time")
    out: dict[str, Any] = {}
    fid = uuid.UUID(row["id"])
    if action in ("yes", "always_sender"):
        se, made = await storylines.accept_forse(conn, row["event_id"], now, owner)
        await conn.execute(
            "UPDATE forse_item SET state = 'accepted', action = %s, answered_at = %s, "
            "storyline_event_id = %s WHERE id = %s",
            (action, now, uuid.UUID(se) if se else None, fid),
        )
        out["task_id"] = made[0] if made else None
        out["undo"] = _undo(row["id"])
        if action == "always_sender":
            out["rule"] = await _make_rule(conn, row, fid, italian)
    elif action == "no":
        await conn.execute(
            "UPDATE forse_item SET state = 'rejected', action = 'no', reason = %s, answered_at = %s "
            "WHERE id = %s",
            (reason, now, fid),
        )
        await corrections.write(
            conn,
            subject_kind="item_event",
            subject_id=row["event_id"],
            reason=str(reason),
            at=now,
            was={"kind": row["kind"], "playbook": row["playbook"] or "none"},
            item_id=await _item_id(conn, row["event_id"]),
        )
        out["undo"] = _undo(row["id"])
    else:
        await conn.execute(
            "UPDATE forse_item SET state = 'snoozed', action = 'not_now', until = %s, resurface = %s, "
            "answered_at = %s WHERE id = %s",
            (until, "at" if until else "thread_moves", now, fid),
        )
        out["resurfaces"] = "at" if until else "thread_moves"
    _log.info("forse_answered", item=row["id"], action=action, reason=reason if action == "no" else None)
    out["item"] = await _json(conn, await _row(conn, row["id"]), owner.tz, italian, now)
    return out


async def _item_id(conn: AsyncConnection, event_id: str) -> str | None:
    row = await (
        await conn.execute("SELECT item_id::text FROM item_event WHERE id = %s", (uuid.UUID(event_id),))
    ).fetchone()
    return row[0] if row else None


async def _make_rule(
    conn: AsyncConnection, row: dict[str, Any], fid: uuid.UUID, italian: bool
) -> dict[str, str] | None:
    """The sender's rule "always for this sender". None where the table keeps the question whatever the rule
    says (money, health, the law) or the item has no sender address."""
    address = (row["from_address"] or "").strip().lower()
    if not address or stakes_of(CATALOG, row["playbook"], row["kind"]) != "normal":
        return None
    got = await (
        await conn.execute(
            "INSERT INTO sender_rule (address, rule, forse_id) VALUES (%s, 'trusted', %s) "
            "ON CONFLICT (address) DO UPDATE SET rule = 'trusted', forse_id = excluded.forse_id "
            "RETURNING id::text",
            (address, fid),
        )
    ).fetchone()
    assert got is not None
    words = CATALOG.locales["it" if italian else "en"].forse or CATALOG.locales["en"].forse
    assert words is not None
    return {"id": got[0], "sentence": words.rule.format(sender=address)}


async def undo(
    conn: AsyncConnection, item_id: str, *, now: datetime, owner: OwnerContext, italian: bool
) -> dict[str, Any]:
    """Take the last answer back (within 24 hours): the item is open again; a yes takes its event out of the
    storyline, and the rule an always-for-this-sender made goes."""
    row = await _row(conn, item_id, lock=True)
    if row["state"] in ("open", "snoozed") or row["answered_at"] is None:
        raise PisaError("undo_expired", "This can't be undone any more.", "Change it by hand")
    if now - row["answered_at"] > UNDO_FOR:
        raise PisaError("undo_expired", "This can't be undone any more.", "Change it by hand")
    fid = uuid.UUID(row["id"])
    if row["action"] in ("yes", "always_sender"):
        done = await (
            await conn.execute("SELECT storyline_event_id::text FROM forse_item WHERE id = %s", (fid,))
        ).fetchone()
        if done and done[0]:
            await storylines.undo_event(conn, done[0], now, owner, "owner")
        await conn.execute("DELETE FROM sender_rule WHERE forse_id = %s", (fid,))
        await conn.execute(
            "UPDATE item_event SET tier = %s, reason = 'forse' WHERE id = %s",
            (apart_lane(), uuid.UUID(row["event_id"])),
        )
    await conn.execute(
        "UPDATE forse_item SET state = 'open', action = NULL, reason = NULL, until = NULL, resurface = NULL, "
        "answered_at = NULL, storyline_event_id = NULL WHERE id = %s",
        (fid,),
    )
    _log.info("forse_undone", item=row["id"])
    return {"item": await _json(conn, await _row(conn, row["id"]), owner.tz, italian, now)}


def apart_lane() -> str:
    lanes = CATALOG.tiers.lanes
    return min((n for n, ln in lanes.items() if ln.surface == "apart"), key=lambda n: lanes[n].rank)


async def delete_rule(conn: AsyncConnection, rule_id: str) -> bool:
    try:
        ident = uuid.UUID(rule_id)
    except ValueError:
        return False
    got = await conn.execute("DELETE FROM sender_rule WHERE id = %s", (ident,))
    return got.rowcount > 0
