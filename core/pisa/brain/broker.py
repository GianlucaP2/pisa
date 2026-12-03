"""The broker: the one rail chain every call of a tool passes through, whoever makes it.

A tool's body is declared once (`pisa.brain.registry.tool`). The chat model calls it through Pydantic AI,
exactly as before (its `FunctionToolset` and every `Tool` object are untouched, so the definitions the model
reads cannot change: `tests/test_tool_definitions_snapshot.py`). What changed is where the rails live: the
capabilities that used to wrap each call (the locked phone, the taint, the receipts, ...) are `Rail`s of one
`Broker`, and the chat agent has one capability, `BrokerRails`, that runs the chain around its calls.

`Broker.call(name, args, origin)` is the other door, for a script (`code`) or an MCP client (`mcp`): it checks
that the tool may be called from there, validates the raw arguments with the very validator Pydantic AI uses
on the chat door (every constraint of the signature, `maxLength`, `Literal` and the rest), and then runs
the same chain around the same body. A rail that reads the chat's own state (what else the model called in
this response, its round) takes it from `call.view`, which only the chat door has.

The MCP server (`Broker.server`) is in process, built when something asks for it and off by default: its list
and annotations come from the declarations, and chat never crosses it.

**Data tools** (off by default): a tool whose MCP definition is data rather than a declared body (the graph
tools of `pisa.perception.tools`). A broker serves them only when it is built with `data_tools=True`, which
no turn of the running server does; on any other broker `register` refuses, and the list, the calls and the
digest are exactly as before. A data tool runs through the same rail chain as every other call, and in a
turn whose context holds outside text an outward data tool is not offered at all.
"""

import hashlib
import json
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import ValidationError
from pydantic_ai import Agent, RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import ToolCallPart, ToolReturnPart
from pydantic_ai.tools import Tool as AgentTool
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import FunctionToolset

from pisa.brain import untrusted
from pisa.domain import effects, results
from pisa.domain import labels as lab
from pisa.domain.tool_decl import Tool as Declaration

if TYPE_CHECKING:
    import mcp_types
    from mcp.server.lowlevel import Server

# who calls: the conversation's model, a script, an MCP client. A declaration's `code` origin allows both of
# the last two.
CallOrigin = Literal["chat", "code", "mcp"]
Handler = Callable[[Any], Awaitable[Any]]

UNTRUSTED_MARK = "x-pisa-untrusted"
OWN_MARK = "x-pisa-own"
OUTSIDE_READ = "outside-read"  # the kind of a read that is not Pisa's own and names none (`domain.effects`)


class View(Protocol):
    """What the chat door knows that no other door does: the run the call is part of."""

    @property
    def round(self) -> int: ...

    def beside(self) -> set[str]:
        """The tools the model called in the response now running."""
        ...

    def available(self, name: str) -> bool:
        """Whether a tool of this name is one the run offers (not withheld, not an unknown name)."""
        ...

    def returned(self, tool: str) -> list[str]:
        """The words of this run's earlier results of a tool."""
        ...


class ChatView:
    """`View` of a Pydantic AI run."""

    def __init__(self, ctx: RunContext[Any]) -> None:
        self._ctx = ctx

    @property
    def round(self) -> int:
        return self._ctx.run_step

    def beside(self) -> set[str]:
        last = self._ctx.messages[-1] if self._ctx.messages else None
        return {p.tool_name for p in getattr(last, "parts", []) if isinstance(p, ToolCallPart)}

    def available(self, name: str) -> bool:
        return self._ctx.is_tool_available(name)

    def returned(self, tool: str) -> list[str]:
        return [
            str(p.content)
            for m in self._ctx.messages
            for p in getattr(m, "parts", [])
            if isinstance(p, ToolReturnPart) and p.tool_name == tool
        ]


@dataclass(frozen=True)
class Call:
    """One call of a tool, as the rails see it."""

    name: str
    args: Any
    origin: CallOrigin
    view: View | None = None  # the chat door only


class Rail:
    """One check around every call. `wrap` runs the rest of the chain with `handler(args)` (or answers instead
    of it); a rail that has nothing to say passes the call on unchanged. Rails are listed in a fixed order
    (`tests/test_broker.py::test_broker_rail_order`): the first is the outermost."""

    @property
    def name(self) -> str:
        return type(self).__name__

    async def wrap(self, call: Call, handler: Handler) -> Any:
        return await handler(call.args)


@dataclass(frozen=True)
class ToolSpec:
    """A tool the agent offers: its declaration and the Pydantic AI `Tool` that validates and runs it."""

    row: Declaration
    tool: AgentTool[Any]
    deferred: bool

    @property
    def definition(self) -> ToolDefinition:
        return self.tool.tool_def


