"""No tool is offered for a word the user said (D-184 §7, D-141): the regexes that did are gone, and the
phrasings that missed them (SPACES-DESIGN §2) have the tools they need loaded at once, spoken and typed,
with no search round."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo

from pisa.brain import routing_words
from pisa.domain import research
from pisa.domain.errors import PisaError
from tests.routing_situations import Situation, agent_for, offered

PHRASINGS = [
    "organizzami la giornata a Firenze",
    "plan my day in Florence: breakfast, lunch, a museum and dinner",
    "show me bars around here",
    "organise my trip to Rome",
    "dove mangio stasera",
    "where can I eat sushi near me",
]
LOADED = {"map_search", "show_places"}
# The two largest screen answers stay behind the catalog (A1, the 20,000-token budget of D-185): their catalog
# lines name them, the search finds them, and the turn after a research turn offers them at once.
BEHIND_THE_CATALOG = {"show_sheet", "show_findings"}
# The tools that act on a search's result load once that result is in the turn (the 20,000-token budget):
# the place tools once map_search found places (or the last research's places are kept), read_page once
# web_search answered. Up front they are in the catalog, found by the search like any other.
AFTER_PLACES = {"place_details", "show_place", "compare_places", "open_at"}
AFTER_THE_WEB = {"read_page"}


def test_the_word_list_offers_are_gone() -> None:
    assert not hasattr(routing_words, "tools_for") and not hasattr(routing_words, "RULES")
    assert not hasattr(research, "tools_for")


@pytest.mark.parametrize("voice", [False, True], ids=["typed", "spoken"])
@pytest.mark.parametrize("words", PHRASINGS)
def test_the_tools_a_request_needs_are_loaded_with_no_search_round(
    monkeypatch: pytest.MonkeyPatch, words: str, voice: bool
) -> None:
    got = offered(Situation(words=words, voice=voice), monkeypatch)
    assert {n for n in LOADED if got.get(n) == "loaded"} == LOADED, {n: got.get(n) for n in LOADED}


def test_the_same_tools_are_loaded_whatever_was_said(monkeypatch: pytest.MonkeyPatch) -> None:
    """What is loaded does not follow the words: any two sentences have the same loaded set (state aside)."""
    one = offered(Situation(words="trovami una pizzeria vicino a casa"), monkeypatch)
    two = offered(Situation(words="che ore sono?"), monkeypatch)
    assert {n for n, v in one.items() if v == "loaded"} == {n for n, v in two.items() if v == "loaded"}


@pytest.mark.parametrize("voice", [False, True], ids=["typed", "spoken"])
def test_the_sheet_and_the_findings_are_found_not_loaded(
    monkeypatch: pytest.MonkeyPatch, voice: bool
) -> None:
    got = offered(Situation(words="dove mangio stasera", voice=voice), monkeypatch)
    assert {n: got.get(n) for n in BEHIND_THE_CATALOG} == dict.fromkeys(BEHIND_THE_CATALOG, "search")


def test_the_turn_after_a_research_turn_offers_them_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    got = offered(Situation(words="e il secondo?", findings=True), monkeypatch)
    assert {n: got.get(n) for n in BEHIND_THE_CATALOG} == dict.fromkeys(BEHIND_THE_CATALOG, "loaded")


@pytest.mark.parametrize("voice", [False, True], ids=["typed", "spoken"])
def test_the_tools_that_act_on_a_search_s_result_are_not_loaded_before_it(
    monkeypatch: pytest.MonkeyPatch, voice: bool
) -> None:
    got = offered(Situation(words="dove mangio stasera", voice=voice), monkeypatch)
    after = AFTER_PLACES | AFTER_THE_WEB
    assert {n: got.get(n) for n in after} == dict.fromkeys(after, "search")


def test_the_last_research_s_places_load_the_place_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    got = offered(Situation(words="e il secondo?", findings=True), monkeypatch)
    assert {n: got.get(n) for n in AFTER_PLACES} == dict.fromkeys(AFTER_PLACES, "loaded")


PLACE = {"id": "p-1", "name": "Trattoria Esempio", "address": "Via Esempio 1, Roma", "provider": "osm"}
PAGE = {"url": "https://example.com/menu", "title": "Menu", "snippet": "Carbonara"}


def _run(monkeypatch: pytest.MonkeyPatch, script: list[tuple[str, dict[str, Any]]]) -> list[set[str]]:
    """A turn whose model calls `script`'s tools one per round, on a model that reveals by reference (one
    that can't keeps the turn-start list: below): the tools each request has loaded or revealed."""
    from pisa.brain import tool_search

    monkeypatch.setattr(tool_search, "by_reference", lambda model: True)
    loaded: list[set[str]] = []

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        revealed = set(info.model_request_parameters.revealed_tool_names)
        loaded.append({t.name for t in info.function_tools if not t.defer_loading} | revealed)
        step = len(loaded) - 1
        if step < len(script):
            name, args = script[step]
            return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args)])
        return ModelResponse(parts=[TextPart(content="Ecco.")])

    agent = agent_for(Situation(words="dove mangio stasera"), monkeypatch, model)
    asyncio.run(agent.run("dove mangio stasera"))
    return loaded


