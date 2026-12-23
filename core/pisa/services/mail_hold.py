"""Mail a signed mail erase takes and has not finished with is not read (E1: the erase against pisa's readers
of mail). Every background reader leaves it out of what it selects, before any model call, and asks again in
the transaction that writes what it read.

And the erase floor, which outlives the job: the newest cutoff of any finished mail erase. The sync stores no
mail older than it, whoever fetched it. When that instant is inside a day (erase everything), a message with a
date and no time can't be compared with it, so the floor also keeps the ids of the mail erased of that day.
Nothing here starts a deletion, and nothing lowers or clears the floor."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import LiteralString
from zoneinfo import ZoneInfo

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from pisa.db.settings import delete_setting, get_setting, set_setting
from pisa.domain import erase as rules

# app_settings: {"at": instant}, and when that is inside a day, "day" and "day_ids": message ids, no address
# and no text
FLOOR_KEY = "mail_erase_floor"
# app_settings: {"day", "ids"}: the ids a running erase has taken of its floor's day, until it finishes
NOTED_KEY = "mail_erase_floor_day"

_LIVE: LiteralString = "FROM erase_jobs ej WHERE ej.family = 'mail' AND ej.state IN ('queued', 'running')"


def taken(mail: LiteralString) -> LiteralString:
    """The SQL condition "a live mail erase takes this mail" for the `email_messages` row aliased `mail`:
    sent before the erase's cutoff (the date's first instant in its zone, never later than the moment they
    asked: `domain.erase.at`)."""
    return (
        f"EXISTS (SELECT 1 {_LIVE} AND {mail}.sent_at < least(ej.before::timestamp AT TIME ZONE ej.tz, "
        "ej.created_at + interval '1 microsecond'))"
    )


async def live(conn: AsyncConnection) -> bool:
    """A mail erase is signed and not finished: for a reader that moves a watermark over the mail, which then
    waits rather than pass the mail it leaves out."""
    row = await (await conn.execute("SELECT EXISTS (SELECT 1 " + _LIVE + ")")).fetchone()
    return bool(row and row[0])


async def held(conn: AsyncConnection, message_id: str) -> bool:
    """Nothing may be kept from this mail: it is gone, or a live mail erase takes it. Asked in the writing
    transaction, the mail's row is share-locked, so the erase's delete of it waits for that write."""
    row = await (
        await conn.execute(
            "SELECT " + taken("m") + " FROM email_messages m WHERE m.id = %s FOR SHARE OF m",  # noqa: S608
            (message_id,),
        )
    ).fetchone()
    return row is None or bool(row[0])


async def any_held(conn: AsyncConnection, message_ids: list[str]) -> bool:
    """`held` for any of them: for one write made from several mails."""
    for message_id in message_ids:
        if await held(conn, message_id):
            return True
    return False


@dataclass(frozen=True)
class Floor:
    at: datetime  # mail sent before this instant was erased
    day: date | None = None  # `at`'s day in their zone, when `at` is inside it
    day_ids: frozenset[str] = frozenset()  # the mail erased of that day

    def takes(self, ref: str, sent_at: datetime, sent_day: date | None) -> bool:
        """Whether this message was erased. `sent_day`: the day of one with a date and no time."""
        if sent_day is not None and sent_day == self.day:
            return ref in self.day_ids
        return sent_at < self.at


def day_inside(cut: datetime, tz: str) -> date | None:
    """The day in their zone that `cut` falls inside (None: it is a day's first instant)."""
    day = cut.astimezone(ZoneInfo(tz)).date()
    return None if cut == rules.cutoff(day, tz) else day


async def floor(conn: AsyncConnection) -> Floor | None:
    """None: no mail erase ever finished."""
    saved = await get_setting(conn, FLOOR_KEY)
    if not isinstance(saved, dict):
        return None
    day = saved.get("day")
    return Floor(
        datetime.fromisoformat(saved["at"]),
        date.fromisoformat(day) if day else None,
        frozenset(saved.get("day_ids") or ()),
    )


async def _noted(conn: AsyncConnection, day: date | None) -> frozenset[str]:
    saved = await get_setting(conn, NOTED_KEY)
    if day is None or not isinstance(saved, dict) or saved.get("day") != day.isoformat():
        return frozenset()
    return frozenset(saved.get("ids") or ())


async def note_day(conn: AsyncConnection, day: date, ids: list[str]) -> None:
    """A mail erase takes these messages of its floor's day: written in the transaction that deletes them."""
    if ids:
        noted = sorted(await _noted(conn, day) | set(ids))
        await set_setting(conn, NOTED_KEY, Jsonb({"day": day.isoformat(), "ids": noted}))


async def raise_floor(conn: AsyncConnection, cut: datetime, tz: str) -> None:
    """A mail erase of what was sent before `cut` finished; an older one never lowers the floor. The ids noted
    of its day join the floor's, or replace an older day's. Called in that erase's last transaction only
    (erase jobs run one at a time)."""
    held = await floor(conn)
    day = day_inside(cut, tz)
    if held is not None and held.day is None and day is not None and day_inside(held.at, tz) == day:
        day = None  # what the floor took of that day isn't known (backfilled): its date-only mail stays out
    ids = await _noted(conn, day)
    await delete_setting(conn, NOTED_KEY)
    if held is not None and day is not None and held.day == day:
        ids, cut = ids | held.day_ids, max(cut, held.at)
    elif held is not None and cut <= held.at:
        return
    value: dict[str, object] = {"at": cut.isoformat()}
    if day is not None:
        value |= {"day": day.isoformat(), "day_ids": sorted(ids)}
    await set_setting(conn, FLOOR_KEY, Jsonb(value))
