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
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import jsonschema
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
from pisa.logging import get_logger
from pisa.perception.tools import pointers, prompt
from pisa.perception.tools.plan import Context
from pisa.perception.tools.turn import budgets

_log = get_logger("pisa.perception")
SLOT = "perception.extract"
JOB = "perception"
JOB_BACKFILL = "perception_backfill"  # the past-days read: its own cap, outside the day's (D-188)
# a plan is at most 12 nodes + 24 edges + 2 merges (catalog/budgets.toml `[turn.extraction]`), and room for a
# reasoning model's thinking
MAX_OUTPUT_TOKENS = 2_400 + REASONING_TOKENS
MODEL_TIMEOUT_S = 60.0
RETRY_NOTE_CHARS = 1_000  # room for the retry's reason, which is cut at 300 characters
MESSAGE_MAX_CHARS = budgets().live.extraction.message_chars


class Unreadable(Exception):
    """The model's answer was not the plan's schema, after one retry. Its tokens are still billed."""

    def __init__(self, usage: RunUsage, notes: list[str] | None = None) -> None:
        super().__init__("unreadable")
        self.usage = usage
        self.notes = list(notes or [])  # every retry note sent for this answer (paths and rules only)


@dataclass(frozen=True)
class Plan:
    """What a call gave: the structured output `{"plan": [...]}` (`plan.steps_of` takes it) and its usage."""

    output: Any
    usage: RunUsage
    notes: tuple[str, ...] = ()  # the retry notes sent, in order (paths and rules only, no text of the item)


@dataclass(frozen=True)
class Skipped:
    """A call that was not made: `too_large` or `over_item_cap`."""

    code: str


# the rules whose own message repeats the value that broke them: the note says the rule instead
_RULES = {
    "enum": lambda v: f"is not one of {list(v)}",
    "const": lambda v: f"is not {v!r}",
    "type": lambda v: f"is not of type {v!r}",
    "maxLength": lambda v: f"is longer than {v} characters",
    "minLength": lambda v: f"is shorter than {v} characters",
    "maxItems": lambda v: f"has more than {v} items",
    "minItems": lambda v: f"has fewer than {v} items",
}


_KEY = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")  # an unexpected key is named only if it looks like a name


def _unexpected(error: jsonschema.ValidationError) -> str:
    """An unexpected property: named when its key fits `_KEY`, else not (a key may be the item's words)."""
    instance, schema = error.instance, error.schema
    props = schema.get("properties", {}) if isinstance(schema, dict) else {}
    keys = sorted(k for k in instance if k not in props) if isinstance(instance, dict) else []
    named = next((k for k in keys if _KEY.fullmatch(k)), None)
    return f"'{named}' is an unexpected property" if named is not None else "an unexpected property"


SEGMENT_SAID = "is not a segment id: give the segment's own id, like s3, never a sentence or word id"
WORD_SAID = "is not a word id: give three parts, segment, sentence and word, like s3.2.1"
PLACES = 6  # the most places one note names


def said(error: jsonschema.ValidationError, path: tuple[str | int, ...] = ()) -> str:
    """The broken rule in words, without the value that broke it (the model's own words may be the item's).
    `path` is the error's place: a pattern broken by a pointer's `segment`, `from` or `to` says what the id
    looks like, and any other pattern is given as the plain string (no repr: a backslash is written once)."""
    if error.validator == "additionalProperties":
        return _unexpected(error)
    if error.validator == "pattern":
        last = path[-1] if path else None
        if last == "segment":
            return SEGMENT_SAID
        if last in ("from", "to"):
            return WORD_SAID
        return f"does not match the pattern {error.validator_value}"
    rule = _RULES.get(str(error.validator))
    return rule(error.validator_value) if rule else error.message[:300]


Place = tuple[tuple[str | int, ...], str]


def _branch_errors(
    schema: dict[str, Any], branches: list[dict[str, Any]], index: int, step: Any
) -> list[Place]:
    """Every place a step that fits none of the plan's `oneOf` breaks the branch its `tool` selects (not the
    `oneOf`'s "not valid under any of the given schemas"); a step with no known tool says so."""
    tool = step.get("tool") if isinstance(step, dict) else None
    chosen = next((b for b in branches if b["properties"]["tool"].get("const") == tool), None)
    if not isinstance(step, dict):
        return [((index,), "is not of type 'object'")]
    if chosen is None:
        names = [b["properties"]["tool"]["const"] for b in branches]
        return [((index, "tool"), f"is not one of {names}")]
    alone = jsonschema.Draft202012Validator({**chosen, "$defs": schema.get("$defs", {})})
    found: list[Place] = []
    for e in alone.iter_errors(step):
        path: tuple[str | int, ...] = (index, *e.absolute_path)
        found.append((path, said(e, path)))
    assert found  # the step did not fit the oneOf, and this is its one branch
    return found


