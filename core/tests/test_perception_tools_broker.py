"""The graph tools on the broker (`pisa.brain.broker`'s data tools, `perception.tools.mcp`): off by default,
so the live tool set is unchanged; behind the switch, the seven run through the broker's one rail chain, in a
turn whose context holds outside text no outward tool is offered, and the MCP face serves them with
`structuredContent` and their output schemas."""

import asyncio
import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

import pytest

from pisa.brain.broker import Broker, Call, DataResult, DataTool, Handler, Rail, broker_of
from pisa.perception import tools as tooldefs
from pisa.perception.tools import mcp, run
from tests.test_broker import ALL_KINDS, MCP_SNAPSHOT, agent_of


class Seen(Rail):
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def wrap(self, call: Call, handler: Handler) -> Any:
        self.calls.append(call.name)
        return await handler(call.args)


class FakeSession:
    """Stands in for a `run.Session` here: the handlers are tested on a store elsewhere."""


@contextmanager
def no_session() -> Iterator[Any]:
    yield FakeSession()


def answer(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """`run.call` answers each call with its name, a refusal for `graph.retract`, V1 for a bad argument."""
    seen: list[tuple[str, Any]] = []

    def fake(session: Any, name: str, args: Any, **_: Any) -> run.Result:
        seen.append((name, dict(args)))
        if "bad" in args:
            return run.Result(
                {"code": "invalid_params"}, True, "invalid_params", True, tooldefs.INVALID_PARAMS
            )
        if name == "graph.retract":
            return run.Result({"retracted": False, "code": "not_yours"}, True, "not_yours")
        return run.Result({"results": []})

    monkeypatch.setattr(run, "call", fake)
    return seen


def test_the_live_broker_has_the_switch_off_and_offers_nothing_new(monkeypatch: pytest.MonkeyPatch) -> None:
    now = {kind: broker_of(agent_of(kind, monkeypatch)) for kind in ALL_KINDS}
    assert all(not b.data_tools_on and b.data_offered(outside_text=False) == [] for b in now.values())
    assert {k: b.digest() for k, b in now.items()} == json.loads(MCP_SNAPSHOT.read_text(encoding="utf-8"))
    live = now[ALL_KINDS[0]]
    with pytest.raises(RuntimeError):
        mcp.register(live, no_session)
    assert not {t.name for t in live.list_tools()} & set(tooldefs.names())
    refused = asyncio.run(live.call_data("graph.search", {}))
    assert refused.is_error and refused.structured == {"code": "no_such_tool"}


def test_behind_the_switch_the_seven_run_through_the_rail_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = answer(monkeypatch)
    rail = Seen()
    broker = Broker([rail], data_tools=True)
    mcp.register(broker, no_session)
    assert [t.name for t in broker.data_offered(outside_text=True)] == list(tooldefs.names())
    listed = {t.name: t for t in broker.list_tools()}
    for name in tooldefs.names():
        assert listed[name].output_schema == tooldefs.tool(name)["outputSchema"]
        assert listed[name].title == tooldefs.tool(name)["title"]
    done = asyncio.run(broker.call_data("graph.search", {"text": "lamp"}))
    assert (
        done == DataResult({"results": []})
        and rail.calls == ["graph.search"]
        and seen[0][0] == "graph.search"
    )
    with pytest.raises(ValueError):
        mcp.register(broker, no_session)  # a name is served once


def test_in_a_turn_with_outside_text_no_outward_tool_is_offered(monkeypatch: pytest.MonkeyPatch) -> None:
    answer(monkeypatch)
    broker = Broker([], data_tools=True)
    mcp.register(broker, no_session)

    async def send(_args: Mapping[str, Any]) -> DataResult:
        return DataResult({"sent": True})

    broker.register(
        DataTool({"name": "mail.send", "description": "x", "inputSchema": {"type": "object"}}, send, True)
    )
    clean = [t.name for t in broker.data_offered(outside_text=False)]
    tainted = [t.name for t in broker.data_offered(outside_text=True)]
    assert "mail.send" in clean and tainted == list(tooldefs.names())  # the graph tools stay: none is outward
    assert all(not t.outward for t in mcp.data_tools(no_session))
    assert all(tooldefs.tool(n)["annotations"]["openWorldHint"] is False for n in tooldefs.names())
    refused = asyncio.run(broker.call_data("mail.send", {}, outside_text=True))
    assert refused.is_error and refused.structured == {"code": "no_such_tool"}
    assert "mail.send" not in {t.name for t in broker.list_tools()}  # the MCP face cannot know: fail closed


def test_the_mcp_face_serves_structured_content_refusals_and_protocol_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp.client import Client

    answer(monkeypatch)
    broker = Broker([], data_tools=True)
    mcp.register(broker, no_session)

    async def talk() -> tuple[Any, Any, Exception | None]:
        async with Client(broker.server()) as client:
            ok = await client.call_tool("graph.search", {"text": "lamp"})
            refused = await client.call_tool("graph.retract", {"edge": "x", "reason": "r"})
            try:
                await client.call_tool("graph.search", {"bad": 1})
            except Exception as error:
                return ok, refused, error
            return ok, refused, None

    ok, refused, error = asyncio.run(talk())
    assert ok.structured_content == {"results": []} and not ok.is_error
    assert json.loads(ok.content[0].text) == {"results": []}
    assert refused.is_error and refused.structured_content == {"retracted": False, "code": "not_yours"}
    assert error is not None
