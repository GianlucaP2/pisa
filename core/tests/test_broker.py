"""The broker (`pisa.brain.broker`): one rail chain for every door, and the in-process MCP face over it.

The chat model's definitions are proved unchanged by `tests/test_tool_definitions_snapshot.py` and
`tests/test_core_manifest.py`, which this change leaves as they were."""

import asyncio
import copy
import dataclasses
import inspect
import json
import pkgutil
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import jsonschema
import pytest
from pydantic import ValidationError
from pydantic_ai import Agent
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.profiles.openai import OpenAIJsonSchemaTransformer
from pydantic_ai.toolsets import FunctionToolset

from pisa.brain import broker as broker_module
from pisa.brain.broker import Broker, BrokerRails, Call, Handler, Rail, broker_of
from pisa.brain.drawing_tools import DrawingAsk, DrawingTurn, SeenResults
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
from pisa.brain.untrusted import current, data_block, watch_turn
from pisa.domain import labels as lab
from pisa.domain import results, tool_table
from pisa.domain import tools as declared
from pisa.domain.tool_output import RESULT, TEXT
from tests.owner import owner_at
from tests.test_tool_definitions_snapshot import DEFAULT_KINDS, KINDS

MCP_SNAPSHOT = Path(__file__).parent / "snapshots" / "mcp_tools.json"
NOW = datetime(2026, 10, 20, 9, 30, tzinfo=UTC)
# the ten rails, outermost first
RAIL_ORDER = [
    "LockedPhone", "Unconnected", "OffSearch", "DrawingAsk", "SeenResults",
    "ReadBeside", "TaintedTurn", "OutsideValues", "NoPlaceholders", "Receipts",
]  # fmt: skip


def conversation_agent(
    kind: str, monkeypatch: pytest.MonkeyPatch, *, default: bool = False
) -> Agent[None, str]:
    """The conversation agent of a turn of this kind (stand-in services), built as the snapshot test does."""
    from pisa.brain.conversation import ToolFamilies, TurnContext, build_agent, families
    from pisa.brain.profile_tools import ProfileTurn
    from pisa.brain.research_turn import ResearchTurn
    from pisa.domain import connectors as connector_rules
    from pisa.domain import experimental

    words, voice, defer, box, origin, kept, findings = KINDS[kind]
    monkeypatch.setenv("PISA_DRAWING_BOX", "on" if box else "off")

    def quiet(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="ok")])

    s = MagicMock(timezone="Europe/Rome")
    s.skill_names = AsyncMock(return_value=[])
    s.paired = AsyncMock(return_value=False)
    s.names = AsyncMock(return_value=["meteo"])

    async def noop(_: Any) -> bool:
        return True

    async def kept_note(_: str) -> None:
        return None

    research = ResearchTurn(lang="it-IT", prompt_chars=0)
    if findings:
        research.earlier, research.earlier_at = {"shown": [], "pages": []}, "14:05"
    drawing = DrawingTurn(
        lang="it-IT", words=words, origin=origin, kept={"basis": "knowledge"} if kept else None
    )
    services = ToolFamilies(data=s, places=s, actions=s, profile=s, views=s, spaces=s, trips=s, people=s,
        rituals=(s, s), autopilot=s, handoffs=s, money=s, public=(s, s), world=s, explore=s, sources=s,
        loops=s, memoria=s, learn=s, night=s, memory=s, settings=s)  # fmt: skip

    async def app_action(target: str, ident: str | None) -> str:
        return "ok"

    enabled = frozenset[str]() if default else experimental.ALL
    withheld = experimental.tools_off(enabled) | (connector_rules.tools_off({}) if default else frozenset())
    return build_agent(
        FunctionModel(quiet),
        TurnContext(**families(services, enabled), owner=owner_at(clock=lambda: NOW), clock=lambda: NOW,
        compose=noop, call=noop, research=research, decided=s, defer=defer, voice=voice, team=kept_note,
        drawing=drawing, profile_turn=ProfileTurn(words=words, lang="it-IT"), withheld=withheld,
        app_action=app_action)
    )  # fmt: skip


ALL_KINDS = [*KINDS, *DEFAULT_KINDS]


def agent_of(kind: str, monkeypatch: pytest.MonkeyPatch) -> Agent[None, str]:
    base = DEFAULT_KINDS.get(kind)
    return conversation_agent(base or kind, monkeypatch, default=base is not None)


