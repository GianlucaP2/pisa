"""The extraction call in production (design 3): one model call per mail.

- `read(model, rendered, message)`: the call itself. The system prompt and the plan's schema are the stable
  prefix (`prompt.render`, approved byte for byte: tests pin them); `message` is the item, fenced by its
  marker (`prompt.data_block`). The model is offered no tool: its only output is a plan.
- `call(gateway, rendered, message)`: `read` through the model gateway, on the ledger budget `perception`
  (`ledger.perception_budget`) in the job `perception`, with the per-item caps: a message over
  `message_chars` is skipped (`too_large`), and so is a call whose reserved estimate passes `item_eur`
  (`over_item_cap`). Neither makes a call. The day cap and the user's caps refuse a call with
  `budget_exceeded` (the caller pauses); a plan the model could not give in the schema, after one retry, is
  `Unreadable`.
- The plan cache is the loop's (`live.item`: `cached_plan`, `keep_plan`, `store`); `prompt_version` is the
  version of the stable prefix.

Nothing here logs an item's words or a plan's: only counts and codes.
"""

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import jsonschema
from jsonschema.exceptions import best_match
from pydantic_ai import Agent, ModelRetry, StructuredDict, capture_run_messages
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models import Model
from pydantic_ai.usage import RunUsage

from pisa.brain.call import REASONING_TOKENS, prefix_cached, short_settings
from pisa.brain.models.compat import output_spec
from pisa.brain.models.gateway import CallContext, ModelGateway
from pisa.domain.ai import CHARS_PER_TOKEN
from pisa.infra import ledger
from pisa.perception.tools import prompt
from pisa.perception.tools.turn import budgets

SLOT = "perception.extract"
JOB = "perception"
# a plan is at most 12 nodes + 24 edges + 2 merges (catalog/budgets.toml `[turn.extraction]`), and room for a
# reasoning model's thinking
MAX_OUTPUT_TOKENS = 2_400 + REASONING_TOKENS
MODEL_TIMEOUT_S = 60.0
RETRY_NOTE_CHARS = 1_000  # room for the retry's reason, which is cut at 300 characters
MESSAGE_MAX_CHARS = budgets().live.extraction.message_chars


class Unreadable(Exception):
    """The model's answer was not the plan's schema, after one retry. Its tokens are still billed."""

    def __init__(self, usage: RunUsage) -> None:
        super().__init__("unreadable")
        self.usage = usage


@dataclass(frozen=True)
class Plan:
    """What a call gave: the structured output `{"plan": [...]}` (`plan.steps_of` takes it) and its usage."""

    output: Any
    usage: RunUsage


@dataclass(frozen=True)
class Skipped:
    """A call that was not made: `too_large` or `over_item_cap`."""

    code: str


async def read(model: Model, rendered: prompt.Rendered, message: str) -> tuple[Any, RunUsage]:
    """One reading of one item. No tool is offered; the output is validated against the plan's schema, and an
    answer that is not it is sent back once with the reason, then it is `Unreadable`."""
    agent: Agent[None, dict[str, Any]] = Agent(
        model,
        output_type=output_spec(model, StructuredDict(json.loads(rendered.schema_text), name="plan")),
        instructions=rendered.system,
        model_settings=prefix_cached(short_settings(model, MAX_OUTPUT_TOKENS, timeout=MODEL_TIMEOUT_S)),
        retries={"output": 1},
        name="pisa-perception",
    )
    schema = jsonschema.Draft202012Validator(rendered.schema)

    @agent.output_validator
    def _fits(output: dict[str, Any]) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        # the structured output is a hint to the provider, not a check: the schema is checked here
        error = best_match(schema.iter_errors(output))
        if error is not None:
            where = "/".join(str(p) for p in error.absolute_path)
            raise ModelRetry(
                f"The answer does not fit the schema at {where or 'the top'}: {error.message[:300]}"
            )
        return output

    with capture_run_messages() as messages:
        try:
            result = await agent.run(message)
        except UnexpectedModelBehavior as exc:
            usage = RunUsage()
            for part in messages:
                if isinstance(part, ModelResponse):
                    usage.incr(part.usage)
                    usage.requests += 1
            raise Unreadable(usage) from exc
    return result.output, result.usage


async def call(gateway: ModelGateway, rendered: prompt.Rendered, message: str) -> Plan | Skipped:
    """`read` through the gateway on perception's budget. Raises `PisaError`: budget_exceeded (a cap),
    model_not_configured (no model on the slot), provider errors after the fallback; and `Unreadable`."""
    if len(message) > MESSAGE_MAX_CHARS:
        return Skipped("too_large")
    chars = len(rendered.system) + len(rendered.schema_text) + len(message)
    # The read's one retry sends the prompt again with the first answer and the reason: the item is reserved
    # (and its cap checked) for both requests, as `run` reserves a tool round-trip (twice the output).
    reserve_chars = 2 * chars + CHARS_PER_TOKEN * MAX_OUTPUT_TOKENS + RETRY_NOTE_CHARS
    item_cap = budgets().live.extraction.item_eur
    for fallback in (False, True):
        estimate = await gateway.estimate_eur(
            SLOT,
            prompt_chars=reserve_chars,
            max_output_tokens=MAX_OUTPUT_TOKENS,
            tools=True,
            fallback=fallback,
        )
        if estimate is not None and estimate > item_cap:
            return Skipped("over_item_cap")
    failed: list[Unreadable] = []

    async def once(ctx: CallContext) -> Plan | None:
        try:
            output, usage = await read(ctx.model, rendered, message)
        except Unreadable as exc:
            ctx.usage.update(exc.usage)
            failed.append(exc)
            return None
        ctx.usage.update(usage)
        return Plan(output, usage)

    with ledger.perception_budget(), ledger.job_scope(JOB):
        done = await gateway.run(
            SLOT,
            once,
            prompt_chars=reserve_chars,
            max_output_tokens=MAX_OUTPUT_TOKENS,
            tools=True,
            bill_reserve_on_cancel=True,  # a call cut at the caller's budget is paid for: its reserve stands
        )
    if done is None:
        raise failed[0]
    return done


# -- the plan cache ------------------------------------------------------------------------------------------


def prompt_version(rendered: prompt.Rendered) -> str:
    """The version of the model input's stable part: any change to the prompt or the schema changes it."""
    return hashlib.sha256(rendered.prefix.encode()).hexdigest()[:16]


def item_cap() -> Decimal:
    return budgets().live.extraction.item_eur
