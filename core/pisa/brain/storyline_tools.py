"""The conversation agent's tool for the user's own word on a storyline: "ho già spedito", "l'ho pagato",
"risolto" (LIFE-GRAPH section 7: chat episodes).

It moves the storyline the way a mail would (`services/storyline_chat`), inside the normal turn: no extra
model call. Code decides what it accepts:
- the arguments are an event's fields (V017-DESIGN 2.12): the gate keeps it only if the quote is the user's
  own words of THIS turn (`gate.check` over `domain/chat_turn`), so an email's sentence never moves one;
- after outside text (this turn's reads, or the history's), no word of the storyline's key or the quote may be
  one only the outside text holds (`owner_scope.outside_only`): the user's words must carry it;
- a closing the user's words don't name stays a proposal, and more than one candidate asks which.
"""

from typing import Any, Literal

from pydantic_ai import Agent

from pisa.brain import owner_scope
from pisa.brain.extraction import STATUSES
from pisa.brain.profile_tools import ProfileTurn
from pisa.brain.registry import tool
from pisa.brain.untrusted import current
from pisa.domain import decisions
from pisa.domain.chat_turn import OWNER_KINDS, UNDO, ChatEvent
from pisa.domain.tool_output import RESULT

Kind = Literal[(*OWNER_KINDS, UNDO)]  # pyright: ignore[reportInvalidTypeForm]
Status = Literal[STATUSES]  # pyright: ignore[reportInvalidTypeForm]
NOT_THERE = "Not recorded: storylines are not available now."


def add_storyline_tools(agent: Agent[None, str], data: Any, held: ProfileTurn) -> None:
    @tool(agent, "own_write", changes=("move", "note"), when="has_rows:storylines_open", output=RESULT)
    async def storyline_progress(
        refers_to: str,
        kind: Kind,  # pyright: ignore[reportInvalidTypeForm]
        quote: str,
        status: Status,  # pyright: ignore[reportInvalidTypeForm]
        conditional: bool = False,
        when: str = "",
    ) -> str:
        """The user says something happened in one of the storylines in the context ("ho già spedito", "l'ho
        pagato", "risolto", "I already paid"). It moves that storyline like a mail would, and they can take it
        back. Only their own words this turn count, never an email's.

        Args:
            refers_to: the ref in its card (s3f9a1c), or its exact key.
            kind: what they say happened, or undo when they take it back. When they say they already
                answered or sent what was asked, by any means (a call, in person, another message), it is
                owner_replied. acknowledged is only for the other side confirming it, or the user saying it is
                settled.
            quote: their words that say it, copied exactly.
            status: how they say it: done (it happened), refused (it is off), promised (they will),
                requested (they ask), tentative (maybe). A plan, a question or a maybe moves nothing.
            conditional: true when they say it only if something else happens.
            when: the date words in their quote, or an empty string.
        """
        record = getattr(data, "storyline_progress", None)
        if record is None:
            return NOT_THERE
        words = decisions.owner_words()[0] or held.words
        if not words.strip():
            return "Not recorded: only the user's own words move a storyline. Ask them."
        if current().outside():  # their words must carry it: no key or quote word only outside has
            ask = owner_scope.Ask(words, held.recent, held.offered)
            found = owner_scope.outside_only([refers_to, quote], ask, await owner_scope.owner_items(data))
            if found:
                return owner_scope.refusal("Not recorded", found)
        said = await record(
            ChatEvent(refers_to, kind, quote, status, conditional, when), words, held.turn_id or "turn"
        )
        if not said.startswith("Not "):
            decisions.note_if_collecting("act", "storyline_progress", "owner_words", ref=refers_to)
        return said
