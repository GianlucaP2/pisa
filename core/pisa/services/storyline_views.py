"""What reads the storylines: the cards the chat model reads and the morning's diff (LIFE-GRAPH section 3).

Both are built in code from the replay (`storylines.read`): no model call, nothing written. The cards are
Pisa's own list, but the other side's words in them (a quote, a name, a key) are returned apart
(`Cards.foreign`), so the day context that holds them counts as outside text exactly as an email-made task
title does (`AssistantDataService.foreign_titles`, `foreign_in`).
"""

import uuid
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from psycopg import AsyncConnection

from pisa.domain import cards as rules
from pisa.domain.cards import Card, CardFacts, Cards, Move
from pisa.domain.playbooks import is_terminal
from pisa.services import storyline_changes, storylines
from pisa.services.storylines import OPEN_DAYS, Read

REF_CHARS = 6  # a card's ref is "s" and this many characters of the storyline's id
RECENT_DAYS = 14  # a storyline that waits on someone else is on a card while it moved this recently


def ref_of(storyline_id: str) -> str:
    return "s" + storyline_id.replace("-", "")[:REF_CHARS]


def _day(moment: datetime, tz: ZoneInfo) -> str:
    local = moment.astimezone(tz)
    return f"{local.day} {local:%b}"


async def key_of(conn: AsyncConnection, entity_id: str | None) -> str | None:
    """The storyline's own key as the mail wrote it: an order, booking or invoice number, else a parcel's."""
    if entity_id is None:
        return None
    row = await (
        await conn.execute(
            "SELECT verbatim_source FROM entity_key WHERE entity_id = %s ORDER BY "
            "(key_kind = ANY(%s)) DESC, created_at LIMIT 1",
            (entity_id, list(storylines.SOURCE_REF_KINDS)),
        )
    ).fetchone()
    return str(row[0]) if row else None


async def facts_of(conn: AsyncConnection, got: Read, tz: ZoneInfo) -> CardFacts:
    """What a card says about a storyline, from its replay."""
    pl, rep = got.plan, got.replay
    who = await storylines.opener(conn, got.storyline_id)
    task = next((a for a in pl.actions if a.status == "task" and a.kind == pl.next_action), None) or next(
        (a for a in pl.actions if a.status == "task"), None
    )
    dates: list[str] = []
    for a in pl.actions:
        if a.after is not None:
            dates.append(f"check not before {_day(a.after, tz)}")
        if a.before is not None:
            dates.append(f"window closes {_day(a.before, tz)}")
    if rep.last_when is not None:
        dates.append(f"appointment {_day(rep.last_when, tz)} {rep.last_when.astimezone(tz):%H:%M}")
    shown = rep.steps[-1].event_id if rep.steps else (got.events[-1].id if got.events else None)
    row = got.rows.get(shown or "")
    last = max((e.at for e in got.events), default=None)
    by_owner = bool(row and (row.get("actor") == "owner" or row.get("owner_authored")))
    return CardFacts(
        ref=ref_of(got.storyline_id),
        playbook=got.playbook,
        state=rep.state or "open",
        waiting_on=pl.waiting_on,
        next_task=task.key if task else None,
        who=who,
        key=await key_of(conn, got.entity_id),
        last_day=_day(last, tz) if last else "-",
        dates=tuple(dates),
        quote=(row or {}).get("quote"),
        quote_by="the user"
        if by_owner
        else (row or {}).get("from_name") or (row or {}).get("from_address") or who,
        quote_day=_day(row["at"], tz) if row and row.get("at") else None,
        quote_is_strangers=not by_owner,
    )


async def build_cards(
    conn: AsyncConnection, now: datetime, tz: ZoneInfo, cap: int = rules.CARDS_MAX
) -> Cards:
    """The cards for the open storylines that need the user or moved lately, the user's own moves first, at
    most `cap`, each cut to its limit. Nothing is written."""
    rows = await (
        await conn.execute(
            "SELECT id::text FROM storyline WHERE state IN ('open', 'waiting') AND updated_at > %s "
            "AND (next_actor = 'owner' OR updated_at > %s) "
            "ORDER BY (next_actor = 'owner') DESC, updated_at DESC, id LIMIT %s",
            (now - timedelta(days=OPEN_DAYS), now - timedelta(days=RECENT_DAYS), cap),
        )
    ).fetchall()
    out: list[Card] = []
    for (sid,) in rows:
        got = await storylines.read(conn, sid)
        if got is None or not got.events:
            continue
        out.append(rules.render(await facts_of(conn, got, tz)))
    return Cards(out)