def places(schema: dict[str, Any], validator: jsonschema.Draft202012Validator, output: Any) -> list[Place]:
    """Every place `output` breaks the plan's schema, in path order, each once."""
    out: list[Place] = []
    for error in validator.iter_errors(output):
        path: tuple[str | int, ...] = tuple(error.absolute_path)
        if error.validator == "oneOf" and len(path) == 2 and path[0] == "plan" and isinstance(path[1], int):
            branches = schema["properties"]["plan"]["items"]["oneOf"]
            out += [
                (("plan", *p), w)
                for p, w in _branch_errors(schema, branches, path[1], output["plan"][path[1]])
            ]
        else:
            out.append((path, said(error, path)))
    unique = dict.fromkeys(out)
    return sorted(unique, key=lambda place: [str(p) for p in place[0]])


def retry_note(schema: dict[str, Any], validator: jsonschema.Draft202012Validator, output: Any) -> str | None:
    """None when `output` fits the plan's schema; else the retry note: the broken rule and its path, for each
    of the first six places (one place: "...at {where}: {said}"; several: "...in {k} places: {where}: {said};
    ..."), cut to `RETRY_NOTE_CHARS` by naming fewer places. The note quotes no value of the answer."""
    found = places(schema, validator, output)
    if not found:
        return None
    for k in range(min(len(found), PLACES), 0, -1):
        named = [f"{'/'.join(str(p) for p in path) or 'the top'}: {rule}" for path, rule in found[:k]]
        note = (
            f"The answer does not fit the schema at {named[0]}"
            if k == 1
            else f"The answer does not fit the schema in {k} places: " + "; ".join(named)
        )
        if len(note) <= RETRY_NOTE_CHARS:
            return note
    return note[:RETRY_NOTE_CHARS]


_HEAD = re.compile(r"^The answer does not fit the schema (?:at |in [0-9]+ places: )")
_QUOTED = re.compile(r"'[^']*'|\[.*?\]|[0-9]+")


def note_classes(note: str) -> list[str]:
    """The class of each place a retry note names, `rule|last name of its path`: the rule is the start of
    what is said (before a colon or a pattern), with quoted names, lists and numbers taken out
    (`is not a segment id`, `does not match the pattern`), and the name is the last path element that is not
    an index."""
    head = _HEAD.match(note)
    if head is None:
        return ["other"]
    out: list[str] = []
    for place in note[head.end() :].split("; "):
        where, _, rule = place.partition(": ")
        rule = rule.split(" the pattern ")[0] + (" the pattern" if " the pattern " in rule else "")
        rule = " ".join(_QUOTED.sub("", rule.split(":")[0]).split())
        names = [p for p in where.split("/") if not p.isdigit()]
        out.append(f"{rule}|{names[-1] if names else ''}")
    return out


async def read(
    model: Model,
    rendered: prompt.Rendered,
    message: str,
    context: Context | None = None,
    notes: list[str] | None = None,
) -> tuple[Any, RunUsage]:
    """One reading of one item. No tool is offered; the output is validated against the plan's schema, and an
    answer that is not it is sent back once with the reason, then it is `Unreadable`. Each retry note sent is
    appended to `notes` (and is on `Unreadable.notes`): paths and rules only, never any text. With the call's
    `context`, a pointer written in an id's near neighbour is first rewritten where it has one meaning
    (`pointers.normalise`) and the answer taken if it then fits; the log has the shapes and counts only."""
    sent: list[str] = notes if notes is not None else []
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
        note = retry_note(rendered.schema, schema, output)
        if note is not None and context is not None:
            fixed, counts = pointers.normalise(output, context.segments)
            if counts and retry_note(rendered.schema, schema, fixed) is None:
                for shape, n in sorted(counts.items()):
                    _log.info("pointer_normalised", shape=shape, n=n)
                return fixed  # the note, if any other error stood, would still describe the answer as given
        if note is not None:
            sent.append(note)
            raise ModelRetry(note)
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
            raise Unreadable(usage, sent) from exc
    return result.output, result.usage


async def call(
    gateway: ModelGateway,
    rendered: prompt.Rendered,
    message: str,
    context: Context | None = None,
    *,
    backfill: bool = False,
) -> Plan | Skipped:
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
    sent: list[str] = []

    async def once(ctx: CallContext) -> Plan | None:
        sent.clear()  # a fallback model's attempt starts its notes afresh
        try:
            output, usage = await read(ctx.model, rendered, message, context, sent)
        except Unreadable as exc:
            ctx.usage.update(exc.usage)
            failed.append(exc)
            return None
        ctx.usage.update(usage)
        return Plan(output, usage, tuple(sent))

    with ledger.perception_budget(), ledger.job_scope(JOB_BACKFILL if backfill else JOB):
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
