"""Pisa's tool registry: each tool the conversation model can be offered, declared once. Pure data, no I/O.

Each entry is generated from the `@tool(...)` decorator on the tool's body (`pisa.brain.registry`); its fields
are in `pisa.domain.tool_decl`. An entry says what the tool does and how Pisa's rails treat it; the brain
attaches the callable (its `add_*_tools` group) and, for a change a gate may hold, the replay that makes it on
the user's yes (`pisa.brain.tools`). Every other list of tool names is derived from here: the effect manifest
(`pisa.domain.effects`), the approval kinds' tools and undo windows (`pisa.domain.approvals`), the tools
offered at once (`pisa.brain.tool_search`), the presentation tools (`pisa.brain.spoken`), the drawing's
reads (`pisa.brain.drawing_tools`), the drafts (`pisa.brain.receipts`), the slow research calls
(`pisa.brain.research_turn`), the grounding rules (`pisa.domain.actions.grounded_change`) and the claims'
tool lists (`pisa.domain.claims`). A tool that is not here is refused in any tainted turn and counts as an
outside read (fail closed); a test builds the agent with every service and fails when an offered tool has no
entry (`tests/test_core_manifest.py`).
"""

from collections.abc import Callable, Iterable

from pisa.domain import tool_table
from pisa.domain.tool_decl import Tool

SHOW_GLYPH_MATRIX = "show_glyph_matrix"  # the canvas tool: offered only to a session that negotiated core:4

# generated from the `@tool(...)` decorators of the brain (`python -m pisa_tools.gen_tool_table`)
TOOLS: tuple[Tool, ...] = tool_table.ROWS


REGISTRY: dict[str, Tool] = {tool.name: tool for tool in TOOLS}
if len(REGISTRY) != len(TOOLS):  # a check that holds under `python -O` too
    _twice = sorted({t.name for t in TOOLS if sum(u.name == t.name for u in TOOLS) > 1})
    raise RuntimeError(f"a tool declared twice: {', '.join(_twice)}")


# the tools whose result is the user's phone acting (a sheet of buttons they tap, the compose screen, a dial,
# the maps app), each with the `pisa.*` extension a client's hello must have granted for it to be offered: a
# message is `pisa.compose`, a call `pisa.call`, a trip `pisa.directions`, the other handoff sheets (a table,
# a cart, a shopping list) `pisa.surface` (the sheet the app acknowledges). A hello that granted only
# `pisa.call` gets only the call tools; a run over plain HTTP granted none, so it gets none of them (a "Tap
# Send" with no button)
PHONE_ACT_EXTENSION: dict[str, str] = {t.name: t.phone_act for t in TOOLS if t.phone_act}
PHONE_ACTS = frozenset(PHONE_ACT_EXTENSION)
if not PHONE_ACTS <= set(REGISTRY):
    raise RuntimeError(f"a phone act not declared: {', '.join(sorted(PHONE_ACTS - set(REGISTRY)))}")
# every extension a phone act needs: a caller that says nothing of the client (a test, the eval) has them all
PHONE_EXTENSIONS = frozenset(PHONE_ACT_EXTENSION.values())


def phone_acts_withheld(granted: Iterable[str] | None) -> frozenset[str]:
    """The phone acts a client that granted `granted` is not offered (None: a run over HTTP, which granted
    none: every one)."""
    if granted is None:
        return PHONE_ACTS
    have = frozenset(granted)
    return frozenset(name for name, extension in PHONE_ACT_EXTENSION.items() if extension not in have)


def named(predicate: Callable[[Tool], bool], tools: Iterable[Tool] = TOOLS) -> frozenset[str]:
    """The names of the declared tools the predicate holds for."""
    return frozenset(tool.name for tool in tools if predicate(tool))


def entry(name: str) -> Tool | None:
    """A tool's declaration; None for a tool missing from the registry."""
    return REGISTRY.get(name)
