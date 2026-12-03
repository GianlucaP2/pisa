"""The brain's side of the tool registry: how a tool's callable is declared and offered to the agent.

A tool is declared once, on its body, with `@tool(agent, effect, ...)` in place of Pydantic AI's own
decorator: what it does and how Pisa's rails treat it (`pisa.domain.tool_decl` names each field).
`pisa.domain.tool_table` is generated from these declarations (`python -m pisa_tools.gen_tool_table`),
because the domain reads it at import and may not import the brain. A name with no row raises, and so does a
body whose declaration differs from its row, so a tool without a declaration can never be offered. While its
body runs, `calling()` is its name: the gates (the research turn's loop guard, a held change) take it from
there, so no tool body repeats its own name as a string. The definitions the model sees are the function's
own (name, docstring, parameters): the wrapper keeps them byte for byte
(`tests/test_tool_definitions_snapshot.py`), and nothing of the declaration (not `output`, not `examples`) is
passed to Pydantic AI.
"""

import functools
import inspect
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any, cast

from pydantic_ai import Agent

from pisa.domain import tools
from pisa.domain.tool_decl import Effect, Tool, default_origins

# the tool whose body is running in this task (each tool call of a response runs in a task of its own)
_calling: ContextVar[str | None] = ContextVar("pisa_calling_tool", default=None)


def calling() -> str:
    """The name of the tool whose body is running (set by `tool`)."""
    name = _calling.get()
    if name is None:
        raise RuntimeError("no offered tool is running")
    return name


def declared(fn: Callable[..., Any]) -> Callable[..., Any]:
    """The tool body, run with its own name as `calling()`."""
    name = fn.__name__
    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def run_async(*args: Any, **kwargs: Any) -> Any:
            token = _calling.set(name)
            try:
                return await fn(*args, **kwargs)
            finally:
                _calling.reset(token)

        return run_async

    @functools.wraps(fn)
    def run(*args: Any, **kwargs: Any) -> Any:
        token = _calling.set(name)
        try:
            return fn(*args, **kwargs)
        finally:
            _calling.reset(token)

    return run


def declaration(name: str, effect: Effect, *, ctx: bool, fields: dict[str, Any]) -> Tool:
    """The row a decorator declares; `origins` is the default one when it names none."""
    if "origins" not in fields:
        fields["origins"] = default_origins(
            effect,
            shows=fields.get("shows", False),
            own_rail=fields.get("own_rail", False),
            takes_context=ctx,
        )
    return Tool(name, effect, **fields)


def tool[F: Callable[..., Any]](
    agent: Agent[Any, Any],
    effect: Effect,
    *,
    ctx: bool = False,
    description: str | None = None,
    sequential: bool = False,
    **fields: Any,
) -> Callable[[F], F]:
    """`@agent.tool_plain` (or `@agent.tool` with `ctx`) for a declared tool. The keywords are the `Tool`
    fields (`pisa.domain.tool_decl`); `ctx`, `description` and `sequential` (the calls of one response run
    one after the other, in order) are Pydantic AI's."""

    def register(fn: F) -> F:
        name = fn.__name__
        row = tools.entry(name)
        if row is None:
            raise ValueError(f"{name}: not in the tool registry (pisa.domain.tools)")
        if declaration(name, effect, ctx=ctx, fields=dict(fields)) != row:
            raise ValueError(
                f"{name}: its declaration differs from the registry's row (pisa.domain.tool_table)"
            )
        run = declared(fn)
        # `sequential` only when asked: as before it, the bare decorators, which agent stand-ins also take
        if ctx:
            (agent.tool(sequential=True) if sequential else agent.tool)(run)
        elif description is not None:
            if sequential:
                agent.tool_plain(description=description, sequential=True)(run)
            else:
                agent.tool_plain(description=description)(run)
        else:
            (agent.tool_plain(sequential=True) if sequential else agent.tool_plain)(run)
        return cast(F, run)

    return register
