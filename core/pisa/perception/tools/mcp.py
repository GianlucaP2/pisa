"""The seven graph tools on the broker's rail chain (spec 4.4: "the broker's single rail chain").

`register(broker, session)` puts the seven tools of `tools()` on a broker built with `data_tools=True`
(`pisa.brain.broker.Broker`), each with a body that runs `run.call` in the session given and answers with
its `structuredContent`. A broker built without the switch refuses them, and no turn of the running server
builds one with it: the live server offers nothing new. None of the seven is outward: they reach only the
graph, so a turn whose context holds outside text still has them, and only them.

`session()` is called for each call and yields the `run.Session` the call runs in (the caller's connection,
inside its transaction, and its turn). A V1 failure is a JSON-RPC error (-32602); a refusal the model can fix
is a result with `is_error` and a code of spec 4.2.
"""

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from typing import Any

from pisa.brain.broker import Broker, DataResult, DataTool
from pisa.perception import tools as tooldefs
from pisa.perception.tools import run

SessionOf = Callable[[], AbstractContextManager[run.Session]]


def data_tools(session: SessionOf) -> list[DataTool]:
    """The seven tools as the broker's data tools, in the contract's order."""
    out = []
    for definition in tooldefs.tools():
        name = definition["name"]

        async def body(args: Mapping[str, Any], name: str = name) -> DataResult:
            with session() as s:
                result = run.call(s, name, args)
            return DataResult(result.structured, result.is_error, result.error_code)

        out.append(DataTool(definition, body, outward=False))
    return out


def register(broker: Broker, session: SessionOf) -> None:
    """Serve the seven tools on `broker` (which refuses unless it was built with `data_tools=True`)."""
    for tool in data_tools(session):
        broker.register(tool)


__all__ = ["SessionOf", "data_tools", "register"]