def test_a_place_turn_needs_no_search_round(monkeypatch: pytest.MonkeyPatch) -> None:
    """map_search, then place_details, then show_places: each is loaded in the request that calls it."""
    import tests.routing_situations as rs

    services = rs._services()  # pyright: ignore[reportPrivateUsage]
    services.map_search = AsyncMock(return_value=[PLACE])
    # its details aren't the point here: the map has none for it (place_details says so)
    services.find = AsyncMock(side_effect=PisaError("not_found", "no details for this place"))
    monkeypatch.setattr(rs, "_services", lambda: services)
    script = [
        ("map_search", {"query": "trattoria", "near": "here"}),
        ("place_details", {"place": "p-1"}),
        ("show_places", {"title": "Trattorie", "request": "dove mangio", "places": []}),
    ]
    loaded = _run(monkeypatch, script)
    # no search_tools round: each request has the tool its round calls loaded already
    assert len(loaded) == 4 and all(name in loaded[i] for i, (name, _) in enumerate(script))
    assert "place_details" not in loaded[0] and AFTER_PLACES <= loaded[1]


def test_read_page_loads_once_the_web_search_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    import tests.routing_situations as rs

    services = rs._services()  # pyright: ignore[reportPrivateUsage]
    services.web_search = AsyncMock(return_value=[PAGE])
    monkeypatch.setattr(rs, "_services", lambda: services)
    loaded = _run(monkeypatch, [("web_search", {"query": "trattoria menu"})])
    assert "read_page" not in loaded[0] and "web_search" in loaded[0] and "read_page" in loaded[1]


