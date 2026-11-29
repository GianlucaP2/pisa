"""The changes Pisa proposes for a task (the re-triage's: it is over, void, waiting for someone else, or no
task under the storylines' rules), for the app to show and the user to accept (contract 2.7).

A proposal is a `proposed_change` assertion on the task. Nothing changes until `accept`; the task and its
reason are all the app needs, and the logs carry ids only."""

import uuid
from datetime import datetime
from typing import Any

from psycopg import AsyncConnection

from pisa.domain.errors import PisaError
from pisa.services import storylines
from pisa.services.storylines import OwnerContext


def _not_found(proposal_id: str) -> PisaError:
    return PisaError(
        "not_found", f"There is no open proposal with id {proposal_id[:40]!r}.", "Refresh the proposals"
    )


async def list_open(conn: AsyncConnection) -> list[dict[str, Any]]:
    """The proposals still waiting, oldest first, each with the id of the task it is for and the reason
    (`void`, `waits`, `fulfilled`, `not_a_task`; an unknown one is shown as "check this")."""
    rows = await (
        await conn.execute(
            "SELECT a.id::text, a.subject_id, a.value->>'reason', a.valid_from FROM assertion a "
            "JOIN tasks t ON t.id::text = a.subject_id AND t.status = 'open' "
            "WHERE a.subject_kind = 'task' AND a.predicate = 'proposed_change' AND a.valid_to IS NULL "
            "ORDER BY a.valid_from, a.id"
        )
    ).fetchall()
    return [{"id": r[0], "task_id": r[1], "reason": r[2] or "", "created_at": r[3]} for r in rows]


async def accept(
    conn: AsyncConnection, proposal_id: str, now: datetime, owner: OwnerContext
) -> tuple[str, str]:
    """The user's yes: the task changes (`storylines.accept_proposal`). Returns (task id, reason). Said twice,
    it answers the same again and changes nothing more. 404 `not_found` for an id Pisa never proposed;
    400 `validation_failed` for a proposal its task has moved past."""
    try:
        uuid.UUID(proposal_id)
    except ValueError:
        raise _not_found(proposal_id) from None
    row = await (
        await conn.execute(
            "SELECT subject_id, value->>'reason', valid_to IS NULL FROM assertion WHERE id = %s "
            "AND subject_kind = 'task' AND predicate = 'proposed_change'",
            (uuid.UUID(proposal_id),),
        )
    ).fetchone()
    if row is None:
        raise _not_found(proposal_id)
    task_id, reason, open_ = row
    if not open_:
        said = await (
            await conn.execute(
                "SELECT 1 FROM assertion WHERE subject_kind = 'task' AND subject_id = %s "
                "AND predicate = 'owner_decision' AND value->>'accepted' = %s",
                (task_id, proposal_id),
            )
        ).fetchone()
        if said is None:
            raise _not_found(proposal_id)  # turned down, or ended
        return task_id, reason or ""
    if not await storylines.accept_proposal(conn, proposal_id, now, owner):
        raise PisaError(
            "validation_failed",
            "This change no longer fits the task: it has moved on.",
            "Refresh the proposals",
        )
    return task_id, reason or ""
