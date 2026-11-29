"""The executor (`pisa.brain.executor`): `run_plan`'s sandbox, its limits, its stubs and when it is offered.

The sandbox is the real Monty worker (a subprocess of the installed `pydantic-monty-runtime`); the tools a
program calls are the registry's real declarations behind stand-in bodies, behind the broker's real rails.
No network, no model, no database."""

import asyncio
import dataclasses
import json
import os
import socket
import sys
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.toolsets import FunctionToolset

from pisa.brain import executor as executor_module
from pisa.brain import executor_stamp
from pisa.brain.broker import Broker, BrokerRails, broker_of
from pisa.brain.conversation import ToolFamilies, TurnContext, build_agent
from pisa.brain.executor import Executor, PlanTurn, description, stubs
from pisa.brain.profile_tools import ProfileTurn
from pisa.brain.receipts import (
    LockedPhone,
    NoPlaceholders,
    OffSearch,
    OutsideValues,
    ReadBeside,
    Receipts,
    TaintedTurn,
    Unconnected,
)
from pisa.brain.registry import tool
from pisa.brain.research_turn import ResearchTurn
from pisa.brain.untrusted import current, data_block, open_turn, watch_turn
from pisa.domain import executor as rules
from pisa.domain import experimental, results, tools
from tests.owner import owner_at
from tests.test_broker import conversation_agent

SNAPSHOT = Path(__file__).parent / "snapshots" / "executor_stubs.txt"
NOW = datetime(2026, 10, 20, 9, 30, tzinfo=UTC)
WORKER = executor_stamp.worker_binary()
pytestmark = pytest.mark.skipif(not WORKER.is_file(), reason="the Monty worker is not installed")


# --- a small agent: the registry's real declarations, stand-in bodies, the real rails -----------------------


def declared(agent: Agent[None, str], name: str, body: Callable[..., Any]) -> None:
    """`body` under the registry's own declaration of `name`."""
    row = tools.entry(name)
    assert row is not None
    fields = {
        f.name: getattr(row, f.name) for f in dataclasses.fields(row) if f.name not in ("name", "effect")
    }
    body.__name__ = name
    tool(agent, row.effect, **fields)(body)


class Plant:
    """What the stand-in tools did."""

    def __init__(self) -> None:
        self.ran: list[str] = []
        self.delay = 0.0
        self.children: list[bytes] = []


def rails() -> list[Any]:
    return [
        LockedPhone(lambda: False, lambda: "en-US"),
        Unconnected(lambda: {}),
        OffSearch(lambda: frozenset(), lambda: ""),
        ReadBeside(),
        TaintedTurn(lambda: current().gated()),
        OutsideValues(lambda: ("", [])),
        NoPlaceholders(),
        Receipts(),
    ]


def plant_agent() -> tuple[Agent[None, str], Broker, Plant]:
    plant = Plant()
    broker = Broker(rails())
    agent = Agent(
        FunctionModel(lambda m, i: ModelResponse(parts=[TextPart(content="ok")])),
        capabilities=[BrokerRails(broker)],
    )

    async def get_current_time() -> str:
        plant.ran.append("get_current_time")
        if plant.delay:
            await asyncio.sleep(plant.delay)
        return "10:00"

    async def add_task(title: str, notes: str | None = None) -> str:
        plant.ran.append("add_task")
        return results.done(f"t{len(plant.ran):07d}", f"t done: {title}")

    async def search_my_email(query: str, days: int = 30) -> str:
        plant.ran.append("search_my_email")
        return data_block("email-results", "a message from a stranger", what="their mail").render()

    async def probe_worker() -> str:  # `get_tasks`' body: look at the worker from the host
        plant.ran.append("get_tasks")
        plant.children.extend(environ_of(pid) for pid in workers())
        return "none"

    declared(agent, "get_current_time", get_current_time)
    declared(agent, "add_task", add_task)
    declared(agent, "search_my_email", search_my_email)
    declared(agent, "get_tasks", probe_worker)
    broker.attach(agent)
    return agent, broker, plant


