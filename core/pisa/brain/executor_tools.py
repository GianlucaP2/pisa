"""`run_plan(code)`: the one tool that runs a program (`pisa.brain.executor`). Registered only on an install
where the executor is on (the switch and its stamp), and offered to the model only in a turn that has read no
outside text (`pisa.domain.executor.offered`, asked before each request and again here when it is called)."""

import json

from pydantic_ai import Agent

from pisa.brain import untrusted
from pisa.brain.broker import Broker
from pisa.brain.executor import Executor, PlanTurn, description, offered, stubs
from pisa.brain.registry import tool
from pisa.domain import results
from pisa.domain.executor import Report
from pisa.domain.tool_output import RESULT


def add_executor_tools(agent: Agent[None, str], executor: Executor, broker: Broker, turn: PlanTurn) -> None:
    @tool(agent, "spend", own_line=True, output=RESULT, description=description(stubs(broker)))
    async def run_plan(code: str) -> str:
        """Run a short program that calls Pisa's functions.

        Args:
            code: the Python program; its last expression is the result.
        """
        if not offered(True, turn):  # the control: the tool list's check is the first
            return results.error(
                "run_plan: not done: a program is not available in this turn",
                "Nothing was done. Do it with the tools one by one.",
            )
        report = await executor.run(code, broker=broker, turn=turn)
        return line_of(report)


def line_of(report: Report) -> str:
    """The plan's result as Pisa's own line (`results`), built by code from what the calls did: `stored` holds
    the report. A plan that did not finish is an error line (its report in the feedback), never `done`, and
    a proposal is said as waiting for their yes, never as done. What the program returned is data: when the
    turn has read outside text it goes in a data block, which marks the turn too."""
    shown = report.render()
    value = shown.pop("value", None)
    receipt = (
        f"plan {report.status}: {len(report.done)} done, {len(report.proposed)} proposed (waiting for their "
        f"yes, NOT done), {len(report.refused)} refused, {report.not_run} not run"
    )
    block = ""
    if value is not None and untrusted.current().outside():
        block = untrusted.data_block("plan-result", value, what="what a program returned").render()
    elif value is not None:
        shown["value"] = value
    if report.status == "done":
        line = results.done(None, receipt, stored=shown)
    else:
        line = results.error(
            receipt, f"Calls already made stay made. {json.dumps(shown, ensure_ascii=False)}"
        )
    return results.within(block, line) if block else line
