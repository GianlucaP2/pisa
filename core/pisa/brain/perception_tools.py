"""The conversation agent's read of what is still open from their mail (D-188): "what's still open?".

A pull: the model calls it when they ask; it is no card and no push. It needs the second reading on (the offer
`has_rows:perception_on`) and changes nothing. What it says is the open list
(`perception.live.open_list`): each matter's kind, the other party's name, its state, what it waits for and by
when, and the mails it rests on. The party's name is outside text, so the tool is marked as a read of
mail.
"""

from typing import Any

from pydantic_ai import Agent

from pisa.brain.registry import tool
from pisa.domain.tool_output import TEXT
from pisa.perception.live import open_list

NOT_THERE = "Not shown: pisa is not reading their mail now."


def add_perception_tools(agent: Agent[None, str], data: Any, lang: Any) -> None:
    @tool(agent, "read", outside="email", when="has_rows:perception_on", output=TEXT)
    async def open_matters() -> str:
        """What is still open in their mail: orders, parcels, refunds, bookings and requests, and what
        closed in the last 7 days. Call it when they ask what is still open, pending or waiting from their
        mail. Each line names the other party, the state, what it waits for and by when, and the mails it
        rests on.
        """
        source = getattr(data, "open_matters", None)
        if source is None:
            return NOT_THERE
        return open_list.lines(await source(str(lang())))
