"""Google Calendar as a CalendarSource over Google's Calendar MCP server (scope calendar.readonly).

Tools:
- list_calendars → calendars[] (id, summary, summaryOverride, selected, deleted, accessRole)
- list_events(calendarId, startTime, endTime, timeZone, pageSize ≤ 250, pageToken, orderBy) → events[],
  nextPageToken

The server has no sync token: every poll reads the whole window, and `EventChanges.next_sync_token` is always
None, so the sync takes each read as a full one (it replaces the calendar's events, so a cancelled event
simply is not listed any more). The output has no `iCalUID`, `etag` or `extendedProperties`: `ical_uid` is
None, and `made_by_pisa` and `outside` are False here (Pisa's own record of what it wrote says it).
"""

import hashlib
import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from psycopg_pool import AsyncConnectionPool

from pisa.connectors.google.calendar import parse_event
from pisa.connectors.google.errors import ConnectorError
from pisa.connectors.google.mcp import McpClient
from pisa.domain.calendar import CalendarEvent, CalendarInfo, EventChanges
from pisa.domain.owner import Owner
from pisa.logging import get_logger

_log = get_logger("pisa.calendar_mcp")

PAGE_SIZE = 250  # list_events' maximum
PAGES_MAX = 20  # a window of 31 days never comes near it
_EVENT_TYPES = {
    "DEFAULT": "default",
    "OUT_OF_OFFICE": "outOfOffice",
    "FOCUS_TIME": "focusTime",
    "FROM_GMAIL": "fromGmail",
    "BIRTHDAY": "birthday",
    "WORKING_LOCATION": "workingLocation",
}


def _moment(value: Any) -> dict[str, str]:
    """A start or an end as Calendar REST writes it: {dateTime} or {date}."""
    if isinstance(value, dict):
        return {k: str(v) for k, v in value.items() if k in ("dateTime", "date") and v}
    text = str(value or "")
    return {"dateTime": text} if "T" in text else {"date": text} if text else {}


def google_shape(item: dict[str, Any]) -> dict[str, Any]:
    """An MCP event as an item of Calendar REST's `events.list`, for `calendar.parse_event`."""
    shaped = dict(item)
    shaped["summary"] = item.get("summary") or item.get("title")
    shaped["start"] = _moment(item.get("start"))
    shaped["end"] = _moment(item.get("end") or item.get("start"))
    kind = item.get("eventType")
    if isinstance(kind, str):
        shaped["eventType"] = _EVENT_TYPES.get(kind, kind)
    shaped["status"] = str(item.get("status") or "confirmed").lower()
    for key in ("iCalUID", "extendedProperties"):
        shaped.pop(key, None)  # never read from here: Pisa's own record says what it made
    return shaped


class McpCalendarSource:
    def __init__(self, client: McpClient, *, owner: Owner) -> None:
        self._client = client
        self._owner = owner

    async def calendars(self) -> list[CalendarInfo]:
        found: list[CalendarInfo] = []
        page: str | None = None
        for _ in range(PAGES_MAX):
            body = await self._client.call("list_calendars", {"pageToken": page} if page else {})
            for item in body.get("calendars") or body.get("items") or []:
                if isinstance(item, dict) and item.get("id") and item.get("selected") is not False:
                    if item.get("deleted"):
                        continue
                    name = item.get("summaryOverride") or item.get("summary") or item.get("id")
                    role = item.get("accessRole")
                    found.append(CalendarInfo(str(item["id"]), str(name), str(role) if role else None))
            page = body.get("nextPageToken") or None
            if not page:
                break
        return found

    async def events(
        self, calendar_id: str, *, sync_token: str | None, time_min: datetime, time_max: datetime
    ) -> EventChanges:
        """The whole window (the sync token is never used: there is none)."""
        events: list[CalendarEvent] = []
        page: str | None = None
        for _ in range(PAGES_MAX):
            arguments: dict[str, Any] = {
                "calendarId": calendar_id,
                "startTime": time_min.isoformat(),
                "endTime": time_max.isoformat(),
                "timeZone": str(self._owner.zone),
                "pageSize": PAGE_SIZE,
                "orderBy": "startTime",
            }
            if page:
                arguments["pageToken"] = page
            body = await self._client.call("list_events", arguments)
            for item in body.get("events") or body.get("items") or []:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                try:
                    events.append(parse_event(calendar_id, google_shape(item), self._owner.zone))
                except (KeyError, ValueError, TypeError):
                    raise ConnectorError("Google Calendar returned an event Pisa could not read.") from None
            page = body.get("nextPageToken") or None
            if not page:
                break
        return EventChanges(tuple(events), None)