def test_on_a_model_that_reveals_by_reference_they_join_the_newest_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Revealed by reference (`tool_addition`), in the request that carries the search's result: the tool
    list and the requests the model already answered stay the same bytes."""
    import tests.routing_situations as rs
    from pisa.brain import tool_search

    monkeypatch.setattr(tool_search, "by_reference", lambda model: True)
    services = rs._services()  # pyright: ignore[reportPrivateUsage]
    services.map_search = AsyncMock(return_value=[PLACE])
    monkeypatch.setattr(rs, "_services", lambda: services)
    revealed: list[set[str]] = []

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        revealed.append(set(info.model_request_parameters.revealed_tool_names))
        if len(revealed) == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="map_search", args={"query": "trattoria"})])
        return ModelResponse(parts=[TextPart(content="Ecco.")])

    asyncio.run(agent_for(Situation(words="dove mangio stasera"), monkeypatch, model).run("dove mangio"))
    assert revealed == [set(), AFTER_PLACES]


@pytest.mark.parametrize("voice", [False, True], ids=["typed", "spoken"])
def test_a_follow_up_after_a_turn_that_showed_places_loads_the_place_tools(
    monkeypatch: pytest.MonkeyPatch, voice: bool
) -> None:
    got = offered(Situation(words="e il secondo?", voice=voice, places_shown=True), monkeypatch)
    assert {n: got.get(n) for n in AFTER_PLACES} == dict.fromkeys(AFTER_PLACES, "loaded")


class _Loads:
    """A model that keeps the tools each request loads, and answers plainly."""

    def __init__(self) -> None:
        self.tools: list[set[str]] = []

    async def __call__(self, messages, info):  # type: ignore[no-untyped-def]
        self.tools.append({t.name for t in info.function_tools if not t.defer_loading})
        yield "Va bene."


@pytest.mark.parametrize("source", ["typed", "earbuds_mic"], ids=["typed", "spoken"])
@pytest.mark.parametrize("frames", ["places", "none"])
def test_after_a_map_search_and_show_places_turn_place_details_is_loaded_on_the_first_request(  # type: ignore[no-untyped-def]
    client, db, fake_models, secrets_key, source: str, frames: str
) -> None:
    """The conversation's last turn showed places (map_search, then show_places): its kept frame holds their
    ids, so the follow-up's first request has the place tools, with no search round. State, not words: the
    same words after a turn that showed none have them only through the search."""
    import uuid

    from psycopg.types.json import Jsonb

    from tests.conftest import pair, set_key
    from tests.live_app import live

    model = _Loads()
    fake_models.default = model
    set_key(db, secrets_key)
    device_id, token = pair(db)
    now = client.app.state.runtime.clock()
    conversation = uuid.uuid4()
    place = str(uuid.uuid4())
    card = {
        "title": "Trattorie",
        "request": "dove mangio",
        "places": [{"place_id": place, "name": "Esempio"}],
    }
    shown = [{"kind": "places", "object_id": "places:1", "data": card}]
    if frames == "none":
        shown = [{"kind": "sheet", "object_id": "sheet:1", "data": {}}]
    db.execute(
        "INSERT INTO conversations (id, device_id, started_at, last_message_at) VALUES (%s, %s, %s, %s)",
        (conversation, device_id, now, now),
    )
    db.execute(
        "INSERT INTO messages (conversation_id, role, content, lang, created_at) "
        "VALUES (%s, 'user', 'dove mangio stasera', 'it-IT', %s)",
        (conversation, now),
    )
    db.execute(
        "INSERT INTO messages (conversation_id, role, content, lang, created_at, shown) "
        "VALUES (%s, 'assistant', 'Eccone tre.', 'it-IT', %s, %s)",
        (conversation, now, Jsonb(shown)),
    )
    with live(client, token, device_id) as app:
        app.turn("e il secondo?", source=source)
    assert ("place_details" in model.tools[0]) is (frames == "places"), model.tools[0]


# --- the later round's reveal on the wire of the adapters pisa ships ------------------------------------

WIRE_MODEL = "claude-haiku-5-5"  # an Anthropic model that reveals by reference (`tool_addition`)


def _wire_turn(
    monkeypatch: pytest.MonkeyPatch, script: list[tuple[str, dict[str, Any]]]
) -> tuple[Any, list[Any]]:
    """A turn on Pydantic AI's AnthropicModel, answered locally: the model calls `script`'s tools one per
    round, then answers. Returns the run's result and each request's wire body."""
    import json

    import httpx2
    from anthropic import AsyncAnthropic
    from pydantic_ai.models.anthropic import AnthropicModel
    from pydantic_ai.providers.anthropic import AnthropicProvider

    import tests.routing_situations as rs

    bodies: list[dict[str, Any]] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        step = len(bodies) - 1
        if step < len(script):
            name, args = script[step]
            content = [{"type": "tool_use", "id": f"toolu_{step}", "name": name, "input": args}]
            stop = "tool_use"
        else:
            content, stop = [{"type": "text", "text": "Ecco."}], "end_turn"
        return httpx2.Response(200, json={"id": f"msg_{step}", "type": "message", "role": "assistant",
                                          "model": WIRE_MODEL, "content": content, "stop_reason": stop,
                                          "usage": {"input_tokens": 1, "output_tokens": 1}})  # fmt: skip

    client = AsyncAnthropic(api_key="-".join(("test", "placeholder")), http_client=httpx2.AsyncClient(
        transport=httpx2.MockTransport(answer)))  # fmt: skip
    model = AnthropicModel(WIRE_MODEL, provider=AnthropicProvider(anthropic_client=client))
    services = rs._services()  # pyright: ignore[reportPrivateUsage]
    services.map_search = AsyncMock(return_value=[PLACE])
    services.find = AsyncMock(side_effect=PisaError("not_found", "no details for this place"))
    monkeypatch.setattr(rs, "_services", lambda: services)
    agent = agent_for(Situation(words="dove mangio stasera"), monkeypatch, model)
    return asyncio.run(agent.run("dove mangio stasera")), bodies


def _plain(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The wire's messages without their cache breakpoints (they move to the newest block each round)."""
    import json

    return json.loads(json.dumps(messages).replace(', "cache_control": {"type": "ephemeral"}', ""))


