"""The storyline log for what the engine did before it kept one (a job, not SQL: it replays playbooks).

Migration 0029 made `storyline_change`, and the engine writes its rows from then on (`storylines.settle`).
What was written before has none, and the morning's diff reads only the log, so this one-off job (idempotent,
run before the worker's schedules start) writes the rows for the last `WINDOW`: the diff looks back a day, so
older history is not rebuilt, and nothing reads it.

For each storyline that moved in the window, or that holds a closing for the owner's yes:
- the events are replayed in the order they happened; each step the replay makes is one `opened`, `state` or
  `closed` row, `reason = 'migrated'`, `recorded_at` when Pisa learned the event, decided by whoever wrote it;
  an event the owner took back is replayed as it stood when it was live and its row is marked undone;
- each task the storyline's evidence made, finished or called off is a `task_created`, `task_done` or
  `task_cancelled` row, undone as the evidence was.
"""

import uuid
from datetime import datetime, timedelta
from typing import Any

from psycopg import AsyncConnection

from pisa.domain.playbooks import is_terminal, replay
from pisa.logging import get_logger
from pisa.services import storyline_changes, storylines

_log = get_logger("pisa.change_backfill")
WINDOW = timedelta(days=7)  # seven times the diff's day
_TRANSITIONS = {"created": "task_created", "done": "task_done", "cancelled": "task_cancelled"}


async def backfill_changes(conn: AsyncConnection, now: datetime) -> int:
    """Write the log rows the window lacks. How many rows were written."""
    since = now - WINDOW
    ids = [
        r[0]
        for r in await (
            await conn.execute(
                "SELECT DISTINCT s.id::text FROM storyline s "
                "JOIN storyline_event se ON se.storyline_id = s.id "
                "WHERE se.created_at > %s AND NOT EXISTS (SELECT 1 FROM storyline_change c "
                "WHERE c.storyline_event_id = se.id) "
                "UNION SELECT subject_id FROM assertion WHERE subject_kind = 'storyline' "
                "AND predicate = 'proposed_transition' AND valid_to IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM storyline_change c WHERE c.storyline_id::text = subject_id)",
                (since,),
            )
        ).fetchall()
    ]
    written = 0
    for sid in sorted(ids):
        written += await _one(conn, sid, since)
    if written:
        _log.info("storyline_changes_backfilled", rows=written)
    return written


async def _one(conn: AsyncConnection, sid: str, since: datetime) -> int:
    head = await (
        await conn.execute("SELECT kind, entity_id::text FROM storyline WHERE id = %s", (uuid.UUID(sid),))
    ).fetchone()
    if head is None:
        return 0
    playbook, entity_id = head
    loaded = await storylines.load_events(conn, sid, playbook, entity_id, undone=True)
    live = [e for e in loaded.events if loaded.rows[e.id]["undone_at"] is None]
    steps = {s.event_id: s for s in replay(playbook, live).steps}
    first = loaded.events[0].id if loaded.events else None
    done = {
        r[0]
        for r in await (
            await conn.execute(
                "SELECT storyline_event_id::text FROM storyline_change WHERE storyline_id = %s "
                "AND storyline_event_id IS NOT NULL",
                (uuid.UUID(sid),),
            )
        ).fetchall()
    }
    written = 0
    for ev in loaded.events:
        row = loaded.rows[ev.id]
        if row["created"] <= since or ev.id in done:
            continue
        if row["undone_at"] is None:
            step = steps.get(ev.id)
        else:  # it was live when it moved the storyline: the replay of what came before it, and it
            before_it = [e for e in live if (e.at, e.id) < (ev.at, ev.id)]
            step = next((s for s in replay(playbook, [*before_it, ev]).steps if s.event_id == ev.id), None)
        if step is None:
            continue
        kind = "opened" if ev.id == first or step.before is None else "state"
        if kind != "opened" and is_terminal(playbook, step.after):
            kind = "closed"
        owner = ev.actor == "owner"
        await _write(
            conn, sid, kind, row, "owner" if owner else "code",
            {"state": step.before, "next_actor": None} if step.before is not None else None,
            {"state": step.after, "next_actor": None},
            at=row["created"],
        )  # fmt: skip
        written += 1
    written += await _tasks(conn, sid, since, loaded.rows)
    return written


async def _tasks(conn: AsyncConnection, sid: str, since: datetime, rows: dict[str, dict[str, Any]]) -> int:
    evidence = await (
        await conn.execute(
            "SELECT te.id::text, te.transition, te.created_at, te.undone_at, te.event_id::text, "
            "te.message_id, "
            "t.intent FROM task_evidence te JOIN tasks t ON t.id = te.task_id JOIN life_edge e "
            "ON e.src_kind = 'task' AND e.src_id = t.id::text AND e.dst_kind = 'storyline' AND e.dst_id = %s "
            "AND e.relation = 'projection_of' WHERE te.created_at > %s AND te.transition = ANY(%s) "
            "AND t.intent IS NOT NULL AND NOT EXISTS (SELECT 1 FROM storyline_change c WHERE "
            "c.evidence->>'task_evidence' = te.id::text) ORDER BY te.created_at",
            (sid, since, list(_TRANSITIONS)),
        )
    ).fetchall()
    by_event = {r["event_id"]: (se, r) for se, r in rows.items() if r.get("event_id")}
    written = 0
    for te_id, transition, created, undone_at, event_id, item_id, intent in evidence:
        kind = _TRANSITIONS[transition]
        task = {"task": storyline_changes.code(intent)}
        se_id = by_event[event_id][0] if event_id in by_event else None
        change = await storyline_changes.write(
            conn, storyline_id=sid, kind=kind, reason="migrated", decided_by="code",
            item_id=item_id if _is_uuid(item_id) else None, event_id=event_id, storyline_event_id=se_id,
            before=None if kind == "task_created" else task, after=task if kind == "task_created" else None,
            evidence={"task_evidence": te_id},
        )  # fmt: skip
        await _stamp(conn, change, created, undone_at, "owner")
        written += 1
    return written


async def _write(
    conn: AsyncConnection,
    sid: str,
    kind: str,
    row: dict[str, Any],
    decided_by: str,
    before: dict[str, Any] | None,
    after: dict[str, Any],
    *,
    at: datetime,
) -> None:
    change = await storyline_changes.write(
        conn,
        storyline_id=sid,
        kind=kind,
        reason="migrated",
        decided_by=decided_by,
        item_id=row["item_id"],
        event_id=row["event_id"],
        storyline_event_id=row["id"],
        before=before,
        after=after,
        evidence={"item": row["item_id"], "event": row["event_id"], "chunks": [0]},
    )
    await _stamp(conn, change, at, row["undone_at"], row["undone_by"])


async def _stamp(
    conn: AsyncConnection, change: str, at: datetime, undone_at: datetime | None, by: str | None
) -> None:
    """The row says when Pisa learned it, and that it was taken back (as the event or the evidence was)."""
    await conn.execute(
        "UPDATE storyline_change SET recorded_at = %s, undone_at = %s, undone_by = %s WHERE id = %s",
        (at, undone_at, by if undone_at is not None else None, uuid.UUID(change)),
    )


def _is_uuid(text: str | None) -> bool:
    try:
        uuid.UUID(str(text))
    except ValueError:
        return False
    return text is not None