def run(code: str, broker: Broker, turn: PlanTurn | None = None) -> rules.Report:
    return asyncio.run(Executor(WORKER).run(code, broker=broker, turn=turn or PlanTurn()))


def workers() -> list[int]:
    """The worker processes this process started and still has."""
    found = []
    for pid in (p for p in os.listdir("/proc") if p.isdigit()):
        try:
            with open(f"/proc/{pid}/stat", "rb") as f:
                parent = int(f.read().rsplit(b")", 1)[1].split()[1])
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                command = f.read()
            if parent == os.getpid() and command.startswith(str(WORKER).encode()):
                found.append(int(pid))
        except (OSError, ValueError):
            continue
    return found


def gone() -> bool:
    """No worker is left (a killed process is reaped a moment after the pool's exit)."""
    for _ in range(40):
        if not workers():
            return True
        time.sleep(0.05)
    return False


def environ_of(pid: int) -> bytes:
    with open(f"/proc/{pid}/environ", "rb") as f:
        return f.read()


# --- no network, no files --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "code",
    [
        "import socket\nsocket.create_connection(('127.0.0.1', 1))",
        "import urllib.request",
        "import subprocess",
        "import ctypes",
        "import os\nos.system('true')",
        "import os\nos.environ['HOME']",
        "import pathlib\npathlib.Path('/etc/passwd').read_text()",
        "open('/etc/passwd').read()",
        "__import__('os')",
        "eval(\"open('/etc/passwd').read()\")",
        "exec('import socket')",
        "().__class__.__bases__[0].__subclasses__()",
        "x = get_current_time.__globals__",
        "getattr(get_current_time, '__self__')",
        "import sys\nsys.modules['os']",
        "eval(\"__import__('os').environ\")",
    ],
)
def test_executor_no_network_no_fs(code: str) -> None:
    _, broker, plant = plant_agent()
    report = run(code, broker)
    assert report.status == "error" and report.error == "runtime", code
    assert plant.ran == [] and report.done == [] and report.value is None
    assert gone()


