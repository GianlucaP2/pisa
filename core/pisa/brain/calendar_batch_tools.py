"""`create_events`: a space's new events on one approval card, one yes for all of them
(`pisa.services.calendar_batch`, where every rule of it lives). The result is the card's question: nothing is
done before the yes."""

from typing import Any, Protocol

from pydantic import BaseModel, Field
from pydantic_ai import Agent

from pisa.brain.purpose import purposeful
from pisa.brain.registry import tool
from pisa.brain.untrusted import data_block
from pisa.domain import results
from pisa.domain.errors import PisaError
from pisa.domain.tool_output import RESULT

EVENTS_MAX = 12


class CalendarBatchData(Protocol):
    async def create_events(self, space_id: str, events: list[dict[str, Any]]) -> str: ...


class NewEvent(BaseModel):
    """One new event: `create_event`'s fields and its space item."""

    item_id: str = Field(description="the space's schedule item this event is made from")
    title: str = Field(description="the event's title, short, in the user's language")
    start: str = Field(description='when: "domani alle 10", "2026-10-23T10:00"')
    end: str | None = Field(default=None, description='when it ends ("11:30"); or give duration_min')
    duration_min: int | None = Field(default=None, description="how long, in minutes; default 60")
    place: str | None = Field(default=None, description="where, as the space says it")
    calendar: str | None = Field(default=None, description="the calendar's name; omit for the main one")


def _refused(message: str, action: str = "") -> str:
    return results.error(f"not done: {message}", message + (f" ({action})" if action else ""), "rejected")


def add_calendar_batch_tools(agent: Agent[None, str], batch: CalendarBatchData) -> None:
    what = "what pisa asked; event titles may come from other people"

    # loaded once a space is in the turn (open_space or read_space returned it)
    @tool(
        agent,
        "own_write",
        card=True,
        own_line=True,
        approval="calendar_create_batch",
        changes=("add",),
        origins=("chat",),
        output=RESULT,
    )
    @purposeful(None)
    async def create_events(space_id: str, events: list[NewEvent]) -> str:
        """Put a space's schedule in the user's Google calendar: up to 12 new events on ONE card, one yes
        for all (the result is needs_yes). After the yes each is created in order, with its own Undo; the
        space's schedule shows which were. A change to any after the card: call it again with them all.

        Args:
            space_id: the space the events come from.
            events: in order, each with its space item_id.
        """
        if len(events) > EVENTS_MAX:
            return _refused(f"at most {EVENTS_MAX} events on one card", "split them into two cards")
        try:
            said = await batch.create_events(space_id, [e.model_dump() for e in events])
        except PisaError as err:
            return _refused(err.message, err.action)
        return data_block("action", said, what=what).render()
