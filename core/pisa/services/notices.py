"""The notices the user can see and cancel (contract 2.6, `GET`/`DELETE /v1/notices`).

A notice is something Pisa means to say to them and has not yet: a stored notification not yet delivered
(`queued`), one held by quiet mode (`held`), or an alert their phone holds itself (`scheduled_on_phone`, the
`pisa.notify` schedule). Cancelling one stops only the message: never the task, event or reminder behind it.

- A queued or held row is closed as never delivered (`delivered_via` `none`) and marked `cancelled_at`; the
  dispatcher and the quiet release skip it, the 03:30 prune removes it later.
- An alert the phone holds is muted (`notice_mutes`): the next schedule leaves it out, so the phone gets a
  `pisa.notify.cancel` for it, and a notice the server would send for it is stored already cancelled.
- A notice that already reached them: 409 `notice_delivered`.

Nothing here logs a text: ids and counts only.
"""

import base64
import binascii
import uuid
from datetime import datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from pisa.domain import phone_notify as rules
from pisa.domain.errors import PisaError
from pisa.domain.owner import Owner
from pisa.logging import get_logger
from pisa.services import guardian, phone_notify

State = Literal["pending", "held", "scheduled", "all"]
LOCAL = "local:"
LIMIT_DEFAULT, LIMIT_MAX = 50, 200
MUTE_KEPT = timedelta(days=1)  # a mute stays a day past its alert's moment, then goes
_log = get_logger("pisa.notices")
# a phone alert as a notice kind: a reminder or a task is a reminder; an event or the time to leave, an alert
_LOCAL_KIND = {"reminder": "reminder", "task": "reminder", "calendar": "alert", "leave": "alert"}
_LOCAL_SOURCE = {"rem": "reminder", "task": "task", "cal": "event", "leave": "trip"}


def _not_found() -> PisaError:
    return PisaError("not_found", "There is no such notice.", "Use an id from GET /v1/notices")


def _source(local_id: str | None, check_in_id: uuid.UUID | None) -> dict[str, str] | None:
    """What a notice is about: a reminder or task by its id, an event or a trip by the phone's own id for it,
    or a check-in."""
    if local_id:
        prefix, _, rest = local_id.partition("-")
        kind = _LOCAL_SOURCE.get(prefix)
        if kind in ("reminder", "task"):
            try:
                return {"kind": kind, "id": str(uuid.UUID(rest))}
            except ValueError:
                return None
        if kind:
            return {"kind": kind, "id": local_id}
    if check_in_id is not None:
        return {"kind": "check_in", "id": str(check_in_id)}
    return None


def _stamp(value: datetime, tz: ZoneInfo) -> str:
    return value.astimezone(tz).isoformat()


