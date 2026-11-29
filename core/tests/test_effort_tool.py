"""Adding a tool is one edit: the function and its `@tool(...)` in a brain module. The table of policy rows
is generated from it, and everything else that lists tools (the effect manifest, the claims' lists, the
broker's offer, the MCP list, the model's definitions) is derived from that table.

A made-up read tool (count the user's open tasks from one kind of source) is added to a temporary copy of
`pisa/brain/task_tools.py`. The generator, run over the copy, changes the generated table by exactly one
row. The module is then loaded in place of the shipped one and the tool is followed to the chat agent's
toolset, `Broker.call`, the MCP list with its hints and the domain's derived sets. Last, the three frozen
snapshots are rebuilt with the tool in them: the files a real new tool moves are the module, the generated
table and those snapshots (each with its own regeneration flag), and nothing else."""

import difflib
import importlib.util
import json
import shutil
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from pisa.brain import conversation
from pisa.domain import tool_table
from pisa.domain import tools as tools_module
from pisa.domain.tool_decl import Tool
from pisa.domain.tool_output import TEXT
from pisa_tools import gen_tool_table
from tests.effort_world import PISA_DIR, fingerprint
from tests.routing_situations import record as routing_record
from tests.test_broker import ALL_KINDS, agent_of, offered
from tests.test_tool_definitions_snapshot import (
    DEFAULT_KINDS,
    KINDS,
    NIGHT_KINDS,
    definitions,
    night_definitions,
)

NAME = "count_open_tasks"
TESTS = Path(__file__).parent
SNAPSHOTS = TESTS / "snapshots"

# the tool, as the only thing a developer writes: inside the family function that already has `data`
NEW_TOOL = '''    @tool(agent, "read", own=True, lists=("read",), output=TEXT)
    async def count_open_tasks(kind: Literal["voice", "email", "manual", "calendar"]) -> str:
        """How many open tasks came from one kind of source."""
        open_tasks = await data.tasks("open")
        return f"{sum(t.source_kind == kind for t in open_tasks)} open tasks from {kind}."

'''
# where it goes: before the first tool of `add_task_control_tools`
ANCHOR = '    @tool(\n        agent,\n        "own_write",\n        changes=("move", "add", "remove"'
MODULE = "brain/task_tools.py"
TABLE = "domain/tool_table.py"
# each frozen file a new tool moves, and what regenerates it
SNAPSHOT_FLAGS = {
    "tool_definitions.json": ("test_tool_definitions_snapshot.py", "PISA_REGEN_TOOL_SNAPSHOT"),
    "mcp_tools.json": ("test_broker.py", "PISA_REGEN_MCP_SNAPSHOT"),
    "routing_offers.json": ("test_routing_snapshot.py", "PISA_REGEN_ROUTING_SNAPSHOT"),
}


