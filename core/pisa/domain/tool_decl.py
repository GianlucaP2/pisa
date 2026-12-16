"""What a tool declaration is: the `Tool` row and the words its fields are written in. Pure data, no I/O.

The one hand-written declaration is the `@tool(...)` decorator on the tool's body (`pisa.brain.registry`).
`pisa.domain.tool_table` is generated from the decorators (`python -m pisa_tools.gen_tool_table`), and
`pisa.domain.tools` reads it. A test fails when the two differ.

Fields:
- `effect`: `read` reads or shows and changes nothing; `own_write` changes something of theirs (their
  calendar, tasks, profile, drafts, Pisa's own settings) and says so; `proposal` prepares or proposes (their
  yes, their tap or their signed yes does it); `outward` reaches someone else (an email sent, a call dialled);
  `spend` starts or lets go on work that spends (none today).
- `own`: a read of Pisa's OWN records (their lists, Pisa's records, their profile, the screen's objects),
  never outside text. Every other read is outside text (fail closed); `outside` names the kind its text is
  marked with before it runs (else "outside-read").
- `system`: the agent's own tool, not Pisa's (the deferred tools' search).
- `tier`: offered on every turn (`voice`: spoken turns too; `always`: typed turns only) or found through the
  tool search (`deferred`).
- `shows`: a presentation tool (the object is, or will be, in front of the user: nothing left to say).
- `reads_nothing`: its result is no read of anything (its last words, the tool search, the clock): a
  drawing's numbers never trace to it. `not_data`: a turn may call it and still draw from Pisa's own
  knowledge. `tap_ok`: a turn a tap in a drawing started may still call it (answer, find a tool, show).
- `slow`: a research call that may take seconds (Pisa says "let me look" once).
- `card`: asks the user's yes on a card of its own (every proposal does too). `own_line`: builds its own
  result line (`results.done` / `needs_yes`); every other write gets the receipt. `own_rail`: an outward tool
  left wholly to its own rail (the send's heard read-back), not the central gate. `drafted`: a draft saved,
  never sent.
- `approval`: the approval kind it asks with; `undo_minutes`: how long what it did can be undone (None:
  never).
- `grounding`: the rule by which the user's own words ground the change it makes (`grounded_change`), so it
  acts even after outside text. `earlier_grounds`: their words in an earlier turn of the talk ground it too.
  `offered`: a change Pisa offers from its own lists (an option, a plan item): vague words after the offer are
  Pisa's initiative.
- `held`: a change a gate may hold for the user's yes, made again on it (`pisa.brain.tools.replay`).
  `held_outside`: held after outside text, the thing it makes stays outside text (an email task).
- `changes`: the change a claim's verb names that the tool makes (`move`, `add`, `remove`, `note`; `send` for
  the tools that send), so a "moved it" is backed only by a tool that moves. `lists`: reads (`read`) or writes
  (`write`) their lists, so a sentence about what is on them needs one of them in the turn. `closes`: closes
  or marks a task done.
- `phone_act`: the result is the user's phone acting; the `pisa.*` extension a client's hello must have
  granted for the tool to be offered.
- `origins`: who may call it, `chat` (the conversation's model) and `code` (a script, an MCP client). A
  presentation tool, a tool with its own rail, one that takes the turn's context and one that reaches someone
  else are the chat's alone unless the declaration says otherwise (`default_origins`).
- `when`: the structural condition under which the tool is offered at all, as `pisa.domain.offers` names it
  (`has_rows:reminders`, `kept:drawing`): when it does not hold the turn offers the tool to no one.
- `output`: the JSON Schema of its text (`pisa.domain.tool_output`); `examples`: invented
  `(arguments, result)` pairs. Neither is ever part of what the model sees.
"""

from collections.abc import Mapping
from dataclasses import KW_ONLY, dataclass, field
from typing import Any, Literal

from pisa.domain.tool_output import TEXT

Effect = Literal["read", "own_write", "proposal", "outward", "spend"]
Tier = Literal["voice", "always", "deferred"]
ApprovalKind = Literal[
    "calendar_create",
    "calendar_move",
    "calendar_cancel",
    "email_send",
    "setting_change",
    "calendar_create_batch",
]
Grounding = Literal[
    "option", "skip", "done", "dismiss", "delete", "reschedule", "start", "priority", "add", "stop"
]  # fmt: skip
Change = Literal["move", "add", "remove", "note", "send"]
ListUse = Literal["read", "write"]
Origin = Literal["chat", "code"]


def default_origins(
    effect: Effect, *, shows: bool, own_rail: bool, takes_context: bool
) -> tuple[Origin, ...]:
    """Who may call a tool whose declaration names no `origins`."""
    if shows or own_rail or takes_context or effect in ("outward", "spend"):
        return ("chat",)
    return ("chat", "code")


@dataclass(frozen=True)
class Tool:
    name: str
    effect: Effect
    _: KW_ONLY
    own: bool = False
    outside: str | None = None
    system: bool = False
    tier: Tier = "deferred"
    shows: bool = False
    reads_nothing: bool = False
    not_data: bool = False
    tap_ok: bool = False
    slow: bool = False
    card: bool = False
    own_line: bool = False
    own_rail: bool = False
    drafted: bool = False
    approval: ApprovalKind | None = None
    undo_minutes: int | None = None
    grounding: Grounding | None = None
    earlier_grounds: bool = False
    offered: bool = False
    held: bool = False
    held_outside: bool = False
    changes: tuple[Change, ...] = ()
    lists: tuple[ListUse, ...] = ()
    closes: bool = False
    phone_act: str | None = None
    origins: tuple[Origin, ...] = ("chat", "code")
    when: str | None = None
    output: Mapping[str, Any] = field(default=TEXT, hash=False)
    examples: tuple[tuple[Mapping[str, Any], str], ...] = field(default=(), hash=False)
