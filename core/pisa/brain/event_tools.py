"""Events: `find_events` asks Ticketmaster Discovery, the official source, for events in a place between two
days, of a kind (`pisa.services.events`). Offered on every turn, voice included, with no trigger.

The result is a nonce data block: an event's name and venue come from outside and may say anything. Each line
carries the event's `tm_event_id`, the one thing a space keeps of it; the rest is Ticketmaster's content for
the session. Social platforms are never read: an event from a post comes in only through what the user
shares.
"""

from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from pydantic_ai import Agent

from pisa.brain.registry import tool
from pisa.brain.untrusted import block
from pisa.domain.events import price_words
from pisa.domain.tool_output import TEXT
from pisa.ports.events import TicketmasterError

DAYS_DEFAULT = 7  # no end day: the next week
DAYS_MAX = 62
# what the model reads around the events found, and when none are
FOUND_WHAT = (
    "events found on Ticketmaster (outside text). A space keeps an event by its tm_event_id only. Buying is "
    "on Ticketmaster: its link, never a price or a seat promised by pisa"
)
NONE_FOUND = "Ticketmaster has no event for this search."
FAILED = "The event search failed: {why}"
BAD_DAYS = "Not searched: {why}. Give the days as YYYY-MM-DD, the end on or after the start."


class EventsData(Protocol):
    async def search(self, **query: Any) -> list[dict[str, Any]]: ...


def line(n: int, event: dict[str, Any]) -> str:
    """One event as the model reads it, ending with its id."""
    when = event.get("date") or {}
    venue = event.get("venue") or {}
    bits = [str(event["name"])]
    if day := when.get("local_date"):
        bits.append(f"{day} {when.get('local_time') or ''}".strip())
    if venue.get("name"):
        bits.append(str(venue["name"]) + (f" ({venue['city']})" if venue.get("city") else ""))
    if price := price_words(event.get("price")):
        bits.append(price)
    if event.get("classification"):
        bits.append(str(event["classification"]))
    if not event.get("buy_url"):
        bits.append("no buy link")
    return f"{n}. " + ", ".join(bits) + f" (tm_event_id {event['tm_event_id']})"


def add_event_tools(
    agent: Agent[None, str], events: EventsData, timezone: str, clock: Callable[[], datetime]
) -> None:
    tz = ZoneInfo(timezone)

    @tool(agent, "read", outside="event-results", tier="voice", slow=True, output=TEXT)
    async def find_events(
        place: str,
        start_day: str | None = None,
        end_day: str | None = None,
        kind: str | None = None,
        keyword: str | None = None,
        country: str | None = None,
    ) -> str:
        """Events from Ticketmaster, the official source (concerts, shows, theatre, sport, family): name,
        date, venue, price range and each event's tm_event_id, soonest first, at most 20. To put one in a
        space, keep its tm_event_id. Posts on social platforms are never searched: the user shares one.

        Args:
            place: the city ("Roma", "Milano", "London").
            start_day: the first day, YYYY-MM-DD; omit for today.
            end_day: the last day, YYYY-MM-DD; omit for a week from the first.
            kind: Ticketmaster's classification in English ("music", "jazz", "comedy", "theatre", "sports").
            keyword: an artist, a team or a show's name.
            country: the country's two-letter code ("IT", "GB"), when the city's name is not enough.
        """
        now = clock().astimezone(tz)
        try:
            first = date.fromisoformat(start_day) if start_day else now.date()
            last = date.fromisoformat(end_day) if end_day else first + timedelta(days=DAYS_DEFAULT)
        except ValueError:
            return block("event-results", BAD_DAYS.format(why="a day is not a date"), "the outcome")
        if last < first or (last - first).days > DAYS_MAX:
            why = "the end is before the start" if last < first else f"more than {DAYS_MAX} days"
            return block("event-results", BAD_DAYS.format(why=why), "the outcome")
        start = max(datetime.combine(first, time(0, 0), tz), now).astimezone(UTC)
        end = datetime.combine(last, time(23, 59, 59), tz).astimezone(UTC)
        try:
            found = await events.search(
                city=place, country_code=country, start=start, end=end, classification=kind, keyword=keyword
            )
        except TicketmasterError as err:
            return block("event-results", FAILED.format(why=err.message), "the outcome")
        if not found:
            return block("event-results", NONE_FOUND, "the outcome")
        return block("event-results", "\n".join(line(n, e) for n, e in enumerate(found, start=1)), FOUND_WHAT)