def test_on_anthropic_s_wire_the_later_round_s_tool_results_come_first_and_the_reveal_follows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Anthropic wants a request's tool results first in its user message: the reveal of the place tools
    (`tool_addition`) is its own system entry after that message, never ahead of the results."""
    _, bodies = _wire_turn(monkeypatch, [("map_search", {"query": "trattoria", "near": "here"})])
    messages = bodies[1]["messages"]
    at = next(i for i, m in enumerate(messages) if m["role"] == "user" and any(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in m["content"]))  # fmt: skip
    assert messages[at]["content"][0]["type"] == "tool_result"
    assert all(b["type"] == "tool_result" for b in messages[at]["content"])
    following = messages[at + 1]
    assert following["role"] == "system"
    assert {b["tool"]["name"] for b in following["content"] if b["type"] == "tool_addition"} == AFTER_PLACES
    assert not any(m["role"] == "system" for m in messages[:at])  # nothing revealed before the result


def test_the_reveal_is_kept_in_the_history_so_the_next_round_neither_repeats_nor_rewrites_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The processed history keeps the delta: the round after it sees it as shown (no second reveal), and
    the request already answered goes out again as it was."""
    from pydantic_ai.messages import ModelRequest, ToolAvailabilityDeltaPart

    result, bodies = _wire_turn(
        monkeypatch,
        [("map_search", {"query": "trattoria", "near": "here"}), ("place_details", {"place": "p-1"})],
    )
    second, third = _plain(bodies[1]["messages"]), _plain(bodies[2]["messages"])
    assert third[: len(second)] == second  # the answered requests, the same bytes
    additions = [
        b for m in third if m["role"] == "system" for b in m["content"] if b["type"] == "tool_addition"
    ]
    assert len(additions) == len(AFTER_PLACES)  # revealed once
    kept = [p for m in result.all_messages() if isinstance(m, ModelRequest) for p in m.parts
            if isinstance(p, ToolAvailabilityDeltaPart)]  # fmt: skip
    assert [set(p.tools_added) for p in kept] == [AFTER_PLACES]


# --- a model that can't reveal by reference: one tool list for the whole turn -------------------------------


def test_on_a_model_that_can_t_reveal_by_reference_every_request_of_the_turn_has_the_same_tool_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The offered list is the turn-start offers on every round, the same bytes (the cached prefix and the
    turn's earlier thinking stay valid): the tools that act on a result are reached through search_tools."""
    import dataclasses
    import json

    import tests.routing_situations as rs

    services = rs._services()  # pyright: ignore[reportPrivateUsage]
    services.map_search = AsyncMock(return_value=[PLACE])
    services.web_search = AsyncMock(return_value=[PAGE])
    monkeypatch.setattr(rs, "_services", lambda: services)
    lists: list[str] = []
    script = [("map_search", {"query": "trattoria", "near": "here"}), ("web_search", {"query": "menu"})]

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        lists.append(json.dumps([dataclasses.asdict(t) for t in info.function_tools], sort_keys=True))
        if len(lists) <= len(script):
            name, args = script[len(lists) - 1]
            return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args)])
        return ModelResponse(parts=[TextPart(content="Ecco.")])

    asyncio.run(agent_for(Situation(words="dove mangio stasera"), monkeypatch, model).run("dove mangio"))
    assert len(lists) == 3 and len(set(lists)) == 1
    loaded = {t["name"] for t in json.loads(lists[0]) if not t["defer_loading"]}
    assert not (AFTER_PLACES | AFTER_THE_WEB) & loaded  # as the turn started: found by the search


QUERIES = (
    "Tool names, or a few English words for what you need done. Each query is matched on its own: send "
    "one per need."
)


def test_search_tools_query_argument_reads_the_confirmed_words(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.routing_situations import first_request

    _, info, _ = first_request(Situation(), monkeypatch)
    (search,) = [t for t in info.function_tools if t.name == "search_tools"]
    assert search.parameters_json_schema["properties"]["queries"]["description"] == QUERIES
