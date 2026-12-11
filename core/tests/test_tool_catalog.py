"""The catalog of the deferred tools in the cached prefix (D-184 §7): one line each, short, in the registry's
order, the same bytes on every turn, typed or spoken."""

from typing import Any

import pytest
from pydantic_ai.toolsets import FunctionToolset

from pisa.brain.tool_catalog import HEADER, LINE_MAX
from pisa.domain.tools import REGISTRY
from tests.routing_situations import Situation, first_request


def _catalog(text: str) -> list[str]:
    assert HEADER.strip() in text
    return [x for x in text.split(HEADER.strip(), 1)[1].split("\n")[1:] if x.strip()]


def _deferred(agent: Any) -> list[str]:
    """The names of the agent's tools that the search finds (their `defer_loading`), in the agent's order."""
    return [
        name
        for toolset in agent.toolsets
        if isinstance(toolset, FunctionToolset)
        for name, t in toolset.tools.items()
        if t.defer_loading
    ]


def test_every_deferred_tool_is_listed_once_in_the_registrys_order(monkeypatch: pytest.MonkeyPatch) -> None:
    agent, _, said = first_request(Situation(), monkeypatch)
    lines = _catalog(said)
    names = [x.split(":")[0] for x in lines]
    deferred = [n for n in _deferred(agent) if n != "run_plan"]
    assert deferred and sorted(names) == sorted(deferred)  # once each, and nothing else
    assert len(set(names)) == len(names)
    registry = list(REGISTRY)
    assert [registry.index(n) for n in names] == sorted(registry.index(n) for n in names)


def test_each_line_is_at_most_sixty_characters_and_says_what_the_tool_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, said = first_request(Situation(), monkeypatch)
    lines = _catalog(said)
    assert lines and all(len(x) <= LINE_MAX for x in lines), [x for x in lines if len(x) > LINE_MAX]
    assert sum(": " in x for x in lines) >= len(lines) * 0.9  # a name alone is the exception


def test_the_catalog_is_the_same_bytes_on_two_turns_and_in_voice(monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, one = first_request(Situation(words="che ore sono?"), monkeypatch)
    _, _, two = first_request(
        Situation(words="trovami una pizzeria", findings=True, drawing=True), monkeypatch
    )
    agent, _, spoken = first_request(Situation(voice=True), monkeypatch)
    assert HEADER.strip() in one and one == two  # the whole fixed prefix, whatever the turn holds
    typed_lines, voice_lines = _catalog(one), _catalog(spoken)
    # in voice fewer tools are loaded, so the catalog has more lines; the lines of the typed one are the same
    # bytes, in the same order
    assert [x for x in voice_lines if x in typed_lines] == typed_lines
    assert {x.split(":")[0] for x in voice_lines} == {n for n in _deferred(agent) if n != "run_plan"}