# --- writes -------------------------------------------------------------------------------------------
#
# Tools (UNVERIFIED argument names, from Google's reference of 29 Nov 2026):
# - get_event(calendarId, eventId) → the event
# - create_event(calendarId, summary, startTime, endTime, timeZone, location?, recurrence[]?,
#   notificationLevel) → the event (no client-chosen id)
# - update_event(calendarId, eventId, startTime?, endTime?, timeZone?, status?, notificationLevel) → the event
# - delete_event(calendarId, eventId, notificationLevel)
# There is no documented etag or If-Match: a write reads the event again first and refuses (412) when its
# version is not the one Pisa read: Google's own etag when the event carries one, else a derived version (a
# hash of `updated`, start, end, status and attendees). When the tool's input schema names an `etag`
# argument, Google's own etag is sent with the write too (never the derived one, which Google doesn't know);
# otherwise a small race window remains between that read and the write. There is no private property
# either: what Pisa made, and that outside text was behind it, is in Pisa's ledger (`google_pisa_event`), not
# in the event. A create's row (`made = 'create'`) holds Google's id only from Google's answer to Pisa's own
# create, so it is the one proof that an event is Pisa's to delete: a lost answer is never guessed back by a
# title and a start (that could be the user's own event), the retry says Google may hold it instead.

NOTIFICATION_LEVEL = {
    "all": "ALL",
    "none": "NONE",
}  # `sendUpdates` → `notificationLevel` (NONE, EXTERNAL_ONLY, ALL)
PISA_TAG, ACTION_TAG, OUTSIDE_TAG = (
    "pisa",
    "pisa_action",
    "pisa_outside",
)  # the REST body's private properties
CHANGED = "The event changed in Google Calendar meanwhile."
UNSURE = "Google Calendar may already hold this event: check the calendar before asking again."  # logs


def version(event: dict[str, Any] | None) -> str | None:
    """The event's derived version, standing for the etag the server doesn't give: it changes whenever its
    `updated`, start, end, status or attendees do."""
    if event is None:
        return None
    if isinstance(event.get("etag"), str) and event["etag"] and not event["etag"].startswith("v:"):
        return str(event["etag"])  # Google's own
    attendees = sorted(
        (str(a.get("email") or ""), str(a.get("responseStatus") or ""))
        for a in event.get("attendees") or []
        if isinstance(a, dict)
    )
    seen = {
        "updated": event.get("updated"), "start": _moment(event.get("start")),
        "end": _moment(event.get("end")), "status": str(event.get("status") or "confirmed").lower(),
        "attendees": attendees,
    }  # fmt: skip
    return "v:" + hashlib.sha256(json.dumps(seen, sort_keys=True).encode()).hexdigest()[:24]


def _when(value: dict[str, Any]) -> str:
    return str(value.get("dateTime") or value.get("date") or "")


def _level(send_updates: str) -> str:
    level = NOTIFICATION_LEVEL.get(send_updates)
    if level is None:
        raise ConnectorError(f"Google Calendar can't notify people the way {send_updates!r} asks.")
    return level


