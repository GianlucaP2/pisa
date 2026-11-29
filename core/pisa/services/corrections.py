"""The owner's corrections, as assertions with the owner as source.

A correction is the owner's own instruction to Pisa ("this was not a task", "not this sender", "I took that
back"), not data read from a source: so it is an `assertion` of source `owner` (`source_items.OWNER_SOURCE`,
reserved: no adapter has the name), kept across a disconnect and past the 30 days that take source text, and
deleted only by the owner's own erase. It holds codes and ids and, at most, the owner's own typed words
(`NOTE_MAX` characters), never a quote of anything a source said.

The row (design: subject the event, the item or the storyline; predicate `correction`):
`value` = {reason, was, now, sender_rule, note, change}; `source_ref` = the item, so the link survives the
event row; `quote` NULL. A later correction of the same subject supersedes the earlier (`superseded_by`):
nothing is erased.
"""

import uuid
from datetime import datetime
from typing import Any, Literal

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from pisa.domain.errors import PisaError
from pisa.services.source_items import OWNER_SOURCE
from pisa.services.storyline_changes import CODE

NOTE_MAX = 200
SUBJECTS = ("item_event", "item", "storyline")
SenderAction = Literal["mute", "never_task"]


async def write(
    conn: AsyncConnection,
    *,
    subject_kind: str,
    subject_id: str,
    reason: str,
    at: datetime,
    was: dict[str, str] | None = None,
    now_: dict[str, str] | None = None,
    sender_rule: tuple[str, SenderAction] | None = None,
    note: str | None = None,
    item_id: str | None = None,
    change_id: str | None = None,
) -> str:
    """Record a correction; its assertion id. `reason`: a code. `was`/`now_`: codes
    ({kind, status, playbook}).
    `sender_rule`: (brand, action). `note`: the owner's own words, at most `NOTE_MAX` characters."""
    if subject_kind not in SUBJECTS:
        raise PisaError("validation_failed", f"A correction is about one of {SUBJECTS}.", "Fix the subject")
    if not CODE.fullmatch(reason):
        raise PisaError("validation_failed", "A correction's reason is a code.", "Use a code")
    if note is not None and len(note) > NOTE_MAX:
        raise PisaError("validation_failed", f"A note is at most {NOTE_MAX} characters.", "Shorten it")
    value: dict[str, Any] = {
        "reason": reason,
        "was": was,
        "now": now_,
        "sender_rule": {"brand": sender_rule[0], "action": sender_rule[1]} if sender_rule else None,
        "note": note,
        "change": change_id,
    }
    row = await (
        await conn.execute(
            "INSERT INTO assertion (subject_kind, subject_id, predicate, value, valid_from, provenance, "
            "confidence, source, source_ref, quote) VALUES (%s, %s, 'correction', %s, %s, 'owner', 1.0, %s, "
            "%s, NULL) RETURNING id::text",
            (subject_kind, subject_id, Jsonb(value), at, OWNER_SOURCE, item_id),
        )
    ).fetchone()
    assert row is not None
    await conn.execute(
        "UPDATE assertion SET valid_to = GREATEST(valid_from, %s), superseded_by = %s "
        "WHERE subject_kind = %s "
        "AND subject_id = %s AND predicate = 'correction' AND source = %s AND valid_to IS NULL AND id <> %s",
        (at, uuid.UUID(row[0]), subject_kind, subject_id, OWNER_SOURCE, uuid.UUID(row[0])),
    )
    return row[0]
