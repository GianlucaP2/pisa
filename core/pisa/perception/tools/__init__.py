"""The seven model tools as data: `schema.json` holds the shared `$defs` and each tool's MCP `Tool` fields.

`tools()` hands them out as MCP `Tool` dicts (`name`, `title`, `description`, `inputSchema`, `outputSchema`,
`annotations`), each schema carrying the shared `$defs` so that its `$ref`s resolve on their own. Every schema
is walked by our own checker when the file is loaded: a keyword it does not know refuses the file.

`check_arguments(name, arguments)` is V1: the arguments satisfy the tool's input schema and nothing more. It
returns (code, pointer) pairs from the checker, never a value of the arguments.
"""

import copy
import json
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import Any

from pisa.perception.schema_check import check, supported

SCHEMA_FILE = Path(__file__).resolve().parent / "schema.json"
TOOL_FIELDS = ("name", "title", "description", "inputSchema", "outputSchema", "annotations")
READ_TOOLS = ("graph.search", "graph.neighbors", "graph.timeline")
WRITE_TOOLS = ("graph.create_node", "graph.create_edge", "graph.propose_merge", "graph.retract")
# MCP's code for a call whose name or arguments are invalid (JSON-RPC "Invalid params")
INVALID_PARAMS = -32602


@cache
def _document() -> Mapping[str, Any]:
    doc = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    defs = doc["$defs"]
    for sub in defs.values():
        supported(sub, {"$defs": defs})
    out: dict[str, Mapping[str, Any]] = {}
    for tool in doc["tools"]:
        if set(tool) != set(TOOL_FIELDS):
            raise ValueError("tool fields differ from the MCP Tool fields")
        for key in ("inputSchema", "outputSchema"):
            supported(tool[key], {"$defs": defs})
        if tool["name"] in out:
            raise ValueError("tool named twice")
        out[tool["name"]] = tool
    if tuple(out) != (*READ_TOOLS, *WRITE_TOOLS):
        raise ValueError("the tools are not the seven of the contract")
    return MappingProxyType({"$defs": defs, "tools": MappingProxyType(out)})


def defs() -> dict[str, Any]:
    """The shared `$defs`, a fresh copy."""
    return copy.deepcopy(dict(_document()["$defs"]))


def _with_defs(schema: Mapping[str, Any]) -> dict[str, Any]:
    return {**copy.deepcopy(dict(schema)), "$defs": defs()}


def tool(name: str) -> dict[str, Any]:
    """One MCP `Tool` dict, its schemas carrying the shared `$defs`. `KeyError` for an unknown name."""
    raw = _document()["tools"][name]
    out = copy.deepcopy(dict(raw))
    out["inputSchema"] = _with_defs(raw["inputSchema"])
    out["outputSchema"] = _with_defs(raw["outputSchema"])
    return out


def tools() -> list[dict[str, Any]]:
    """The seven MCP `Tool` dicts, in the contract's order."""
    return [tool(name) for name in _document()["tools"]]


def names() -> tuple[str, ...]:
    return tuple(_document()["tools"])


def input_schema(name: str) -> dict[str, Any]:
    return tool(name)["inputSchema"]


def check_arguments(name: str, arguments: Any) -> list[tuple[str, str]]:
    """V1 for one call: every (code, pointer) at which `arguments` breaks the tool's input schema."""
    return check(input_schema(name), arguments)


__all__ = [
    "INVALID_PARAMS",
    "READ_TOOLS",
    "SCHEMA_FILE",
    "TOOL_FIELDS",
    "WRITE_TOOLS",
    "check_arguments",
    "defs",
    "input_schema",
    "names",
    "tool",
    "tools",
]