def offered(agent: Agent[None, str]) -> dict[str, Any]:
    """Every tool the agent registers (the deferred ones too), in registration order."""
    found: dict[str, Any] = {}
    for toolset in agent.toolsets:
        if isinstance(toolset, FunctionToolset):
            found.update(toolset.tools)
    return found


class Spy(Rail):
    """A rail that records (origin, tool, rail) and passes the call on."""

    def __init__(self, inner: Rail, log: list[tuple[str, str, str]]) -> None:
        self.inner, self.log = inner, log

    @property
    def name(self) -> str:
        return self.inner.name

    async def wrap(self, call: Call, handler: Handler) -> Any:
        self.log.append((call.origin, call.name, self.inner.name))
        return await self.inner.wrap(call, handler)


def the_ten_rails() -> list[Rail]:
    """The ten rails, with stand-ins for the turn's own state (a clean, connected, unlocked turn)."""
    drawing = DrawingTurn(lang="it-IT")
    return [
        LockedPhone(lambda: False, lambda: "it-IT"),
        Unconnected(lambda: {}),
        OffSearch(lambda: frozenset(), lambda: ""),
        DrawingAsk(drawing),
        SeenResults(drawing),
        ReadBeside(),
        TaintedTurn(lambda: current().gated()),
        OutsideValues(lambda: ("", [])),
        NoPlaceholders(),
        Receipts(),
    ]


def small_agent(
    rails: list[Rail], script: Callable[[list[ModelMessage]], ModelResponse] | None = None
) -> tuple[Agent[None, str], Broker, dict[str, int]]:
    """An agent with three real declarations (a clock, an outside read, a call) behind `rails`, and the count
    of each body's runs."""
    ran = {"get_current_time": 0, "app_help": 0, "call_place": 0}
    broker = Broker(rails)

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if script is None:
            return ModelResponse(parts=[TextPart(content="ok")])
        return script(messages)

    agent = Agent(FunctionModel(model), capabilities=[BrokerRails(broker)])

    @tool(agent, "read", own=True, tier="voice", reads_nothing=True, output=TEXT)
    def get_current_time() -> str:
        ran["get_current_time"] += 1
        return "10:00"

    @tool(agent, "read", outside="app-map", tier="always", output=TEXT)
    def app_help() -> str:
        ran["app_help"] += 1
        return data_block("app-map", "the screens", what="the app's screens").render()

    @tool(agent, "outward", phone_act="pisa.call", origins=("chat",), output=RESULT)
    def call_place() -> str:
        ran["call_place"] += 1
        return "called"

    broker.attach(agent)
    return agent, broker, ran


def the_model_calls(*names: str) -> Callable[[list[ModelMessage]], ModelResponse]:
    """A scripted model: one call per round, in order, then its words."""

    def script(messages: list[ModelMessage]) -> ModelResponse:
        round_ = sum(isinstance(m, ModelResponse) for m in messages)
        if round_ < len(names):
            return ModelResponse(parts=[ToolCallPart(tool_name=names[round_], args={})])
        return ModelResponse(parts=[TextPart(content="done")])

    return script


# --- one chain ---------------------------------------------------------------------------------------------