@dataclass(frozen=True)
class DataResult:
    """A data tool's result: its MCP `structuredContent`, and whether it is a refusal the model can fix.
    `error_code`: the call never reached the tool (a JSON-RPC error, such as -32602 for invalid params)."""

    structured: Mapping[str, Any]
    is_error: bool = False
    error_code: int | None = None


@dataclass(frozen=True)
class DataTool:
    """A tool served from its MCP definition (`name`, `title`, `description`, `inputSchema`, `outputSchema`,
    `annotations`) and a body that takes the arguments. `outward`: it reaches someone else (never offered in a
    turn whose context holds outside text)."""

    definition: Mapping[str, Any]
    body: Callable[[Mapping[str, Any]], Awaitable[DataResult]]
    outward: bool = False

    @property
    def name(self) -> str:
        return str(self.definition["name"])


def annotations_for(row: Declaration) -> dict[str, bool]:
    """The MCP hints of a declaration (the only place they are written):
    - `readOnlyHint`: a read;
    - `destructiveHint`: it reaches someone else or spends, or it removes something of theirs;
    - `openWorldHint`: a read of outside text, or anything that reaches someone else.
    `idempotentHint` is left out: nothing in a declaration says it."""
    read = row.effect == "read"
    reaches: bool = row.effect in ("outward", "spend")
    hints: dict[str, bool] = {"readOnlyHint": read}
    if not read:
        hints["destructiveHint"] = reaches or "remove" in row.changes
    hints["openWorldHint"] = (not row.own) if read else reaches
    return hints


def marks_for(row: Declaration) -> dict[str, Any]:
    """What the text of a read is, for a client that must not trust it: Pisa's own record (`x-pisa-own`) or
    outside text of a kind (`x-pisa-untrusted`; a read that is not Pisa's own is outside text: fail
    closed)."""
    if row.effect != "read":
        return {}
    if row.own:
        return {OWN_MARK: True}
    return {UNTRUSTED_MARK: row.outside or OUTSIDE_READ}


def refusal(name: str, why: str, hint: str) -> str:
    return results.error(f"{name}: not done: {why}", hint)


@dataclass(frozen=True)
class CodeRefusal:
    """A call of a plan that its labels refuse: a closed `code` (`labels.REASONS`), the argument, and where
    the value came from (the label's kind and plain source, never text)."""

    code: str
    arg: str
    label: lab.Label


def check_code(
    row: Declaration, call: lab.CodeCall, text_of: Mapping[str, str] | None = None
) -> CodeRefusal | None:
    """The per-call checks of a call with the `code` origin, on the labels of its arguments (the checks of
    the plan's design, in order; the first failure refuses the call). A script approves none of its calls:
    each is checked by itself.

    1. a class C field (a recipient, a target, a calendar) holds a label its rule does not accept;
    2. a link in a text a stranger will read comes from a part that is not clean (`call.spans`);
    3. a read that reaches a provider (it is not Pisa's own): every argument is clean, so nothing injected or
       worked out leaves in a query;
    4. a write that does not ask on a card of its own: every argument is clean (one that asks runs with the
       value marked, and the card is held).
    `text_of`: the text of the arguments that carry text (rule 2)."""
    for arg, label in call.args.items():
        if (code := lab.violation(call.tool, arg, label)) is not None:
            return CodeRefusal(code, arg, label)
    for arg in lab.TEXT_FIELDS.get(call.tool, ()):
        label, text = call.args.get(arg), (text_of or {}).get(arg)
        if label is None or text is None or not (links := lab.links_in(text)):
            continue
        if spans := call.spans.get(arg):  # a composed text: only a link made of clean parts passes
            mask = list(text)
            for span in spans:
                if not span.label.clean:
                    mask[span.start : span.end] = ["\0"] * (span.end - span.start)
            kept = set(lab.links_in("".join(mask)))
            bad = any(link not in kept for link in links)
        else:
            bad = not label.clean
        if bad:
            return CodeRefusal("link_untrusted", arg, label)
    unclean = [(a, lb) for a, lb in call.args.items() if not lb.clean]
    if unclean and row.effect == "read" and not row.own:
        return CodeRefusal("value_untrusted", *unclean[0])
    asks = (
        row.approval is not None
        or row.drafted
        or row.effect == "proposal"
        or row.name in effects.ASKS_ON_CARD
    )
    if unclean and row.effect != "read" and not asks:
        return CodeRefusal("value_untrusted", *unclean[0])
    return None


def _problems(error: ValidationError) -> str:
    """Where and why the arguments were refused, never what they held."""
    return "; ".join(
        f"{'.'.join(str(p) for p in e['loc']) or 'arguments'}: {e['msg']}"
        for e in error.errors(include_url=False, include_input=False, include_context=False)
    )


