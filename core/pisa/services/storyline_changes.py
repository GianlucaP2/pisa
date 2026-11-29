"""The storyline's log: one `storyline_change` row for each change an item made to a storyline.

The rows hold codes and ids, never text (a state word, a next actor, an action key, a reason code, an item,
an event and the chunks cited), so they are not mail text and live as long as their storyline. The truth stays
the replay of the events that are not undone (`services/storylines.py`): this is the log the morning's diff
reads, and what an undo marks. A row is written where the change is made (`storylines.settle`), never rebuilt.
"""

import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

KINDS = (
    "opened",
    "state",
    "closed",
    "task_created",
    "task_done",
    "task_cancelled",
    "held",
    "effect",
    "undone",
)
STATE_KINDS = ("opened", "state", "closed")  # the rows that move a storyline's state (the diff's state lines)
CODE = re.compile(r"^[a-z][a-z0-9_]{1,47}$")
CODE_MAX = 48


def code(text: str, fallback: str = "other") -> str:
    """A reason or a key as a code: lower case letters, digits and _, at most `CODE_MAX`."""
    flat = re.sub(r"[^a-z0-9_]+", "_", text.lower()).strip("_")[:CODE_MAX]
    return flat if CODE.fullmatch(flat) else fallback


@dataclass(frozen=True)
class Snap:
    """A storyline's state as the log keeps it: codes only."""

    state: str | None
    next_actor: str

    def json(self, **more: str) -> dict[str, Any]:
        return {"state": self.state, "next_actor": self.next_actor, **more}


async def snapshot(conn: AsyncConnection, storyline_id: str) -> Snap | None:
    """The storyline's state now (the engine's last written state and its next actor): None when it does not
    exist. A cheap read of the heads, no replay."""
    row = await (
        await conn.execute(
            "SELECT s.next_actor, (SELECT a.value->>'state' FROM assertion a WHERE "
            "a.subject_kind = 'storyline' AND a.subject_id = s.id::text AND a.predicate = 'state' "
            "AND a.provenance = 'playbook' AND a.valid_to IS NULL ORDER BY a.recorded_at DESC LIMIT 1) "
            "FROM storyline s WHERE s.id = %s",
            (uuid.UUID(storyline_id),),
        )
    ).fetchone()
    return Snap(row[1], row[0]) if row else None


async def write(
    conn: AsyncConnection,
    *,
    storyline_id: str,
    kind: str,
    reason: str,
    decided_by: str,
    item_id: str | None = None,
    event_id: str | None = None,
    storyline_event_id: str | None = None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    evidence: dict[str, Any] | None = None,
) -> str:
    """One change row. `reason` is a code (`code(...)`)."""
    assert kind in KINDS and CODE.fullmatch(reason), (kind, reason)
    row = await (
        await conn.execute(
            "INSERT INTO storyline_change (storyline_id, item_id, event_id, storyline_event_id, kind, "
            "before, "
            "after, reason, evidence, decided_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "RETURNING id::text",
            (
                uuid.UUID(storyline_id),
                uuid.UUID(item_id) if item_id else None,
                uuid.UUID(event_id) if event_id else None,
                uuid.UUID(storyline_event_id) if storyline_event_id else None,
                kind,
                Jsonb(before) if before is not None else None,
                Jsonb(after) if after is not None else None,
                reason,
                Jsonb(evidence) if evidence is not None else None,
                decided_by,
            ),
        )
    ).fetchone()
    assert row is not None
    return row[0]


async def mark_undone(
    conn: AsyncConnection, storyline_event_id: str, now: datetime, by: str
) -> list[tuple[str, str, dict[str, Any] | None]]:
    """The changes this storyline event made are taken back: marked, never deleted. (id, kind, after) of
    each."""
    rows = await (
        await conn.execute(
            "UPDATE storyline_change SET undone_at = %s, undone_by = %s WHERE storyline_event_id = %s "
            "AND undone_at IS NULL RETURNING id::text, kind, after, recorded_at",
            (now, by, uuid.UUID(storyline_event_id)),
        )
    ).fetchall()
    rows.sort(key=lambda r: r[3])
    return [(r[0], r[1], r[2]) for r in rows]
