"""The catalog's digest: SHA-256 over the canonical JSON of the parsed catalog.

Comments and white space in the files never reach it, because only parsed values do. Keys are sorted, strings
are NFC, and a list keeps its file order only where order has meaning (states, rules, placements, effects,
tier rows, examples); a list that is a set (authors, a rule's `from`, a row's accepted values) is sorted.
One digest per package, one per type, and one for the whole catalog.
"""

import hashlib
import json
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from pisa.catalog.graph import GraphTypes

# Field names whose lists are sets: their order is the author's, not the catalog's.
_UNORDERED = frozenset(
    {
        "authors",
        "origins",
        "from",
        "tools",
        "changes",
        "gate",
        "grade",
        "confidence",
        "status",
        "conditional",
        "stakes",
        "sender_rule",
        "closes",
        "by_owner",
        "instruction",
        "asserted",
        "origin",
        "joins",
        "to",
        "senses",
        "cues",
        "binds",
        "required_roles",
        "follows",
    }
)
_VERSION = "catalog-digest-1"


@dataclass(frozen=True)
class Digest:
    """Hex digests. `playbooks` keys the cached extraction prefix; `tools` is the tool-list version."""

    catalog: str
    playbooks: str
    sources: str
    skills: str
    tools: str
    tiers: str
    vocabulary: str
    locales: str
    senses: str
    retention: str
    types: str  # node and edge types and event kinds
    matters: str
    packages: Mapping[str, Mapping[str, str]]  # type -> package name -> digest


def _canon(value: Any, key: str = "") -> Any:
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value)
    if isinstance(value, Mapping):
        return {unicodedata.normalize("NFC", str(k)): _canon(v, str(k)) for k, v in value.items()}
    if isinstance(value, list | tuple):
        items = [_canon(v, key) for v in value]
        if key in _UNORDERED:
            items.sort(key=lambda x: json.dumps(x, sort_keys=True, ensure_ascii=False))
        return items
    return value


def canonical_json(value: Any) -> str:
    return json.dumps(
        _canon(value), sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )


def _hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _dump(model: BaseModel) -> Any:
    return model.model_dump(mode="json", by_alias=True)


def compute_digest(
    playbooks: Mapping[str, BaseModel],
    sources: Mapping[str, BaseModel],
    skills: Mapping[str, BaseModel],
    tools: Mapping[str, BaseModel],
    tiers: BaseModel,
    vocabulary: BaseModel,
    locales: Mapping[str, BaseModel],
    senses: Mapping[str, BaseModel],
    retention: BaseModel,
    graph: GraphTypes,
) -> Digest:
    packages: dict[str, dict[str, str]] = {}
    types: dict[str, str] = {}
    for kind, group in (
        ("playbooks", playbooks),
        ("sources", sources),
        ("skills", skills),
        ("tools", tools),
        ("senses", senses),
        ("matters", graph.matters),
    ):
        packages[kind] = {name: _hash(_dump(m)) for name, m in sorted(group.items())}
        types[kind] = _hash({"type": kind, "packages": packages[kind]})
    types["tiers"] = _hash({"type": "tiers", "value": _dump(tiers)})
    types["vocabulary"] = _hash({"type": "vocabulary", "value": _dump(vocabulary)})
    types["locales"] = _hash({"type": "locales", "value": {k: _dump(m) for k, m in locales.items()}})
    types["retention"] = _hash({"type": "retention", "value": _dump(retention)})
    types["types"] = _hash(
        {
            "type": "types",
            "value": {
                kind: {k: _dump(m) for k, m in group.items()}
                for kind, group in (("nodes", graph.nodes), ("edges", graph.edges), ("events", graph.events))
            },
        }
    )
    types["parties"] = _hash(
        {
            "type": "parties",
            "carrier_domains": sorted(graph.carrier_domains),
            "carrier_roles": sorted(graph.carrier_roles),
            "shared_providers": sorted(graph.shared_providers),
        }
    )
    return Digest(
        catalog=_hash({"version": _VERSION, "types": types}),
        playbooks=types["playbooks"],
        sources=types["sources"],
        skills=types["skills"],
        tools=types["tools"],
        tiers=types["tiers"],
        vocabulary=types["vocabulary"],
        locales=types["locales"],
        senses=types["senses"],
        retention=types["retention"],
        types=types["types"],
        matters=types["matters"],
        packages={k: dict(v) for k, v in packages.items()},
    )