class McpCalendarWriter:
    """`CalendarWriter` over Google's Calendar MCP server, with Pisa's ledger of the events it writes."""

    def __init__(
        self,
        client: McpClient,
        pool: AsyncConnectionPool,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._client = client
        self._pool = pool
        self._clock = clock

    async def _get(self, calendar_id: str, event_id: str) -> dict[str, Any] | None:
        try:
            body = await self._client.call("get_event", {"calendarId": calendar_id, "eventId": event_id})
        except ConnectorError as exc:
            if exc.status in (404, 410) or "not found" in exc.message.lower():
                return None
            raise
        inner = body.get("event")
        item: dict[str, Any] = inner if isinstance(inner, dict) else body
        return item if item.get("id") else None

    @staticmethod
    def _shaped(item: dict[str, Any]) -> dict[str, Any]:
        """The event as Calendar REST gives it, its etag the derived version."""
        shaped = google_shape(item)
        shaped["etag"] = version(shaped)
        return shaped

    async def event(self, calendar_id: str, event_id: str) -> dict[str, Any] | None:
        item = await self._get(calendar_id, event_id)
        return None if item is None else self._shaped(item)

    async def _unchanged(self, calendar_id: str, event_id: str, etag: str | None) -> dict[str, Any]:
        """The event read again just before a write: refused (412, as an If-Match would be) when its version
        is not the one Pisa read."""
        live = await self.event(calendar_id, event_id)
        if live is None:
            raise ConnectorError("The event is no longer in Google Calendar.", 404)
        if etag is not None and live["etag"] != etag:
            _log.info("calendar_mcp_changed_meanwhile")
            raise ConnectorError(CHANGED, 412)
        return live

    # --- the ledger ---------------------------------------------------------------------------------------

    async def _ledger(self, approval_id: uuid.UUID) -> tuple[bool, str | None]:
        """(the row was there already, its event id)."""
        async with self._pool.connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT event_id FROM google_pisa_event WHERE approval_id = %s", (approval_id,)
                )
            ).fetchone()
        return (row is not None, row[0] if row else None)

    async def _note(
        self, approval_id: uuid.UUID, calendar_id: str, title: str, start: str, outside: bool
    ) -> None:
        """The create's row, committed before the call: a crash after Google made the event leaves it here."""
        async with self._pool.connection() as conn:
            await conn.execute(
                "INSERT INTO google_pisa_event (approval_id, calendar_id, title, starts_at, outside, "
                "created_at) VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (approval_id) DO NOTHING",
                (approval_id, calendar_id, title, start or None, outside, self._clock()),
            )

    async def _forget(self, approval_id: uuid.UUID) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "DELETE FROM google_pisa_event WHERE approval_id = %s AND event_id IS NULL", (approval_id,)
            )

    async def _complete(self, approval_id: uuid.UUID, event_id: str, *, outside: bool = False) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "UPDATE google_pisa_event SET event_id = %s, completed_at = %s, outside = outside OR %s "
                "WHERE approval_id = %s",
                (event_id, self._clock(), outside, approval_id),
            )

    async def _tag(self, calendar_id: str, event_id: str, body: dict[str, Any]) -> None:
        """A move's private properties, kept in the ledger: the event is Pisa's, and the outside mark."""
        private = ((body.get("extendedProperties") or {}).get("private")) or {}
        action = private.get(ACTION_TAG)
        if private.get(PISA_TAG) != "1" or not action:
            return
        try:
            approval_id = uuid.UUID(str(action))
        except ValueError:
            return
        async with self._pool.connection() as conn:
            await conn.execute(
                "INSERT INTO google_pisa_event (approval_id, calendar_id, event_id, title, outside, "
                "created_at, completed_at, made) VALUES (%s, %s, %s, '', %s, %s, %s, 'move') "
                "ON CONFLICT (approval_id) DO UPDATE SET event_id = EXCLUDED.event_id, "
                "outside = google_pisa_event.outside OR EXCLUDED.outside",
                (
                    approval_id,
                    calendar_id,
                    event_id,
                    private.get(OUTSIDE_TAG) == "1",
                    self._clock(),
                    self._clock(),
                ),
            )

    async def made(self, calendar_id: str, event_id: str) -> bool:
        """The ledger proves Pisa created this event: a create's row holds its id, from Google's answer to
        Pisa's own `create_event` (a moved event of the user's is never one)."""
        async with self._pool.connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT 1 FROM google_pisa_event WHERE made = 'create' AND calendar_id = %s "
                    "AND event_id = %s",
                    (calendar_id, event_id),
                )
            ).fetchone()
        return row is not None

    async def _versioned(self, tool: str, arguments: dict[str, Any], live: dict[str, Any]) -> dict[str, Any]:
        """Google's own etag of the event read just before, with the write, when the tool takes one."""
        etag = live.get("etag")
        if (
            isinstance(etag, str)
            and etag
            and not etag.startswith("v:")
            and await self._client.accepts(tool, "etag")
        ):
            return arguments | {"etag": etag}
        return arguments

    # --- the CalendarWriter port --------------------------------------------------------------------------

    async def insert(self, calendar_id: str, body: dict[str, Any], send_updates: str) -> dict[str, Any]:
        """Create the event once: the ledger's row first (keyed by the approval, the REST body's `id`); a row
        that already holds an event is that event. A row without one (an earlier attempt's answer was lost)
        is never guessed back: Google may hold the event, so nothing is created again and the caller says
        so (the user checks the calendar)."""
        private = ((body.get("extendedProperties") or {}).get("private")) or {}
        approval_id = uuid.UUID(str(private.get(ACTION_TAG) or body["id"]))
        title = str(body.get("summary") or "")
        start, end = _when(body.get("start") or {}), _when(body.get("end") or {})
        outside = private.get(OUTSIDE_TAG) == "1"
        level = _level(send_updates)
        existed, event_id = await self._ledger(approval_id)
        if event_id is not None:
            live = await self.event(calendar_id, event_id)
            if live is not None:
                _log.info("calendar_mcp_create_adopted", how="ledger")
                return live
        if existed:  # an earlier attempt's answer was lost: Google may hold its event (never searched for)
            _log.info("calendar_mcp_create_unsure")
            raise ConnectorError(UNSURE)
        await self._note(approval_id, calendar_id, title, start, outside)
        arguments: dict[str, Any] = {
            "calendarId": calendar_id, "summary": title, "startTime": start, "endTime": end,
            "timeZone": (body.get("start") or {}).get("timeZone"), "notificationLevel": level,
        }  # fmt: skip
        if body.get("location"):
            arguments["location"] = body["location"]
        if body.get("recurrence"):
            arguments["recurrence"] = list(body["recurrence"])
        try:
            created = await self._client.call("create_event", arguments, write=True)
        except ConnectorError as exc:
            if exc.auth or (exc.status is not None and exc.status < 500 and exc.status != 429):
                await self._forget(approval_id)  # refused: nothing was made, a retry may create it
            raise  # else the answer was lost: Google may have it (the row stays: a retry is unsure)
        inner = created.get("event")
        item: dict[str, Any] = inner if isinstance(inner, dict) else created
        if not item.get("id"):
            raise ConnectorError("Google Calendar made the event but gave no id.")
        await self._complete(approval_id, str(item["id"]), outside=outside)
        return self._shaped(item)

    async def patch(
        self,
        calendar_id: str,
        event_id: str,
        body: dict[str, Any],
        send_updates: str,
        etag: str | None = None,
    ) -> dict[str, Any]:
        live = await self._unchanged(calendar_id, event_id, etag)
        arguments: dict[str, Any] = {
            "calendarId": calendar_id, "eventId": event_id, "notificationLevel": _level(send_updates),
        }  # fmt: skip
        if body.get("start"):
            arguments["startTime"] = _when(body["start"])
            arguments["timeZone"] = body["start"].get("timeZone")
        if body.get("end"):
            arguments["endTime"] = _when(body["end"])
        for key in ("status", "summary", "location"):
            if key in body:
                arguments[key] = body[key]
        arguments = await self._versioned("update_event", arguments, live)
        changed = await self._client.call("update_event", arguments, write=True)
        await self._tag(calendar_id, event_id, body)  # only once Google took the change
        inner = changed.get("event")
        item: dict[str, Any] = inner if isinstance(inner, dict) else changed
        if item.get("id"):
            return self._shaped(item)
        return await self.event(calendar_id, event_id) or {}

    async def delete(
        self, calendar_id: str, event_id: str, send_updates: str, etag: str | None = None
    ) -> None:
        try:
            live = await self._unchanged(calendar_id, event_id, etag)
        except ConnectorError as exc:
            if exc.status == 404:
                return  # already gone: fine
            raise
        arguments = {
            "calendarId": calendar_id,
            "eventId": event_id,
            "notificationLevel": _level(send_updates),
        }
        await self._client.call(
            "delete_event", await self._versioned("delete_event", arguments, live), write=True
        )