# ---- the daily diff ----------------------------------------------------------------------------------------


async def daily_diff(conn: AsyncConnection, since: datetime, tz: ZoneInfo) -> list[Move]:
    """What moved in the storylines since `since` (when Pisa learned it, not when it happened): a storyline
    opened, a state changed, one closed, a task made or closed, a closing held for the user's yes. It reads
    the log (`storyline_change`): the changes an item made that nobody took back, so there is no second
    replay. Each line has its evidence: the last state change's quote, who wrote it, the day."""
    ids = [
        r[0]
        for r in await (
            await conn.execute(
                "SELECT DISTINCT storyline_id::text FROM storyline_change WHERE recorded_at > %s "
                "AND undone_at IS NULL AND kind <> 'undone' "
                "UNION SELECT subject_id FROM assertion WHERE subject_kind = 'storyline' "
                "AND predicate = 'proposed_transition' AND valid_to IS NULL AND recorded_at > %s",
                (since, since),
            )
        ).fetchall()
    ]
    states: list[Move] = []
    todo: list[Move] = []
    yes: list[Move] = []
    for sid in sorted(ids):
        head = await (
            await conn.execute("SELECT kind, entity_id::text FROM storyline WHERE id = %s", (uuid.UUID(sid),))
        ).fetchone()
        if head is None:
            continue
        playbook, entity_id = head
        who = await storylines.opener(conn, sid)
        key = await key_of(conn, entity_id)
        changes = await (
            await conn.execute(
                "SELECT kind, before, after, storyline_event_id::text FROM storyline_change "
                "WHERE storyline_id = %s AND recorded_at > %s AND undone_at IS NULL AND kind <> 'undone' "
                "ORDER BY recorded_at, id",
                (uuid.UUID(sid), since),
            )
        ).fetchall()
        moved = [c for c in changes if c[0] in storyline_changes.STATE_KINDS]
        now = await storyline_changes.snapshot(conn, sid)
        if moved and now is not None and now.state is not None:
            first, last = moved[0], moved[-1]
            before = (first[1] or {}).get("state")
            if now.state != before:
                kind = (
                    "new"
                    if first[0] == "opened"
                    else ("closed" if is_terminal(playbook, now.state) else "moved")
                )
                row = await _evidence(conn, last[3])
                states.append(
                    Move(
                        kind,
                        playbook,
                        who,
                        key,
                        before=before,
                        after=now.state,
                        evidence=row.get("quote"),
                        by="the user" if row.get("owner") else row.get("sender") or who,
                        day=_day(row["at"], tz) if row.get("at") else None,
                    )
                )
        for held in await (
            await conn.execute(
                "SELECT value->>'to' FROM assertion WHERE subject_kind = 'storyline' AND subject_id = %s "
                "AND predicate = 'proposed_transition' AND valid_to IS NULL AND recorded_at > %s "
                "ORDER BY recorded_at",
                (sid, since),
            )
        ).fetchall():
            yes.append(Move("yes", playbook, who, key, held=held[0]))
        for kind, before_, after_, _ in changes:
            if kind in ("task_created", "task_done"):
                intent = ((after_ if kind == "task_created" else before_) or {}).get("task")
                if intent:
                    todo.append(
                        Move("task" if kind == "task_created" else "done", playbook, who, key, task=intent)
                    )
    return [*states, *todo, *yes]


async def _evidence(conn: AsyncConnection, storyline_event_id: str | None) -> dict[str, Any]:
    """The words behind a change, from its event: the quote (None once it is past `purge_at`), whether the
    user wrote it (the cited chunks' author, or the event's actor), who else did, and the day."""
    if storyline_event_id is None:
        return {}
    row = await (
        await conn.execute(
            "SELECT e.quote, se.occurred_at, coalesce(e.actor = 'owner', false) OR EXISTS (SELECT 1 FROM "
            "source_chunk c WHERE c.item_id = i.id AND c.idx = ANY(e.chunk_ids) AND c.author = 'owner') "
            "OR coalesce(m.owner_authored, false), coalesce(m.from_name, m.from_address) "
            "FROM storyline_event se LEFT JOIN item_event e ON e.id = se.event_id "
            "LEFT JOIN source_item i ON i.id = se.item_id "
            "LEFT JOIN email_messages m ON i.source = 'mail' AND m.id = i.source_ref WHERE se.id = %s",
            (uuid.UUID(storyline_event_id),),
        )
    ).fetchone()
    if row is None:
        return {}
    return {"quote": row[0], "at": row[1], "owner": bool(row[2]), "sender": row[3]}