class Broker:
    """The rails of one turn and the door for a call that did not come from the chat model."""

    def __init__(
        self, rails: Sequence[Rail], *, held_back: Collection[str] = (), data_tools: bool = False
    ) -> None:
        self.rails: tuple[Rail, ...] = tuple(rails)
        # the tools whose `when` does not hold this turn: registered, but not offered to anyone (the set is
        # the turn's own and is filled as it is built)
        self.held_back = held_back
        self._agent: Agent[Any, Any] | None = None
        self._server: Server[Any] | None = None
        # tools served from data (see the module docstring): off unless the broker is built with them
        self.data_tools_on = data_tools
        self._data: dict[str, DataTool] = {}

    def attach(self, agent: Agent[Any, Any]) -> None:
        """The agent whose tools this broker calls (read when asked: a tool the turn withholds is gone)."""
        self._agent = agent

    # --- the tools

    def specs(self) -> dict[str, ToolSpec]:
        """The tools the agent offers now (a tool whose `when` does not hold is not one), in the order they
        were registered, with their declarations."""
        from pisa.domain import tools as registry

        found: dict[str, ToolSpec] = {}
        if self._agent is None:
            return found
        for toolset in self._agent.toolsets:
            if not isinstance(toolset, FunctionToolset):
                continue
            for name, tool in toolset.tools.items():
                row = registry.entry(name)
                if row is not None and name not in self.held_back:
                    found[name] = ToolSpec(row, tool, bool(tool.defer_loading))
        return found

    def exposed(self, origin: CallOrigin = "code") -> dict[str, ToolSpec]:
        """The tools a call of this origin may make: the declaration allows it and the body needs no
        `RunContext`."""
        door = "chat" if origin == "chat" else "code"
        return {
            name: spec
            for name, spec in self.specs().items()
            if door in spec.row.origins and (door == "chat" or not spec.tool.function_schema.takes_ctx)
        }

    # --- the data tools (off by default)

    def register(self, tool: DataTool) -> None:
        """Serve a data tool. Refused on a broker built without `data_tools=True`, and for a name the agent's
        tools or another data tool already use."""
        if not self.data_tools_on:
            raise RuntimeError("data tools are off on this broker")
        if tool.name in self._data or tool.name in self.specs():
            raise ValueError(f"tool {tool.name!r} is registered already")
        self._data[tool.name] = tool

    def data_offered(self, *, outside_text: bool) -> list[DataTool]:
        """The data tools offered now, in the order they were registered: none when the switch is off, and no
        outward one in a turn whose context holds outside text."""
        if not self.data_tools_on:
            return []
        return [t for t in self._data.values() if not (outside_text and t.outward)]

    async def call_data(
        self, name: str, args: Mapping[str, Any], origin: CallOrigin = "code", *, outside_text: bool = True
    ) -> DataResult:
        """A data tool's call, through the same rail chain as every other call. A tool not offered (the switch
        off, an unknown name, an outward tool after outside text) is refused before any rail or body.
        `outside_text` defaults to True: a context is taken to hold outside text unless the caller knows."""
        tool = next((t for t in self.data_offered(outside_text=outside_text) if t.name == name), None)
        if tool is None:
            return DataResult({"code": "no_such_tool"}, is_error=True)
        result = await self.dispatch(Call(name, dict(args), origin), tool.body)
        if isinstance(result, DataResult):
            return result
        return DataResult({"code": "refused", "text": str(result)}, is_error=True)  # a rail answered instead

    # --- the chain

    async def dispatch(self, call: Call, handler: Handler) -> Any:
        """The rail chain around `handler`, for every door."""
        chain = handler
        for rail in reversed(self.rails):
            chain = _step(rail, call, chain)
        return await chain(call.args)

    def code_call(
        self, name: str, args: Mapping[str, Any], plan: lab.CodeCall | None, plan_id: str = ""
    ) -> lab.CodeCall:
        """The labels a call with the `code` origin carries. A call that brings none is a client's own, and
        every argument of it is worked out outside the plan's proof: `derived_untrusted` (fail closed)."""
        return plan or lab.CodeCall(plan_id, name, {k: lab.derived() for k in args}, {})

    async def call(
        self,
        name: str,
        args: Mapping[str, Any],
        origin: CallOrigin = "code",
        plan: lab.CodeCall | None = None,
    ) -> str:
        """A call that did not come from the chat model: refused before any rail or body when the tool is
        unknown, not offered here, its arguments break its signature, or (the `code` origin) their labels
        refuse it (`check_code`); otherwise the same chain as chat. `plan`: the labels of a plan's call; with
        none, every argument of a `code` call is `derived_untrusted`."""
        spec = self.exposed(origin).get(name)
        if spec is None:
            return refusal(name, "no such tool here", "This tool is not available to code. Nothing was done.")
        schema = spec.tool.function_schema
        try:
            validated = schema.validator.validate_python(dict(args))
        except ValidationError as error:
            return refusal(name, f"its arguments are not valid ({_problems(error)})", "Nothing was done.")
        labelled = self.code_call(name, args, plan) if origin == "code" else None
        if labelled is not None:
            texts = {a: str(args[a]) for a in lab.TEXT_FIELDS.get(name, ()) if isinstance(args.get(a), str)}
            if (refused := check_code(spec.row, labelled, texts)) is not None:
                return refusal(name, f"refused ({refused.code})", "Nothing was done.")

        async def body(arguments: Any) -> Any:
            return await schema.call(arguments, None)  # type: ignore[arg-type]  # no context: checked above

        token = untrusted.set_code_call(labelled) if labelled is not None else None
        try:
            result = await self.dispatch(Call(name, validated, origin), body)
        except ModelRetry as retry:
            return refusal(name, retry.message, "Nothing was done.")
        finally:
            if token is not None:
                untrusted.reset_code_call(token)
        return result if isinstance(result, str) else json.dumps(result, default=str, ensure_ascii=False)

    # --- the MCP face

    def list_tools(self, origin: CallOrigin = "mcp") -> "list[mcp_types.Tool]":
        """The tools of `exposed(origin)` as MCP tools: the input schema and the description are the model's
        own definition's, the annotations and the marks come from the declaration."""
        from mcp_types import Tool

        tools: list[Tool] = []
        for name, spec in self.exposed(origin).items():
            definition = spec.definition
            tools.append(
                Tool.model_validate(
                    {
                        "name": name,
                        "description": definition.description,
                        "inputSchema": dict(definition.parameters_json_schema),
                        "annotations": annotations_for(spec.row),
                        "_meta": marks_for(spec.row) or None,
                    }
                )
            )
        for data in self.data_offered(outside_text=True) if origin != "chat" else []:
            tools.append(Tool.model_validate(dict(data.definition)))
        return tools

    def digest(self, origin: CallOrigin = "mcp") -> str:
        """A hash of the list a client reads: a client pins it, a test freezes it."""
        listed = [
            t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in self.list_tools(origin)
        ]
        text = json.dumps(listed, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(text.encode()).hexdigest()

    def server(self) -> "Server[Any]":
        """The in-process MCP server over this broker, built the first time it is asked for."""
        if self._server is None:
            from mcp.server.lowlevel import Server
            from mcp_types import CallToolResult, ListToolsResult, TextContent

            async def on_list_tools(_: Any, __: Any) -> ListToolsResult:
                return ListToolsResult(tools=self.list_tools("mcp"))

            async def on_call_tool(_: Any, params: Any) -> CallToolResult:
                if any(t.name == params.name for t in self.data_offered(outside_text=True)):
                    done = await self.call_data(params.name, params.arguments or {}, "mcp")
                    if done.error_code is not None:
                        from mcp.shared.exceptions import MCPError

                        raise MCPError(done.error_code, "invalid params")
                    body = json.dumps(done.structured, ensure_ascii=False, sort_keys=True)
                    return CallToolResult(
                        content=[TextContent(text=body)],
                        structured_content=dict(done.structured),
                        is_error=done.is_error,
                    )
                text = await self.call(params.name, params.arguments or {}, "mcp")
                failed = results.status_of(text) == results.ERROR
                return CallToolResult(content=[TextContent(text=text)], is_error=failed)

            self._server = Server("pisa", on_list_tools=on_list_tools, on_call_tool=on_call_tool)
        return self._server


def _step(rail: Rail, call: Call, nxt: Handler) -> Handler:
    async def step(args: Any) -> Any:
        return await rail.wrap(replace(call, args=args), nxt)

    return step


class BrokerRails(AbstractCapability[Any]):
    """The chat agent's one capability around a tool call: the broker's chain, with the run's own state in
    `call.view`. Pydantic AI has validated the arguments already."""

    def __init__(self, broker: Broker) -> None:
        self.broker = broker

    async def wrap_tool_execute(
        self, ctx: RunContext[Any], *, call: ToolCallPart, tool_def: ToolDefinition, args: Any, handler: Any
    ) -> Any:
        return await self.broker.dispatch(Call(call.tool_name, args, "chat", ChatView(ctx)), handler)


def broker_of(agent: Agent[Any, Any]) -> Broker:
    """The broker of a conversation agent (`build_agent` gives every agent it builds one)."""
    for capability in agent.root_capability.capabilities:  # type: ignore[attr-defined]
        if isinstance(capability, BrokerRails):
            return capability.broker
    raise LookupError("this agent has no broker")
