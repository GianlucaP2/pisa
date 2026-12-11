"""The cost of reaching the tools with no word list (D-184 §7): the tools loaded plus the catalog, counted
with the o200k tokenizer (a stand-in for the providers' own), on the agent built with every tool family on."""

import json
from typing import Any

import pytest
import tiktoken

from tests.routing_situations import Situation, first_request

TYPED_MAX = 16000
SPOKEN_MAX = 14000
_ENCODING = tiktoken.get_encoding("o200k_base")


def tokens(situation: Situation, monkeypatch: pytest.MonkeyPatch) -> tuple[int, int, int]:
    """(loaded tools' name, description and parameters; the catalog; their sum)."""
    from pisa.brain.tool_catalog import HEADER

    _, info, said = first_request(situation, monkeypatch)

    def count(text: str) -> int:
        return len(_ENCODING.encode(text))

    def tool(t: Any) -> int:
        return count(
            f"{t.name}\n{t.description or ''}\n{json.dumps(t.parameters_json_schema, sort_keys=True)}"
        )

    loaded = sum(tool(t) for t in info.function_tools if not t.defer_loading)
    catalog = count(HEADER + said.split(HEADER.strip(), 1)[1]) if HEADER.strip() in said else 0
    return loaded, catalog, loaded + catalog


def test_loaded_tools_and_catalog_stay_within_the_budget_typed(monkeypatch: pytest.MonkeyPatch) -> None:
    loaded, catalog, total = tokens(Situation(), monkeypatch)
    print(f"typed: loaded {loaded}, catalog {catalog}, total {total}")
    assert catalog > 0 and total <= TYPED_MAX, (loaded, catalog, total)


def test_loaded_tools_and_catalog_stay_within_the_budget_spoken(monkeypatch: pytest.MonkeyPatch) -> None:
    loaded, catalog, total = tokens(Situation(voice=True), monkeypatch)
    print(f"spoken: loaded {loaded}, catalog {catalog}, total {total}")
    assert catalog > 0 and total <= SPOKEN_MAX, (loaded, catalog, total)