def _offset(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        offset = int(base64.urlsafe_b64decode(cursor.encode()).decode())
    except (ValueError, binascii.Error):
        offset = -1
    if offset < 0:
        raise PisaError(
            "validation_failed", "That cursor is not one this server gave.", "Start from the first page"
        )
    return offset


def _cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(str(offset).encode()).decode()


async def _stored(conn: AsyncConnection, state: State, tz: ZoneInfo) -> list[dict[str, Any]]:
    """The queued and held notifications, not delivered and not cancelled."""
    want = {"pending": ("queued",), "held": ("held",), "all": ("queued", "held")}.get(state, ())
    if not want:
        return []
    rows = await (
        await conn.execute(
            "SELECT id, kind, text, priority, device_id, created_at, delivered_via, "
            "coalesce(not_before, local_at, event_at, queued_at), local_id, check_in_id FROM notifications "
            "WHERE cancelled_at IS NULL AND delivered_at IS NULL AND (delivered_via IS NULL "
            "OR delivered_via = 'held') ORDER BY queued_at, id"
        )
    ).fetchall()
    out: list[dict[str, Any]] = []
    for ident, kind, text, priority, device, created, via, fire, local_id, check_in in rows:
        notice_state = "held" if via == "held" else "queued"
        if notice_state not in want:
            continue
        out.append(
            {
                "id": str(ident), "kind": kind, "text": text, "priority": priority, "state": notice_state,
                "fire_at": fire, "device_id": str(device) if device else None,
                "created_at": _stamp(created, tz), "source": _source(local_id, check_in),
            }
        )  # fmt: skip
    return out


async def _on_phone(conn: AsyncConnection, now: datetime, owner: Owner, tz: ZoneInfo) -> list[dict[str, Any]]:
    """The alerts the phone holds: what the server wants it to hold (`phone_notify.desired`) and sent it."""
    held = {
        r[0]: (r[1], r[2])
        for r in await (
            await conn.execute(
                "SELECT id, device_id, updated_at FROM device_notify_items WHERE kind <> 'region' "
                "AND state IN ('sent', 'scheduled') ORDER BY updated_at"
            )
        ).fetchall()
    }  # the newest device's row wins for an id
    wanted, _ = await phone_notify.desired(conn, now, owner, details=True)
    out: list[dict[str, Any]] = []
    for item in wanted:
        if item.id not in held:
            continue
        out.append(
            {
                "id": LOCAL + item.id, "kind": _LOCAL_KIND[item.kind], "text": item.body or item.title,
                "priority": "normal", "state": "scheduled_on_phone", "fire_at": item.fire_at,
                "device_id": str(held[item.id][0]), "created_at": None, "source": _source(item.id, None),
            }
        )  # fmt: skip
    return out


async def list_notices(
    pool: AsyncConnectionPool,
    owner: Owner,
    now: datetime,
    *,
    state: State = "pending",
    limit: int = LIMIT_DEFAULT,
    cursor: str | None = None,
) -> dict[str, Any]:
    """What waits to reach the user, soonest first: `pending` (queued), `held` (by quiet mode), `scheduled`
    (on the phone) or `all`. A page of `limit` (at most `LIMIT_MAX`) after `cursor`."""
    start = _offset(cursor)
    limit = max(1, min(limit, LIMIT_MAX))
    tz = ZoneInfo(owner.tz)
    async with pool.connection() as conn:
        found = await _stored(conn, state, tz)
        if state in ("scheduled", "all"):
            found += await _on_phone(conn, now, owner, tz)
    found.sort(key=lambda n: (n["fire_at"], n["id"]))
    page = [{**n, "fire_at": _stamp(n["fire_at"], tz)} for n in found[start : start + limit]]
    more = start + limit < len(found)
    return {"notices": page, "next_cursor": _cursor(start + limit) if more else None}


async def cancel(conn: AsyncConnection, notice_id: str, now: datetime) -> None:
    """Cancel one notice, in the caller's transaction. 404 `not_found`; 409 `notice_delivered` once it reached
    them. A repeat of a cancel that went through is a no-op."""
    if notice_id.startswith(LOCAL):
        await _cancel_on_phone(conn, notice_id.removeprefix(LOCAL), now)
        return
    try:
        ident = uuid.UUID(notice_id)
    except ValueError:
        raise _not_found() from None
    row = await (
        await conn.execute(
            "SELECT delivered_via, delivered_at, cancelled_at FROM notifications WHERE id = %s FOR UPDATE",
            (ident,),
        )
    ).fetchone()
    if row is None:
        raise _not_found()
    via, delivered_at, cancelled_at = row
    if cancelled_at is not None:
        return
    if delivered_at is not None or via not in (None, "held"):
        raise PisaError(
            "notice_delivered",
            "That notice already reached you, so it can't be cancelled.",
            "Nothing to do: it was delivered",
        )
    await conn.execute(
        "UPDATE notifications SET delivered_via = 'none', delivered_at = %s, cancelled_at = %s WHERE id = %s",
        (now, now, ident),
    )
    await guardian.delivered(conn, f"notification:{ident}", "none", now)  # never out
    _log.info("notice_cancelled", notice_id=str(ident), where="server")


async def _cancel_on_phone(conn: AsyncConnection, local_id: str, now: datetime) -> None:
    if not rules.valid_id(local_id):
        raise _not_found()
    await conn.execute("DELETE FROM notice_mutes WHERE fire_at < %s", (now - MUTE_KEPT,))
    if await (await conn.execute("SELECT 1 FROM notice_mutes WHERE id = %s", (local_id,))).fetchone():
        return
    row = await (
        await conn.execute(
            "SELECT fire_at FROM device_notify_items WHERE id = %s AND kind <> 'region' "
            "AND state IN ('sent', 'scheduled') ORDER BY updated_at DESC LIMIT 1",
            (local_id,),
        )
    ).fetchone()
    if row is None:
        raise _not_found()
    if row[0] is not None and row[0] <= now:
        raise PisaError(
            "notice_delivered",
            "That notice already reached you, so it can't be cancelled.",
            "Nothing to do: it was delivered",
        )
    await conn.execute(
        "INSERT INTO notice_mutes (id, fire_at) VALUES (%s, %s) ON CONFLICT (id) DO NOTHING",
        (local_id, row[0]),
    )
    # the phone's schedule is synced from this channel: the next plan sends the cancel frame
    await conn.execute("SELECT pg_notify(%s, %s)", (phone_notify.NOTIFY_CHANNEL, "notice_mutes"))
    _log.info("notice_cancelled", notice_id=local_id, where="phone")