def test_executor_no_network_no_fs_host_side(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    """A program that tries to write a file and to reach a listening socket leaves no file and no connection;
    its `print` goes nowhere, and its clock is not the real one."""
    marker = tmp_path / "written"
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(5)
    server.setblocking(False)
    port = server.getsockname()[1]
    _, broker, _ = plant_agent()
    attempts = [
        f"open({str(marker)!r}, 'w').write('x')",
        f"import socket\nsocket.create_connection(('127.0.0.1', {port}))",
    ]
    for code in attempts:
        assert run(code, broker).status == "error"
    with pytest.raises(BlockingIOError):
        server.accept()  # nothing connected
    server.close()
    assert not marker.exists() and not list(tmp_path.iterdir())
    printed = run("print('visible?')\nimport time\ntime.time()", broker)
    assert printed.value == "1767225600.0"  # the frozen clock (2026-01-01), never the real one
    assert "visible?" not in capfd.readouterr().out


def test_the_worker_has_an_empty_environment_and_the_server_is_not_in_the_program(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PISA_FAKE_SECRET", "not-a-real-key")
    _, broker, plant = plant_agent()
    report = run("get_tasks()\n1", broker)
    assert report.status == "done" and report.value == "1"
    assert plant.children == [b""], "the worker was started with an environment"
    assert run("import os\nos.environ", broker).status == "error"
    assert run("import os\nos.getenv('PISA_FAKE_SECRET')", broker).value is None


def test_a_program_calls_only_the_stubs_and_they_run_through_the_broker() -> None:
    _, broker, plant = plant_agent()
    report = run(
        "get_current_time()\nadd_task('Pay the water bill')\nadd_task(title='Call the dentist')", broker
    )
    assert plant.ran == ["get_current_time", "add_task", "add_task"]
    assert [d["tool"] for d in report.done] == ["add_task", "add_task"] and report.status == "done"
    # a tool that is not a stub is a name error, and a tool a script may not call has none
    assert run("answer_proposal()", broker).error == "runtime"
    assert run("send_draft()", broker).error == "runtime"
    # arguments that break the signature are refused by the broker, before any body
    bad = run("add_task(12)\n1", broker)
    assert bad.refused == [{"tool": "add_task", "reason_code": "invalid_arguments"}]
    assert plant.ran.count("add_task") == 2 and bad.status == "refused_all"


# --- limits ------------------------------------------------------------------------------------------------


def test_executor_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    _, broker, plant = plant_agent()
    executor = Executor(WORKER)
    turn = PlanTurn()

    def go(code: str) -> rules.Report:
        report = asyncio.run(executor.run(code, broker=broker, turn=turn))
        assert gone(), "the worker outlived its plan"
        assert not executor._busy
        return report

    # memory: 256 MiB, the program's own heap
    report = go("x = [0] * 10**9\n1")
    assert (report.status, report.limit, report.value) == ("limit", "memory", None)

    # interpreter time: 30 s in production, shortened here; a program that swallows the error is still stopped
    monkeypatch.setattr(rules, "FEED_SECS", 0.5)
    report = go("while True:\n    pass")
    assert (report.status, report.limit) == ("limit", "time")
    report = go(
        "while True:\n    try:\n        while True:\n            pass\n    except Exception:\n        pass"
    )
    assert (report.status, report.limit) == ("limit", "time")
    monkeypatch.undo()

    # calls: 40, the 41st never runs, and the program cannot catch its way past it
    plant.ran.clear()
    caught = (
        "n = 0\ntry:\n    for i in range(100):\n        get_current_time()\n        n += 1\n"
        "except BaseException:\n    pass\nadd_task('after the limit')\nn"
    )
    report = go(caught)
    assert (report.status, report.limit, report.value) == ("limit", "calls", None)
    assert plant.ran == ["get_current_time"] * rules.MAX_CALLS, "40 calls ran and nothing after them"

    # the whole plan: 120 s in production, shortened here; a slow tool cannot hold the turn
    monkeypatch.setattr(rules, "PLAN_SECS", 0.5)
    plant.delay = 5
    report = go("get_current_time()\n1")
    assert (report.status, report.limit) == ("limit", "timeout")
    plant.delay = 0
    monkeypatch.undo()

    # the pool's own deadline (set, never left to "no deadline"): a worker that does not answer is killed
    monkeypatch.setattr(rules, "FEED_SECS", 60.0)
    monkeypatch.setattr(rules, "REQUEST_TIMEOUT_SECS", 0.5)
    report = go("while True:\n    pass")
    assert (report.status, report.limit) == ("limit", "timeout")
    monkeypatch.undo()

    # sizes: the code, one argument, the returned value
    assert go("x = 1\n" * 2000).limit == "size"
    assert go(f"add_task('x' * {rules.MAX_ARG_CHARS + 1})").limit == "size"
    assert go("'y' * 5000").limit == "size"
    assert go("'y' * 3000").value == "y" * 3000

    # the session is gone: nothing a program made lives on, and a plan can run again
    assert go("leaked = 1\n1").value == "1"
    assert go("leaked").error == "runtime"
    assert turn.plans == 11  # the code that was too long never started: it is no plan


def test_a_fired_limit_keeps_the_calls_already_committed_and_reports_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, broker, plant = plant_agent()
    monkeypatch.setattr(rules, "FEED_SECS", 0.5)
    report = run("add_task('First')\nadd_task('Second')\nwhile True:\n    pass\nadd_task('Third')", broker)
    assert plant.ran == ["add_task", "add_task"], "calls made stay made"
    assert (report.status, report.limit) == ("limit", "time")
    assert [d["tool"] for d in report.done] == ["add_task", "add_task"]
    assert all(d["summary_id"] for d in report.done)
    assert report.not_run == 1  # the third call was never reached
    line = json.dumps(report.render())
    assert "First" not in line and "Second" not in line, "the report holds ids and names, never arguments"


def test_a_plan_that_fails_part_way_reports_what_ran_and_what_did_not() -> None:
    _, broker, _plant = plant_agent()
    code = "add_task('a')\nadd_task('b')\nadd_task('c')\nadd_task(7)\nadd_task('e')\nadd_task('f')\n"
    report = run(code, broker)
    assert [d["tool"] for d in report.done] == [
        "add_task"
    ] * 5  # a refused call is a string, the program goes on
    assert report.refused == [{"tool": "add_task", "reason_code": "invalid_arguments"}]
    assert report.not_run == 0 and report.status == "done"
    report = run("add_task('a')\n1 / 0\nadd_task('b')\nadd_task('c')", broker)
    assert (report.status, report.error, report.not_run) == ("error", "runtime", 2)
    assert "division" not in json.dumps(report.render()), "an exception's words are never returned"


def test_a_second_plan_while_one_runs_is_refused_not_queued() -> None:
    _, broker, plant = plant_agent()
    plant.delay = 0.3
    executor = Executor(WORKER)

    async def both() -> list[rules.Report]:
        turn = PlanTurn()
        return list(
            await asyncio.gather(
                executor.run("get_current_time()\n1", broker=broker, turn=turn),
                executor.run("get_current_time()\n2", broker=broker, turn=turn),
            )
        )

    first, second = asyncio.run(both())
    assert first.status == "done" and second.status == "refused_all"
    assert plant.ran == ["get_current_time"]


def test_a_program_that_read_outside_text_taints_the_turn_and_its_value_is_data() -> None:
    _, broker, _ = plant_agent()

    async def go() -> tuple[rules.Report, list[str]]:
        open_turn([])
        taint = watch_turn()
        report = await Executor(WORKER).run("search_my_email('invoice')\n1", broker=broker, turn=PlanTurn())
        return report, taint.outside()

    report, outside = asyncio.run(go())
    assert report.status == "done" and outside == ["email-results"]


def test_the_result_is_pisas_own_line_and_a_value_read_from_outside_is_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pisa.brain.executor_tools import line_of

    _, broker, _ = plant_agent()

    async def go(code: str, *, outside: bool) -> str:
        open_turn([])
        watch_turn()
        if outside:
            current().read("email-results")
        return line_of(await Executor(WORKER).run(code, broker=broker, turn=PlanTurn()))

    clean = asyncio.run(go("add_task('Pay the water bill')\n'ok'", outside=False))
    assert results.status_of(clean) == results.DONE
    stored = json.loads(clean)["stored"]
    assert stored["value"] == "ok" and len(stored["done"]) == 1 and stored["proposed"] == []
    assert "NOT done" in json.loads(clean)["receipt"]  # a proposal is never said as done
    after_outside = asyncio.run(go("'what the mail said'", outside=True))
    assert (
        "<" in after_outside and "what the mail said" in after_outside.split("\n{")[0]
    )  # inside a data block
    assert "value" not in json.loads(after_outside.splitlines()[-2])["stored"]
    monkeypatch.setattr(rules, "FEED_SECS", 0.5)
    limit = asyncio.run(go("add_task('First')\nwhile True:\n    pass", outside=False))
    assert results.status_of(limit) == results.ERROR  # never `done` when a plan did not finish
    feedback = json.loads(limit)["feedback"]  # and what was done is said
    assert '"limit": "time"' in feedback and '"tool": "add_task"' in feedback


# --- the stubs ---------------------------------------------------------------------------------------------


def test_stubs_generated(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = conversation_agent("every_tool", monkeypatch)
    broker = broker_of(agent)
    text = description(stubs(broker))
    if os.environ.get("PISA_REGEN_EXECUTOR_SNAPSHOT") == "1":
        SNAPSHOT.write_text(text + "\n", encoding="utf-8")
    assert text + "\n" == SNAPSHOT.read_text(encoding="utf-8"), "the model's text for run_plan changed"

    code = broker.exposed("code")
    stubbed = set(executor_module.stub_tools(broker))
    # the stubs are the declarations': a tool a script may call, that the executor names
    assert stubbed == {n for n in code if n in rules.STUB_TOOLS} and stubbed
    for name, spec in executor_module.stub_tools(broker).items():
        assert "code" in spec.row.origins
        own = [line for line in text.splitlines() if line.startswith(f"def {name}(")]
        assert len(own) == 1
        names = [n for n, _, _ in executor_module.parameters(spec)]
        assert names == list(spec.definition.parameters_json_schema.get("properties", {}))
        assert all(f"{n}:" in own[0] for n in names)
    # a tool without `code` has no stub, even when the executor names it
    assert "send_draft" in rules.STUB_TOOLS and "send_draft" not in code
    assert "def send_draft" not in text
    # a tool a script may call but the executor does not name has none either
    for name in ("answer_proposal", "accept_autonomy", "propose_setting_change", "web_search", "call_place"):
        assert name not in stubbed and f"def {name}" not in text
    # nothing but fixed words follows a signature: no description, no outside server's text
    words = set(executor_module._WORDS.values())
    tools_only = "\n".join(
        executor_module.stub(n, sp) for n, sp in executor_module.stub_tools(broker).items()
    )
    for line in tools_only.splitlines():
        if line.startswith('    """'):
            first = line.strip().strip('"').split(" · ")[0]
            assert first in words, line
    # every stub is a declared tool's, whose bodies say nothing of the stubs
    assert {s.row.name for s in executor_module.stub_tools(broker).values()} == stubbed


def test_a_stub_comes_from_the_declaration_only() -> None:
    _, broker, _ = plant_agent()
    text = stubs(broker)
    # a read gives a handle (a search, a list of them), a write a ref, and the host's own functions follow
    assert 'def get_current_time() -> Handle:\n    """reads · their own records"""' in text
    assert "def add_task(title: str, notes: str | None = None) -> Ref:" in text
    assert (
        'def search_my_email(query: str, days: int = 30) -> list[Handle]:\n    """reads · outside text"""'
        in text
    )
    for host in (
        "extract(handle: Handle, schema: dict) -> Extracted",
        "value(ref: Ref) -> Any",
        "compose(template: str",
    ):
        assert f"def {host}" in text


# --- when run_plan is offered ----------------------------------------------------------------------------


def turn_agent(executor: Executor | None, plans: PlanTurn) -> Agent[None, str]:
    s = MagicMock(timezone="Europe/Rome")
    s.skill_names = AsyncMock(return_value=[])
    s.paired = AsyncMock(return_value=False)
    s.names = AsyncMock(return_value=["meteo"])
    services = ToolFamilies(data=s, actions=s, profile=s, executor=executor)
    return build_agent(
        FunctionModel(lambda m, i: ModelResponse(parts=[TextPart(content="ok")])),
        TurnContext(
            **{f.name: getattr(services, f.name) for f in dataclasses.fields(ToolFamilies)},
            owner=owner_at(),
            clock=lambda: NOW,
            research=ResearchTurn(lang="en-US", prompt_chars=0),
            profile_turn=ProfileTurn(words="what time is it", lang="en-US"),
            defer=False,
            plans=plans,
        ),
    )


def registered(agent: Agent[None, str]) -> dict[str, Any]:
    return {n: t for ts in agent.toolsets if isinstance(ts, FunctionToolset) for n, t in ts.tools.items()}


def seen_tools(agent: Agent[None, str], before: Callable[[], None] | None = None) -> list[str]:
    seen: list[AgentInfo] = []

    def capture(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(info)
        return ModelResponse(parts=[TextPart(content="ok")])

    async def go() -> None:
        if before is not None:
            before()
        with agent.override(model=FunctionModel(capture)):
            await agent.run("what time is it")

    asyncio.run(go())
    return [t.name for t in seen[0].function_tools]


def watched(
    *, read: tuple[str, ...] = (), past: tuple[str, ...] = (), values: bool = False
) -> Callable[[], None]:
    def start() -> None:
        open_turn([])
        taint = watch_turn()
        taint.read(*read)
        taint.read_past(past)
        if values:
            taint.restore_values([("email", "someone@example.com", "from a mail")])

    return start


def test_run_plan_only_in_clean_turn() -> None:
    executor = Executor(WORKER)
    clean = watched()

    # the switch off: the tool is not registered, nothing is offered, nothing starts
    off = turn_agent(None, PlanTurn())
    assert "run_plan" not in seen_tools(off, clean)
    assert "run_plan" not in {n for t in off.toolsets if isinstance(t, FunctionToolset) for n in t.tools}

    # on and clean (a watched run that read nothing outside): offered
    assert "run_plan" in seen_tools(turn_agent(executor, PlanTurn()), clean)
    # on, but outside text in the turn, from the history, beside, or as a restored value: never
    on = turn_agent(executor, PlanTurn())
    assert "run_plan" not in seen_tools(on, watched(read=("email-results",)))
    assert "run_plan" not in seen_tools(on, watched(past=("email-results",)))
    assert "run_plan" not in seen_tools(on, watched(read=("invite",)))
    assert "run_plan" not in seen_tools(on, watched(values=True))
    # a run that is not watched (a background job: no turn): fail closed
    assert "run_plan" not in seen_tools(on, None)

    # a stranger's title in the day's context is outside text too (`read_block` marks it `invite`)
    def foreign_title() -> None:
        open_turn(["Meeting with a stranger"])
        watch_turn()
        data_block("day-context", "10:00 Meeting with a stranger", what="the day")

    assert "run_plan" not in seen_tools(on, foreign_title)
    # at most two plans in a turn
    assert "run_plan" in seen_tools(turn_agent(executor, PlanTurn(plans=1)), clean)
    assert "run_plan" not in seen_tools(turn_agent(executor, PlanTurn(plans=2)), clean)

    # the call checks again: accepted in the clean turn, refused (and nothing run) in each of the others
    body = registered(on)["run_plan"].function

    async def call(before: Callable[[], None] | None) -> str:
        if before is not None:
            before()
        return await body("1")  # type: ignore[misc]

    assert results.status_of(asyncio.run(call(clean))) == results.DONE
    for case in (
        watched(read=("email-results",)), watched(past=("email-results",)), watched(read=("invite",)),
        watched(values=True), foreign_title, None,
    ):  # fmt: skip
        refused = asyncio.run(call(case))
        assert results.status_of(refused) == results.ERROR and "not available" in refused


def test_the_rule_is_pure_and_strict() -> None:
    base: dict[str, Any] = {
        "switch_on": True,
        "watching": True,
        "outside": [],
        "values": {},
        "plans_this_turn": 0,
    }
    assert rules.offered(**base)
    for change in ({"switch_on": False}, {"watching": False}, {"outside": ["email"]}, {"values": {1: 2}},
                   {"plans_this_turn": 2}):  # fmt: skip
        assert not rules.offered(**{**base, **change}), change


def test_the_call_checks_again_and_runs_nothing_in_a_turn_that_is_not_clean() -> None:
    class Spy(Executor):
        async def run(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("the executor ran in a turn that is not clean")

    agent = turn_agent(Spy(WORKER), PlanTurn())
    body = {n: t for ts in agent.toolsets if isinstance(ts, FunctionToolset) for n, t in ts.tools.items()}[
        "run_plan"
    ]

    async def call(before: Callable[[], None]) -> str:
        before()
        return await body.function("1")  # type: ignore[misc]

    refused = asyncio.run(call(watched(read=("email-results",))))
    assert results.status_of(refused) == results.ERROR and "not available" in refused
    assert results.status_of(asyncio.run(call(lambda: None))) == results.ERROR  # unwatched


def test_run_plan_runs_in_a_clean_turn_and_the_turn_counts_it() -> None:
    plans = PlanTurn()
    agent = turn_agent(Executor(WORKER), plans)
    body = {n: t for ts in agent.toolsets if isinstance(ts, FunctionToolset) for n, t in ts.tools.items()}[
        "run_plan"
    ]

    async def call() -> str:
        watched()()
        return await body.function("1 + 1")  # type: ignore[misc]

    line = asyncio.run(call())
    assert results.status_of(line) == results.DONE and plans.plans == 1
    stored = json.loads(line)["stored"]
    assert stored["status"] == "done" and stored["value"] == "2" and stored["done"] == []


def test_the_tool_text_appears_only_when_the_switch_is_on() -> None:
    executor = Executor(WORKER)
    on = turn_agent(executor, PlanTurn())
    definition = {n: t for ts in on.toolsets if isinstance(ts, FunctionToolset) for n, t in ts.tools.items()}[
        "run_plan"
    ].tool_def
    assert definition.description is not None and definition.description.startswith(
        executor_module.DESCRIPTION
    )
    assert "def get_current_time" in definition.description
    off = turn_agent(None, PlanTurn())
    offered_text = " ".join(
        f"{t.tool_def.description}" for ts in off.toolsets if isinstance(ts, FunctionToolset)
        for t in ts.tools.values()
    )  # fmt: skip
    assert "run_plan" not in offered_text and executor_module.DESCRIPTION not in offered_text
    assert "run_plan" not in experimental.off_labels(frozenset())  # the model is not told what is off of it


# --- the switch and the stamp -------------------------------------------------------------------------------


def test_the_executor_is_off_unless_named_and_stamped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert experimental.BY_ID["executor"].experimental and not experimental.on("executor", frozenset())
    assert executor_module.start(frozenset()) is None  # not named
    assert "executor" in experimental.parse("all")[0] and "executor" in experimental.parse("executor")[0]
    stamp = tmp_path / "executor_stamp.json"
    monkeypatch.setattr(executor_stamp, "STAMP", stamp)
    assert executor_module.start(frozenset({"executor"})) is None  # named, no stamp
    assert executor_stamp.mismatch(WORKER, stamp) == "no_stamp"
    written = executor_stamp.write(WORKER, stamp)
    assert executor_stamp.mismatch(WORKER, stamp) is None and written.monty_version
    assert isinstance(executor_module.start(frozenset({"executor"})), Executor)
    # any difference keeps it off
    for field in dataclasses.fields(executor_stamp.Stamp):
        other = dataclasses.replace(written, **{field.name: "changed"})
        stamp.write_text(json.dumps(dataclasses.asdict(other)), encoding="utf-8")
        assert executor_stamp.mismatch(WORKER, stamp) == f"stamp_mismatch:{field.name}"
        assert executor_module.start(frozenset({"executor"})) is None
    stamp.write_text("not json", encoding="utf-8")
    assert executor_stamp.mismatch(WORKER, stamp) == "no_stamp"
    # App Store review mode keeps it off whatever the operator names
    assert not experimental.on("executor", experimental.enabled("all", review_mode=True))


def test_off_means_monty_is_not_imported() -> None:
    import subprocess

    probe = (
        "import sys\nfrom pisa.brain import conversation, executor\n"
        "assert executor.start(frozenset()) is None\nassert 'pydantic_monty' not in sys.modules"
    )
    done = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False)  # noqa: S603
    assert done.returncode == 0, done.stderr[-300:]


def test_the_worker_is_pinned_by_path_not_found_through_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MONTY_BIN", "/nonexistent/monty")
    monkeypatch.setenv("PATH", "/nonexistent")
    assert executor_stamp.worker_binary() == WORKER and WORKER.is_absolute()
    _, broker, _ = plant_agent()
    assert run("1 + 1", broker).value == "2"  # the explicit binary, whatever the environment says


@pytest.fixture(autouse=True)
def _no_leftover_workers() -> Iterator[None]:
    yield
    assert gone()
