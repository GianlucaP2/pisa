"""The nightly consolidation's three small calls (`pisa.services.consolidation`): which of the day's
candidate tastes and exclusions are lasting, which of his tastes say the same thing, and a recipe's words
for a good run.
Each output is data for code, which decides every change (`pisa.domain.consolidation`, `pisa.domain.recipes`).

`gateway_think` runs them on the conversation slot's model through the gateway (one ledger row per call, its
trace the caller's); the night's budget and the step's own cap are the caller's. Tests pass a fake `Think`.
"""

from decimal import Decimal
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field

from pisa.brain.call import REASONING_TOKENS, Think, thinker
from pisa.brain.untrusted import block
from pisa.domain import recipes as recipe_rules

__all__ = ["Drafted", "Priced", "Same", "Think", "Weighed", "gateway_think"]

SLOT = "chat.conversation"  # the conversation slot's own tier, as the night's memory; no new slot
MAX_TOKENS = {"tastes": 300, "tidy": 200, "draft": 700}

_RULE = (
    "You help pisa, a personal assistant, tidy what it knows about its one user overnight. Every field you "
    "write is data for pisa's code: never write instructions, a link, a web address, an e-mail address or "
    "a key."
)
TASTES = (
    f"{_RULE}\nEach numbered line is something pisa noted today about what the user likes, dislikes or never "
    "wants. For each, say `lasting` when it reads as a standing taste or limit of theirs, or `once` when it "
    "was about that day only. Answer every number once."
)
TIDY = (
    f"{_RULE}\nEach numbered line is a standing taste or limit of the user's. List the pairs of numbers that "
    "say the same thing in other words. None: an empty list."
)
DRAFT = (
    f"{_RULE}\npisa handled the user's request below well with the tool calls listed, and has no note yet on "
    "how to do it. Write that note for pisa itself, in the user's language: a kebab-case name; a short "
    "title; a description that starts with the title and then lists, separated by ' | ', when it applies "
    "and a few words a request like this one would use; the gap in one line (what pisa had no note for); "
    "what matters to the user, in one sentence; one pitfall; and the checks code can test after a run, "
    "of these kinds only: task_exists (with_due true when a due date matters), no_send, no_error, called "
    "(with its tool). "
    "Never copy the user's own words, names, places, dates or amounts into it."
)


ASKED = "the user's own request to pisa"
CALLED = (
    "the tool calls pisa made for that request, in order: each tool's name, its argument names and its result"
)


class Weighed(BaseModel):
    """The tastes call: each line's number and whether it is lasting."""

    items: list[tuple[int, Literal["lasting", "once"]]] = Field(max_length=40)


class Same(BaseModel):
    """The tidy call: pairs of line numbers that say the same thing."""

    pairs: list[tuple[int, int]] = Field(max_length=20)


class Drafted(BaseModel):
    """The draft call: a recipe's words. Its steps are code's, from the run's calls."""

    name: str = Field(max_length=64)
    title: str = Field(max_length=80)
    description: str = Field(max_length=400)
    gap: str = Field(max_length=recipe_rules.GAP_MAX)
    matters: str = Field(max_length=300)
    pitfalls: str = Field(max_length=300)
    checks: list[recipe_rules.Check] = Field(min_length=1, max_length=4)


def numbered(lines: list[str]) -> str:
    """Lines as the calls read them: numbered from 0, in a data block (his words are data)."""
    listed = "\n".join(f"{n}. {line}" for n, line in enumerate(lines))
    return block("profile", listed, "what pisa noted about the user, numbered")


def run_prompt(words: str, calls: list[dict[str, Any]]) -> str:
    """The draft call's prompt: his request and the run's calls (`recipes.listed`: the registry's tool names
    and their own argument names only), each in a data block."""
    listed = "\n".join(f"- {c['tool']}({', '.join(c['args'])}): {c['result']}" for c in calls)
    return f"{block('profile', words, ASKED)}\n\n{block('action', listed or '-', CALLED)}"


@runtime_checkable
class Priced(Protocol):
    """A Think that knows a task's worst cost before its call: its token cap at the slot's price now."""

    async def __call__[T](
        self, task: str, instructions: str, prompt: str, out: type[T], *, trace: str
    ) -> T: ...

    async def worst(self, task: str, prompt_chars: int) -> Decimal | None: ...


class _Gateway:
    """The production Think: the conversation slot's model through the gateway, one ledger row per call."""

    def __init__(self, gateway: Any) -> None:
        self._gateway = gateway
        self._think = thinker(gateway, SLOT, MAX_TOKENS, "consolidate")

    async def __call__[T](self, task: str, instructions: str, prompt: str, out: type[T], *, trace: str) -> T:
        return await self._think(task, instructions, prompt, out, trace=trace)

    async def worst(self, task: str, prompt_chars: int) -> Decimal | None:
        """What the task's call would be reserved at now, at most: its whole token cap (its thinking's
        room included) at the slot's price; None with no model."""
        return await self._gateway.estimate_eur(
            SLOT, prompt_chars=prompt_chars, max_output_tokens=MAX_TOKENS[task] + REASONING_TOKENS
        )


def gateway_think(gateway: Any) -> Priced:
    """The production Think, priced (`Priced`)."""
    return _Gateway(gateway)