def test_broker_rail_order(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = agent_of("text", monkeypatch)
    assert [r.name for r in broker_of(agent).rails] == RAIL_ORDER
    assert [r.name for r in Broker(the_ten_rails()).rails] == RAIL_ORDER


def test_broker_single_path() -> None:
    log: list[tuple[str, str, str]] = []
    agent, broker, ran = small_agent([], the_model_calls("get_current_time"))
    broker.rails = tuple(Spy(r, log) for r in the_ten_rails())

    asyncio.run(agent.run("che ore sono?"))  # the chat door: Pydantic AI, then the capability
    assert ran["get_current_time"] == 1
    assert log == [("chat", "get_current_time", name) for name in RAIL_ORDER]

    log.clear()
    said = asyncio.run(broker.call("get_current_time", {}, "code"))  # the code door
    assert ran["get_current_time"] == 2 and "10:00" in said
    assert log == [("code", "get_current_time", name) for name in RAIL_ORDER]

    log.clear()
    asyncio.run(broker.call("get_current_time", {}, "mcp"))
    assert [origin for origin, _, _ in log] == ["mcp"] * 10 and ran["get_current_time"] == 3


def test_the_chat_agent_has_one_capability_around_a_tool_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ten rails are the broker's: no capability of the brain wraps a tool call but `BrokerRails`."""
    import pisa.brain

    for info in pkgutil.walk_packages(pisa.brain.__path__, "pisa.brain."):
        module = __import__(info.name, fromlist=["_"])
        for _, cls in inspect.getmembers(module, inspect.isclass):
            if issubclass(cls, AbstractCapability) and cls.__module__ == module.__name__:
                hooks = {"wrap_tool_execute", "after_tool_execute", "before_tool_execute"} & set(vars(cls))
                assert cls is BrokerRails or not hooks, f"{cls.__name__} wraps tool calls outside the broker"
    agent = agent_of("text", monkeypatch)
    found = [c for c in agent.root_capability.capabilities if isinstance(c, BrokerRails)]  # type: ignore[attr-defined]
    assert len(found) == 1 and found[0].broker is broker_of(agent)


def test_a_forced_call_for_a_tool_code_may_not_make_never_enters_a_rail_or_a_body() -> None:
    log: list[tuple[str, str, str]] = []
    _, broker, ran = small_agent([])
    broker.rails = tuple(Spy(r, log) for r in the_ten_rails())
    for name in ("call_place", "finish", "ask_choice", "search_tools", "nothing_of_the_kind"):
        said = asyncio.run(broker.call(name, {}, "code"))
        assert results.status_of(said) == results.ERROR and "not done" in said, name
    assert log == [] and ran["call_place"] == 0


def test_a_code_call_is_checked_on_its_labels_and_a_script_approves_none_of_its_calls() -> None:
    """The per-call checks of the `code` door (`broker.check_code`): each call brings the labels of its own
    arguments, a call that brings none has every argument `derived_untrusted`, and a refusal comes before any
    rail or body. Nothing a call proved carries over to the next one."""
    log: list[tuple[str, str, str]] = []
    ran: list[str] = []
    broker = Broker(the_ten_rails())
    agent = Agent(
        FunctionModel(lambda m, i: ModelResponse(parts=[TextPart(content="ok")])),
        capabilities=[BrokerRails(broker)],
    )
    row = declared.entry("move_event")
    assert row is not None
    fields = {
        f.name: getattr(row, f.name) for f in dataclasses.fields(row) if f.name not in ("name", "effect")
    }

    async def move_event(event: str, start: str) -> str:
        ran.append(event)
        return results.done("m0000001", "moved")

    tool(agent, row.effect, **fields)(move_event)
    broker.attach(agent)
    broker.rails = tuple(Spy(r, log) for r in the_ten_rails())
    args = {"event": "ev1", "start": "09:00"}

    unlabelled = asyncio.run(broker.call("move_event", args, "code"))  # no labels: every argument derived
    assert "target_untrusted" in unlabelled and ran == [] and log == []
    clean = lab.CodeCall("p1", "move_event", {"event": lab.STORE, "start": lab.PLAN}, {})
    assert results.status_of(asyncio.run(broker.call("move_event", args, "code", clean))) == results.DONE
    assert ran == ["ev1"] and len(log) == len(RAIL_ORDER)  # the whole chain, once
    again = asyncio.run(broker.call("move_event", args, "code"))  # the first call's proof is not the second's
    assert "target_untrusted" in again and ran == ["ev1"]
    dirty = lab.CodeCall("p1", "move_event", {"event": lab.untrusted("example.org"), "start": lab.PLAN}, {})
    assert "target_untrusted" in asyncio.run(broker.call("move_event", args, "code", dirty)) and ran == [
        "ev1"
    ]
    # the MCP door and the chat door are not the plan's: they bring no labels and are not asked for any
    assert results.status_of(asyncio.run(broker.call("move_event", args, "mcp"))) == results.DONE


def test_the_refusals_are_the_same_rail_on_both_doors() -> None:
    """After outside text, an act that reaches someone else is refused by `TaintedTurn`, before its body,
    whichever door the call came in by."""

    async def chat() -> tuple[str, int]:
        agent, _, ran = small_agent(the_ten_rails(), the_model_calls("app_help", "call_place"))
        watch_turn()
        run = await agent.run("cerca")
        refused = [
            str(p.content)
            for m in run.all_messages()
            for p in getattr(m, "parts", [])
            if getattr(p, "tool_name", "") == "call_place" and hasattr(p, "content")
        ]
        return refused[0], ran["call_place"]

    said, bodies = asyncio.run(chat())
    assert bodies == 0 and "this turn carries outside text" in said

    async def code(origin: Any) -> tuple[Any, int]:
        _, broker, ran = small_agent(the_ten_rails())
        watch_turn()
        await broker.call("app_help", {}, origin)

        async def body(args: Any) -> str:
            ran["call_place"] += 1
            return "called"

        return await broker.dispatch(Call("call_place", {}, origin), body), ran["call_place"]

    for origin in ("code", "mcp"):
        said, bodies = asyncio.run(code(origin))
        assert bodies == 0 and "this turn carries outside text" in said, origin


def test_a_read_of_outside_text_marks_the_turn_whichever_door_it_came_in_by() -> None:
    """A tool's own body marks the turn (`data_block`); the broker adds nothing and loses nothing."""

    async def by_chat() -> list[str]:
        agent, _, _ = small_agent(the_ten_rails(), the_model_calls("app_help"))
        watch_turn()
        await agent.run("cerca")
        return current().outside_now()

    async def by_code(origin: Any) -> list[str]:
        _, broker, _ = small_agent(the_ten_rails())
        watch_turn()
        assert current().outside_now() == []
        await broker.call("app_help", {}, origin)
        return current().outside_now()

    async def own_read_by_code() -> list[str]:
        _, broker, _ = small_agent(the_ten_rails())
        watch_turn()
        await broker.call("get_current_time", {}, "code")  # the clock reads no outside text
        return current().outside_now()

    assert asyncio.run(by_chat()) == ["app-map"]
    assert asyncio.run(by_code("code")) == ["app-map"]
    assert asyncio.run(by_code("mcp")) == ["app-map"]
    assert asyncio.run(own_read_by_code()) == []


def test_a_receipt_is_the_same_on_both_doors() -> None:
    """A write that answers in words gets Pisa's line from the same rail, from code too."""
    broker = Broker(the_ten_rails())
    agent = Agent(FunctionModel(lambda m, i: ModelResponse(parts=[TextPart(content="ok")])))

    @tool(agent, "own_write", lists=("write",), output=RESULT)
    def answer_intention() -> str:
        return "Noted."

    broker.attach(agent)
    said = asyncio.run(broker.call("answer_intention", {}, "code"))
    assert results.status_of(said) == results.DONE and "answer_intention: Noted." in said


# --- the MCP face ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ALL_KINDS)
def test_mcp_list_matches_registry(kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    agent = agent_of(kind, monkeypatch)
    broker = broker_of(agent)
    registered = offered(agent)
    assert "search_tools" not in registered
    assert set(registered) <= {t.name for t in tool_table.ROWS}  # every offered tool has a declaration
    expected = [
        name
        for name, t in registered.items()
        if "code" in broker.specs()[name].row.origins and not t.function_schema.takes_ctx
    ]
    listed = broker.list_tools()
    assert [t.name for t in listed] == expected and expected
    for t in listed:
        definition = registered[t.name].tool_def
        assert t.input_schema == definition.parameters_json_schema, t.name
        assert t.description == definition.description, t.name
        assert t.output_schema is None
    # what code may not call is not listed: what reaches someone else, what shows on the screen, what has its
    # own rail, what needs the turn's context
    for name in set(registered) - set(expected):
        row = broker.specs()[name].row
        assert (
            row.shows
            or row.own_rail
            or row.effect in ("outward", "spend")
            or registered[name].function_schema.takes_ctx
            or "code" not in row.origins
        ), name


def test_mcp_list_serves_over_the_in_memory_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp.client import Client

    broker = broker_of(agent_of("every_tool", monkeypatch))

    async def listed() -> list[Any]:
        async with Client(broker.server()) as client:
            return (await client.list_tools()).tools

    tools = asyncio.run(listed())
    direct = broker.list_tools()
    assert [t.name for t in tools] == [t.name for t in direct]
    assert [t.model_dump(by_alias=True, exclude_none=True) for t in tools] == [
        t.model_dump(by_alias=True, exclude_none=True) for t in direct
    ]


def test_the_mcp_server_is_built_only_when_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = broker_of(agent_of("text", monkeypatch))
    assert broker._server is None  # pyright: ignore[reportPrivateUsage]
    assert broker.server() is broker.server()


def expected_hints(row: Any) -> dict[str, bool]:
    """The rule, written out again: what a client may rely on, from the row alone."""
    read = row.effect == "read"
    out: dict[str, bool] = {"readOnlyHint": read}
    if not read:
        out["destructiveHint"] = row.effect in ("outward", "spend") or "remove" in row.changes
    out["openWorldHint"] = (not row.own) if read else row.effect in ("outward", "spend")
    return out


@pytest.mark.parametrize("row", tool_table.ROWS, ids=lambda r: r.name)
def test_mcp_annotations_from_policy(row: Any) -> None:
    hints = broker_module.annotations_for(row)
    assert hints == expected_hints(row)
    assert "idempotentHint" not in hints  # nothing in a declaration says it
    if row.effect in ("outward", "spend"):  # an act that reaches someone else is chat's alone
        assert row.origins == ("chat",) and hints["destructiveHint"] and hints["openWorldHint"]
    if row.effect == "read":
        assert hints["readOnlyHint"] and "destructiveHint" not in hints
    marks = broker_module.marks_for(row)
    if row.effect != "read":
        assert marks == {}
    elif row.own:
        assert marks == {"x-pisa-own": True}
    else:
        assert marks == {"x-pisa-untrusted": row.outside or "outside-read"}


def test_the_listed_annotations_and_marks_are_the_declaration_s(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = broker_of(agent_of("every_tool", monkeypatch))
    specs = broker.specs()
    own = outside = 0
    for t in broker.list_tools():
        row = specs[t.name].row
        assert t.annotations is not None
        assert t.annotations.model_dump(by_alias=True, exclude_none=True) == expected_hints(row), t.name
        marks = t.meta or {}
        own += "x-pisa-own" in marks
        outside += "x-pisa-untrusted" in marks
        assert ("x-pisa-own" in marks) == (row.effect == "read" and row.own), t.name
        assert ("x-pisa-untrusted" in marks) == (row.effect == "read" and not row.own), t.name
    assert own and outside


def test_mcp_digest_matches_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """The list a client reads is frozen: a new or changed tool shows in this file's diff
    (`PISA_REGEN_MCP_SNAPSHOT=1` rewrites it)."""
    import os

    now = {kind: broker_of(agent_of(kind, monkeypatch)).digest() for kind in ALL_KINDS}
    if os.environ.get("PISA_REGEN_MCP_SNAPSHOT") == "1":
        MCP_SNAPSHOT.write_text(json.dumps(now, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    assert now == json.loads(MCP_SNAPSHOT.read_text(encoding="utf-8"))


# --- the strict limits -------------------------------------------------------------------------------------


def _valid(schema: dict[str, Any], root: dict[str, Any]) -> Any:
    """Some value the schema accepts (None: none found)."""
    if "$ref" in schema:
        return _valid(root["$defs"][schema["$ref"].rsplit("/", 1)[-1]], root)
    if "enum" in schema:
        return schema["enum"][0]
    if "const" in schema:
        return schema["const"]
    for key in ("anyOf", "oneOf"):
        if key in schema:
            options = [o for o in schema[key] if o.get("type") != "null"] or schema[key]
            return _valid(options[0], root)
    kind = schema.get("type")
    if kind == "string":
        return "a" * max(1, schema.get("minLength", 1))
    if kind == "integer":
        return int(
            schema.get(
                "minimum", schema.get("exclusiveMinimum", -1) + 1 if "exclusiveMinimum" in schema else 0
            )
        )
    if kind == "number":
        return float(schema.get("minimum", 0))
    if kind == "boolean":
        return False
    if kind == "array":
        item = _valid(schema.get("items", {}), root)
        return [item] * schema.get("minItems", 0)
    if kind == "object":
        return {
            k: _valid(v, root)
            for k, v in schema.get("properties", {}).items()
            if k in schema.get("required", [])
        }
    return None


def _accepts(validator: Any, value: Any) -> bool:
    try:
        validator.validate_python(value)
    except ValidationError:
        return False
    return True


def _without_required(schema: Any) -> Any:
    if isinstance(schema, dict):
        return {k: _without_required(v) for k, v in schema.items() if k != "required"}
    if isinstance(schema, list):
        return [_without_required(v) for v in schema]
    return schema


def _violations(schema: dict[str, Any], root: dict[str, Any]) -> list[Any]:
    """Values that break one constraint of a schema or of one of its parts, each a separate violation."""
    if "$ref" in schema:
        return _violations(root["$defs"][schema["$ref"].rsplit("/", 1)[-1]], root)
    for key in ("anyOf", "oneOf"):
        if key in schema:
            return [v for option in schema[key] for v in _violations(option, root)]
    bad: list[Any] = []
    if "maxLength" in schema:
        bad.append("a" * (schema["maxLength"] + 1))
    if schema.get("minLength", 0) > 0:
        bad.append("a" * (schema["minLength"] - 1))
    if "maxItems" in schema:
        bad.append([_valid(schema.get("items", {}), root)] * (schema["maxItems"] + 1))
    if schema.get("minItems", 0) > 0:
        bad.append([])
    if "minimum" in schema:
        bad.append(schema["minimum"] - 1)
    if "maximum" in schema:
        bad.append(schema["maximum"] + 1)
    if "enum" in schema and all(isinstance(v, str) for v in schema["enum"]):
        bad.append("not-one-of-them")
    if "items" in schema:  # a part of an item
        bad += [[v] for v in _violations(schema["items"], root)]
    properties = schema.get("properties", {})
    if properties:  # a part of an object: the rest of it valid
        good = _valid(schema, root)
        for key, sub in properties.items():
            bad += [{**good, key: v} for v in _violations(sub, root)]
    return bad


def test_strict_limits_checked_by_broker(monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp.client import Client

    agent = agent_of("every_tool", monkeypatch)
    broker = broker_of(agent)
    log: list[tuple[str, str, str]] = []
    broker.rails = tuple(Spy(r, log) for r in broker.rails)
    entered: list[str] = []
    for name, spec in broker.exposed("code").items():
        schema = spec.tool.function_schema

        def count(name: str = name, real: Any = schema.call) -> Callable[..., Awaitable[Any]]:
            async def call(args: dict[str, Any], ctx: Any) -> Any:
                entered.append(name)
                return await real(args, ctx)

            return call

        monkeypatch.setattr(schema, "call", count())

    checked = accepted_by_strict = 0
    refused_over_mcp: list[tuple[str, dict[str, Any]]] = []
    for name, spec in broker.exposed("code").items():
        schema = spec.definition.parameters_json_schema
        # the schema as a provider's strict mode sends it (its length limits moved into the description),
        # with its `required` lists dropped: strict mode asks for every field, and a call that leaves some
        # out would fail for that, not for the limit
        strict = _without_required(
            OpenAIJsonSchemaTransformer(copy.deepcopy(dict(schema)), strict=True).walk()
        )
        validator = spec.tool.function_schema.validator
        if not _accepts(validator, _valid(dict(schema), dict(schema))):
            continue  # no baseline to compare with: this tool's other arguments need a real value
        for bad in _violations(dict(schema), dict(schema)):
            checked += 1
            said = asyncio.run(broker.call(name, bad, "code"))
            assert results.status_of(said) == results.ERROR and "not valid" in said, (name, bad)
            assert not jsonschema.Draft202012Validator(dict(schema)).is_valid(bad), (name, bad)  # the oracle
            if jsonschema.Draft202012Validator(strict).is_valid(bad):
                accepted_by_strict += 1  # the provider's strict schema would have let it through
            refused_over_mcp.append((name, bad))
    assert entered == [] and log == []  # no body, no rail
    assert checked >= 10 and accepted_by_strict >= 1, (checked, accepted_by_strict)

    async def over_mcp() -> list[Any]:
        async with Client(broker.server()) as client:
            return [await client.call_tool(name, bad) for name, bad in refused_over_mcp[:10]]

    for result in asyncio.run(over_mcp()):
        assert result.is_error and "not valid" in result.content[0].text  # type: ignore[union-attr]
    assert entered == [] and log == []


def test_a_valid_call_runs_the_body_and_the_rails_once(monkeypatch: pytest.MonkeyPatch) -> None:
    log: list[tuple[str, str, str]] = []
    _agent, broker, ran = small_agent([])
    broker.rails = tuple(Spy(r, log) for r in the_ten_rails())
    assert asyncio.run(broker.call("get_current_time", {}, "code")) == "10:00"
    assert ran["get_current_time"] == 1 and len(log) == 10
    bad = asyncio.run(broker.call("get_current_time", {"unexpected": 1}, "code"))
    assert results.status_of(bad) == results.ERROR and ran["get_current_time"] == 1 and len(log) == 10


def test_the_definitions_a_model_reads_are_not_the_mcp_ones_but_the_same_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The broker reads the agent's tools and leaves them as they were."""
    agent = agent_of("every_tool", monkeypatch)
    before = {n: dataclasses.asdict(t.tool_def) for n, t in offered(agent).items()}
    broker_of(agent).list_tools()
    asyncio.run(broker_of(agent).call("get_current_time", {}, "code"))
    assert before == {n: dataclasses.asdict(t.tool_def) for n, t in offered(agent).items()}
