"""The executor's rules: what `run_plan` may do, when it is offered and what its result says. Pure, no I/O.

`run_plan(code)` runs one short Python program in a sandbox whose only way out is the generated stubs of
the tools a declaration lets a script call (`code` in its `origins`). Each stub call is a broker call with
the `code` origin, so every rail of the chat door holds for it too. Nothing here runs the program
(`pisa.brain.executor` does) and nothing here knows a tool's body.

The limits are the executor's, not Monty's: Monty's own are a backstop (`pisa.brain.executor`).
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

FEATURE = "executor"  # the experimental feature that switches it on (`pisa.domain.experimental`)
TOOL = "run_plan"

# sizes: the code, any one argument of a call, the value the program returns
MAX_CODE_CHARS = 8_000
MAX_ARG_CHARS = 20_000
MAX_VALUE_CHARS = 4_000
# the program: calls (all, the reader's, the ones that make a proposal or a draft), plans per turn
MAX_CALLS = 40
MAX_READER_CALLS = 8  # `extract` (plan task 2.3)
MAX_PROPOSALS = 5  # `approvals.MAX_PENDING`
MAX_PLANS_PER_TURN = 2
READER = "extract"
# the sandbox
MEMORY_BYTES = 256 * 2**20
FEED_SECS = 30.0  # interpreter time, in the sandbox only
REQUEST_TIMEOUT_SECS = 20.0  # the pool's hard deadline for one worker request: set, never left to default
PLAN_SECS = 120.0  # the whole plan, tool time included
SUSPENSIONS = 100  # Monty's backstop for host round trips (the broker's count of calls is MAX_CALLS)

# The tools that may have a stub: the first set of the design (reads of Pisa's own records, mail reads, task
# writes, the calendar, drafts), and only when the declaration lets a script call them. A tool's `code`
# origin alone is too wide for a program (its default is "every tool with no reason to be chat's alone"):
# whatever answers or widens consent, writes the profile, searches the web or the map or prepares a hand-off
# has no stub. Fail closed: a new tool has none until it is named here. `extract` is the reader, a host
# function (no tool, no broker call).
STUB_TOOLS: frozenset[str] = frozenset({
    "get_agenda", "get_tasks", "get_plan", "recall", "get_current_time",
    "search_my_email", "read_my_email", "list_bills", "get_trips",
    "add_task", "set_task_deadline", "complete_task",
    "create_event", "move_event", "cancel_event",
    "draft_reply", "draft_email", "edit_draft", "send_draft",
    "extract",
})  # fmt: skip

Limit = Literal["time", "memory", "calls", "timeout", "size"]
Status = Literal["done", "error", "limit", "refused_all"]

# the reason codes of a refused call: a closed list, never text (an error's words can hold outside text)
REFUSED_CODES = (
    "not_available", "invalid_arguments", "plan_ended", "tool_refused", "budget",
    "recipient_untrusted", "link_untrusted", "target_untrusted", "amount_untrusted", "attachment_untrusted",
    "value_untrusted", "schema_untrusted",
)  # fmt: skip
# the error classes of a program that failed: the exception's class name is never returned
ERROR_CLASSES = ("syntax", "runtime", "crashed", "refused")

MAX_REFUSED_LISTED = 3


def offered(
    *,
    switch_on: bool,
    watching: bool,
    outside: Collection[str],
    values: Mapping[Any, Any],
    plans_this_turn: int,
) -> bool:
    """`run_plan` is offered, and the broker lets a call of it run, only when the executor is switched on and
    the turn is a watched run that has read no outside text (now, from the history or beside the call) and
    restored no outside value, and fewer than `MAX_PLANS_PER_TURN` plans ran. A turn outside any watch counts
    as unclean: fail closed."""
    return switch_on and watching and not outside and not values and plans_this_turn < MAX_PLANS_PER_TURN


@dataclass
class Counts:
    """What a plan has called so far (the broker's count; Monty's is the backstop)."""

    calls: int = 0
    reader: int = 0
    proposals: int = 0

    def exceeded(self, *, reader: bool, proposal: bool) -> bool:
        """Whether one more call of this kind passes a limit."""
        return (
            self.calls + 1 > MAX_CALLS
            or (reader and self.reader + 1 > MAX_READER_CALLS)
            or (proposal and self.proposals + 1 > MAX_PROPOSALS)
        )

    def add(self, *, reader: bool, proposal: bool) -> None:
        self.calls += 1
        self.reader += reader
        self.proposals += proposal


@dataclass
class Report:
    """What a plan did, built by code (the model's sentence about it is checked by the claim rails)."""

    status: Status = "done"
    limit: Limit | None = None
    error: str | None = None  # one of `ERROR_CLASSES`
    done: list[dict[str, str]] = field(default_factory=list)  # {tool, effect, summary_id}
    proposed: list[dict[str, str]] = field(default_factory=list)  # {approval_id, kind}
    refused: list[dict[str, str]] = field(default_factory=list)  # {tool, reason_code[, source_kind, source]}
    not_run: int = 0
    value: str | None = None

    def render(self) -> dict[str, Any]:
        """The result line: the calls that committed, the proposals that wait for their yes, at most
        `MAX_REFUSED_LISTED` refusals and a count of the rest, and what was never reached. A proposal is
        never `done`."""
        out: dict[str, Any] = {"status": self.status}
        if self.limit is not None:
            out["limit"] = self.limit
        if self.error is not None:
            out["error"] = self.error
        out["done"] = self.done
        out["proposed"] = self.proposed
        out["refused"] = self.refused[:MAX_REFUSED_LISTED]
        if len(self.refused) > MAX_REFUSED_LISTED:
            out["refused_more"] = len(self.refused) - MAX_REFUSED_LISTED
        out["not_run"] = self.not_run
        if self.value is not None:
            out["value"] = self.value
        return out
