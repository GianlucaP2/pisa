"""Events: Ticketmaster's content for the session, a space's event ids shown again on open (E1, D-183).

- **What is kept**: a space stores an event's `tm_event_id` only. Ticketmaster's content (name, date, venue,
  price, image, buy link) lives in this process's memory for the session, each event at most `KEPT` from when
  it was read: every read and every event kept first sweeps out what is older (`purge`), so nothing older is
  ever shown, and no timer is set per event. No table holds it and nothing of it is written to disk.
- **Open** (`hydrate`): every id is read again from Ticketmaster. When Ticketmaster can't answer, the
  session's copy is shown while it is still within `KEPT`; otherwise the event is `available: False` with its
  id alone. An event Ticketmaster no longer has is forgotten.
- **Buying** links out to Ticketmaster (`buy_url`, their own site only); the attribution and its link are each
  event's `source`, for the space's `sources`.
- No Google data is in an event: its venue's coordinates are Ticketmaster's own.
- Logs carry counts only, never an event's name or a search's words.
"""

import asyncio
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from pisa.connectors.ticketmaster import Ticketmaster
from pisa.logging import get_logger
from pisa.ports.events import TicketmasterError

KEPT = timedelta(hours=24)  # never longer: Ticketmaster's content is for the session
FETCH_AT_ONCE = 4  # Discovery allows 5 calls a second
NOT_SET_UP = "Events are not set up on this server: the operator's Ticketmaster key (PISA_TICKETMASTER_KEY)."
_log = get_logger("pisa.events")


def unavailable(tm_event_id: str) -> dict[str, Any]:
    return {"tm_event_id": tm_event_id, "available": False}


class EventsService:
    """Search Ticketmaster and hold what it said for the session. `connector` None: no key is set up."""

    def __init__(
        self, connector: Ticketmaster | None, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self._tm = connector
        self._clock = clock
        self._held: dict[str, tuple[datetime, dict[str, Any]]] = {}

    def purge(self) -> int:
        """Forget every event read `KEPT` ago or more; how many were forgotten."""
        now = self._clock()
        old = [k for k, (at, _) in self._held.items() if now - at >= KEPT]
        for key in old:
            del self._held[key]
        return len(old)

    def held(self) -> int:
        """How many events the session holds now."""
        self.purge()
        return len(self._held)

    def _keep(self, event: dict[str, Any]) -> dict[str, Any]:
        shown = event | {"available": True}
        self.purge()
        self._held[event["tm_event_id"]] = (self._clock(), shown)
        return shown

    def held_events(self, tm_event_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        """The events of these ids the session holds now, by id (no call)."""
        self.purge()
        return {i: self._held[i][1] for i in dict.fromkeys(tm_event_ids) if i in self._held}

    async def search(self, **query: Any) -> list[dict[str, Any]]:
        """Ticketmaster's events for the query (`Ticketmaster.search`'s arguments), kept for the session."""
        self.purge()
        if self._tm is None:
            raise TicketmasterError(NOT_SET_UP)
        found = await self._tm.search(**query)
        _log.info("events_searched", found=len(found))
        return [self._keep(e) for e in found]

    async def hydrate(self, tm_event_ids: Sequence[str]) -> list[dict[str, Any]]:
        """Each event as Ticketmaster has it now, once each, in order (see the module's docstring)."""
        self.purge()
        ids = list(dict.fromkeys(str(i) for i in tm_event_ids))
        if self._tm is None:
            return [unavailable(i) for i in ids]
        tm = self._tm
        gate = asyncio.Semaphore(FETCH_AT_ONCE)

        async def one(tm_event_id: str) -> dict[str, Any]:
            async with gate:
                try:
                    found = await tm.event(tm_event_id)
                except TicketmasterError:
                    kept = self._held.get(tm_event_id)
                    return kept[1] if kept is not None else unavailable(tm_event_id)
            if found is None:  # gone from Ticketmaster: forgotten here too
                self._held.pop(tm_event_id, None)
                return unavailable(tm_event_id)
            return self._keep(found)

        shown = await asyncio.gather(*(one(i) for i in ids))
        _log.info("events_hydrated", asked=len(ids), available=sum(1 for e in shown if e["available"]))
        return list(shown)


_installed: EventsService | None = None


def install(service: EventsService | None) -> None:
    """The runtime's events service, which `hydrate` reads (None: no events)."""
    global _installed
    _installed = service


async def hydrate(tm_event_ids: Sequence[str]) -> list[dict[str, Any]]:
    """A space's events shown again on open: `EventsService.hydrate` of the runtime's service; with none set
    up, each id `available: False`."""
    if _installed is None:
        return [unavailable(str(i)) for i in dict.fromkeys(tm_event_ids)]
    return await _installed.hydrate(tm_event_ids)


def held_events(tm_event_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """`EventsService.held_events` of the runtime's service (none set up: none)."""
    return {} if _installed is None else _installed.held_events(tm_event_ids)
