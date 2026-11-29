"""The open list: what an item may continue, built before the extraction call so the model can name it
(V017-DESIGN 2.2.4). The model chooses among at most eight slots, `o1` ... `o8`; it never writes an id.

Only structure puts a storyline on the list, in this order:
1. **the same thread**: a storyline with an event from another item of the item's thread;
2. **a known key, looked up backwards**: a key a storyline's entity already holds, found word for word and
   whole in this item's chunks (the check `domain.gate.appears` makes of a key). No label word is
   read: the key is already known.
Within each group the most recently updated storyline comes first. A storyline that is over (its state is
terminal in its playbook) is not offered.

Each entry describes the storyline's open commitment: the kind of the event that opened the pending move (a
request that nothing has settled), else its last event, and who owes the next move.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from pisa.brain.extraction import OPEN_SLOTS, InOpen
from pisa.domain.gate import appears
from pisa.domain.playbooks import CATALOG, is_terminal
from pisa.services import storylines

OPEN_DAYS = storylines.OPEN_DAYS
KEYS_SHOWN = 3


@dataclass(frozen=True)
class Opened:
    """The entries shown to the model, and the storyline each slot stands for (slot -> storyline id)."""

    entries: tuple[InOpen, ...] = ()
    storylines: dict[str, str] = field(default_factory=dict)


def short(item_id: str) -> str:
    """The short reference of an item the model sees (16 hex characters of its id)."""
    return uuid.UUID(item_id).hex[:16]


def commitment_kind(kinds: Sequence[str]) -> str:
    """The kind of the event that opened the pending move: the last request that nothing settled since, else
    the last event."""
    open_kind = ""
    for kind in kinds:
        base = CATALOG.kinds.get(kind)
        if base is not None and base.request == "opens":
            open_kind = kind
        elif base is not None and base.request == "settles":
            open_kind = ""
    return open_kind or (kinds[-1] if kinds else "")


async def build(
    conn: AsyncConnection, *, item: str, source: str, thread: str | None, sent: datetime, text: str
) -> Opened:
    """The open list of the item `item` (a `source_item` id) whose chunks read `text`."""
    horizon = sent - timedelta(days=OPEN_DAYS)
    rows = await (
        await conn.execute(
            "SELECT s.id::text, s.entity_id::text, s.updated_at, "
            "EXISTS (SELECT 1 FROM storyline_event se JOIN source_item i ON i.id = se.item_id "
            "WHERE se.storyline_id = s.id AND se.undone_at IS NULL AND i.source = %s AND i.thread_ref = %s "
            "AND i.id <> %s) FROM storyline s WHERE s.state IN ('open', 'waiting') AND s.updated_at > %s "
            "ORDER BY s.updated_at DESC, s.id",
            (source, thread, uuid.UUID(item), horizon),
        )
    ).fetchall()
    entities = [e for _, e, _, _ in rows if e]
    held: dict[str, list[tuple[str, str]]] = {}
    for entity_id, kind, verbatim in await (
        await conn.execute(
            "SELECT entity_id::text, key_kind, verbatim_source FROM entity_key "
            "WHERE entity_id = ANY(%s::uuid[]) "
            "ORDER BY created_at, value",
            (entities,),
        )
    ).fetchall():
        held.setdefault(entity_id, []).append((kind, verbatim))
    same: list[tuple[str, str | None]] = []
    named: list[tuple[str, str | None]] = []
    for sid, entity, _, in_thread in rows:
        if thread is not None and in_thread:
            same.append((sid, entity))
        elif entity and any(appears(value, text) for _, value in held.get(entity, ())):
            named.append((sid, entity))
    entries: list[InOpen] = []
    slots: dict[str, str] = {}
    for sid, entity in [*same, *named]:
        if len(entries) >= OPEN_SLOTS:
            break
        got = await storylines.read(conn, sid)
        if got is None or got.replay.state is None or is_terminal(got.playbook, got.replay.state):
            continue
        carrier = next(
            (
                got.rows[e.id]
                for e in reversed(got.events)
                if e.kind == commitment_kind([x.kind for x in got.events])
            ),
            None,
        )
        owes = (
            "owner"
            if got.plan.next_action not in ("none", "wait")
            else "other"
            if got.plan.waiting_on != "none"
            else "none"
        )
        slot = f"o{len(entries) + 1}"
        entries.append(
            InOpen(
                slot,
                got.playbook,
                got.replay.state,
                commitment_kind([e.kind for e in got.events]),
                owes,
                tuple(held.get(entity or "", ())[:KEYS_SHOWN]),
                short(str(carrier["item_id"])) if carrier and carrier.get("item_id") else "",
            )
        )
        slots[slot] = sid
    return Opened(tuple(entries), slots)