class World:
    """The brain with the tool added in a temporary copy, and the table generated from that copy."""

    def __init__(self, root: Path) -> None:
        self.brain = root / "brain"
        shutil.copytree(PISA_DIR / "brain", self.brain, ignore=shutil.ignore_patterns("__pycache__"))
        path = self.brain / "task_tools.py"
        text = path.read_text(encoding="utf-8")
        assert text.count(ANCHOR) == 1
        path.write_text(text.replace(ANCHOR, NEW_TOOL + ANCHOR, 1), encoding="utf-8")
        self.rows = gen_tool_table.declared(self.brain)
        self.table = gen_tool_table.render(self.rows)
        self.row = next(r for r in self.rows if r.name == NAME)


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def load_as(name: str, path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The source at `path` as the module `name` (and the attribute of its package), until the test ends."""
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    parent, _, leaf = name.rpartition(".")
    monkeypatch.setattr(sys.modules[parent], leaf, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def added(world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The chat agent's builder over the new module: it takes the shipped module's place in the conversation,
    its tasks come from a stand-in, and the policy table knows the tool (as it does once regenerated)."""
    module = load_as("pisa.brain.task_tools", world.brain / "task_tools.py", monkeypatch)
    tasks = [SimpleNamespace(source_kind=k) for k in ("email", "email", "voice", "manual")]
    stand_in = SimpleNamespace(tasks=AsyncMock(return_value=tasks))
    shipped = module.add_task_control_tools

    def add(agent: Any, data: Any, *rest: Any) -> None:
        shipped(agent, stand_in, *rest)

    monkeypatch.setattr(conversation, "add_task_control_tools", add)
    monkeypatch.setitem(tools_module.REGISTRY, NAME, world.row)
    return module


def new_domain(world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, ModuleType]:
    """The domain modules that derive their sets from the table, run again over the regenerated one."""
    table_path = tmp_path / "tool_table.py"
    table_path.write_text(world.table, encoding="utf-8")
    out = {"tool_table": load_as("pisa.domain.tool_table", table_path, monkeypatch)}
    for name in ("tools", "effects", "results", "claims"):
        out[name] = load_as(f"pisa.domain.{name}", PISA_DIR / "domain" / f"{name}.py", monkeypatch)
    return out


def test_the_generator_changes_the_table_by_one_row(world: World) -> None:
    before = fingerprint(PISA_DIR)
    moved = {
        rel
        for rel, digest in fingerprint(world.brain).items()
        if fingerprint(PISA_DIR / "brain").get(rel) != digest
    }
    assert moved == {"task_tools.py"}  # the one module a developer edits

    old = gen_tool_table.TABLE.read_text(encoding="utf-8")
    assert gen_tool_table.main(["--check"]) == 0  # the shipped table is what the shipped modules say
    changes = [
        line
        for line in difflib.unified_diff(old.splitlines(), world.table.splitlines(), lineterm="", n=0)
        if line[:1] in "+-" and line[:3] not in ("+++", "---")
    ]
    assert len(changes) == 1 and changes[0].startswith(f'+    Tool("{NAME}", "read", ')
    assert world.row == Tool(NAME, "read", own=True, lists=("read",), output=TEXT, origins=("chat", "code"))
    assert [r.name for r in world.rows] == sorted(r.name for r in world.rows)  # the row lands in its place

    assert fingerprint(PISA_DIR) == before  # nothing was written to the shipped tree


def test_the_tool_reaches_chat_the_broker_and_mcp(
    world: World, added: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from pisa.brain.broker import annotations_for, broker_of, marks_for

    agent = agent_of("text", monkeypatch)
    assert NAME in offered(agent)  # the chat agent's toolset
    assert offered(agent)[NAME].defer_loading is True  # deferred by default: found through the tool search

    broker = broker_of(agent)
    assert NAME in broker.exposed("code") and NAME in broker.exposed("chat")  # the declared origins
    text = asyncio.run(broker.call(NAME, {"kind": "email"}, "code"))  # from code, through the rails
    assert text == "2 open tasks from email."
    refused = asyncio.run(broker.call(NAME, {"kind": "mail"}, "code"))  # the signature's own limits
    assert "not done" in refused and "its arguments are not valid" in refused

    listed = {t.name: t for t in broker.list_tools()}[NAME]  # the MCP list
    assert listed.annotations is not None
    assert listed.annotations.model_dump(by_alias=True, exclude_none=True) == {
        "readOnlyHint": True,
        "openWorldHint": False,
    }  # all of it from `effect="read"` and `own=True`
    assert annotations_for(world.row) == {"readOnlyHint": True, "openWorldHint": False}
    assert listed.meta == marks_for(world.row) == {"x-pisa-own": True}
    assert listed.input_schema["properties"]["kind"]["enum"] == ["voice", "email", "manual", "calendar"]
    assert NAME in {t.name for t in broker.list_tools()}


def test_every_derived_list_takes_the_tool_from_the_table(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = {name: sys.modules[f"pisa.domain.{name}"] for name in ("tools", "effects", "results", "claims")}
    kept = (
        len(old["results"].WRITE_TOOLS),
        len(old["claims"].PROPOSES),
        set(old["claims"]._MOVES),  # pyright: ignore[reportPrivateUsage]
        set(old["claims"].LIST_WRITES),
    )
    rows = (len(tool_table.ROWS), len(old["claims"].STATE_READS))
    new = new_domain(world, tmp_path, monkeypatch)

    assert new["tools"].entry(NAME) == world.row and old["tools"].entry(NAME) is None
    assert len(new["tools"].TOOLS) == rows[0] + 1
    # a read: in the manifest's reads and its own reads, and in the claims' list of state reads
    assert NAME in new["effects"].READ and NAME in new["effects"].OWN_READS
    assert NAME not in old["effects"].READ
    assert new["effects"].outside_read(NAME) is None  # Pisa's own record: it never taints a turn
    assert NAME in new["claims"].STATE_READS and len(new["claims"].STATE_READS) == rows[1] + 1
    assert NAME in new["claims"].LIST_TOUCH  # the claims' read of "the list" now counts it
    # and what a read does not move: the writes, the proposals, the other lists
    assert new["effects"].MANIFEST[NAME] == "read"
    assert len(new["results"].WRITE_TOOLS) == kept[0] and len(new["claims"].PROPOSES) == kept[1]
    assert new["claims"]._MOVES == kept[2] and new["claims"].LIST_WRITES == kept[3]  # pyright: ignore[reportPrivateUsage]


def test_effort_tool(world: World, added: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """The files a real new tool moves, found by building every frozen artefact with the tool in it."""
    moved = {f"pisa/{MODULE}", f"pisa/{TABLE}"}  # the module, and the table the generator rewrites

    # the model's definitions, as the snapshot test records them
    frozen = json.loads((SNAPSHOTS / "tool_definitions.json").read_text(encoding="utf-8"))
    now = {kind: definitions(kind, monkeypatch) for kind in KINDS}
    now |= {kind: definitions(base, monkeypatch, default=True) for kind, base in DEFAULT_KINDS.items()}
    now |= {kind: night_definitions(defer, monkeypatch) for kind, defer in NIGHT_KINDS.items()}
    grew = {kind for kind in now if [n for n, _ in now[kind]] != [n for n, _ in frozen[kind]]}
    assert grew  # a deferred tool is registered everywhere; a tool offered in front shows by its name
    for kind in grew:
        added_names = {n for n, _ in now[kind]} - {n for n, _ in frozen[kind]}
        assert added_names <= {NAME, f"registered:{NAME}"}, kind
    for kind in now:  # a new tool is added: no existing tool's definition changes
        was = {n: h for n, h in frozen[kind]}
        assert all(was.get(n, h) == h for n, h in now[kind]), kind
    moved.add("tests/snapshots/tool_definitions.json")

    # the MCP list a client reads
    from pisa.brain.broker import broker_of

    mcp_now = {kind: broker_of(agent_of(kind, monkeypatch)).digest() for kind in ALL_KINDS}
    mcp_frozen = json.loads((SNAPSHOTS / "mcp_tools.json").read_text(encoding="utf-8"))
    assert mcp_now.keys() == mcp_frozen.keys()
    if {k for k in mcp_now if mcp_now[k] != mcp_frozen[k]}:
        moved.add("tests/snapshots/mcp_tools.json")

    # which tools each situation is offered
    routing_frozen = json.loads((SNAPSHOTS / "routing_offers.json").read_text(encoding="utf-8"))
    routing_now = routing_record(monkeypatch)
    if routing_now != routing_frozen:
        moved.add("tests/snapshots/routing_offers.json")

    assert moved == {
        "pisa/brain/task_tools.py",
        "pisa/domain/tool_table.py",
        "tests/snapshots/tool_definitions.json",
        "tests/snapshots/mcp_tools.json",
        "tests/snapshots/routing_offers.json",
    }
    # each snapshot has its own flag, and the flag is in the test that owns it
    for snapshot, (test, flag) in SNAPSHOT_FLAGS.items():
        assert f"tests/snapshots/{snapshot}" in moved
        assert flag in (TESTS / test).read_text(encoding="utf-8"), snapshot
    # and one command for the table
    assert "python -m pisa_tools.gen_tool_table" in (gen_tool_table.__doc__ or "")
