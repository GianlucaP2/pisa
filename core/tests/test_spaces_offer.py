"""The space tools reach the model with no word list: open_space and read_space, with map_search and
show_places, are loaded on every turn, spoken and typed, whatever the words (no search round). change_space
(and create_events) act on a space: they load once open_space or read_space returned one in the turn (its
revision comes from there anyway), which keeps each model call within the 20,000-token budget."""

import json
import re

import pytest

from tests.routing_situations import Situation, offered

SPACE_TOOLS = ("open_space", "read_space")  # up front
ON_A_SPACE = ("change_space",)  # once a space is in the turn
PHRASES = (
    "organizzami la giornata a Firenze",
    "plan my day in Florence: breakfast, lunch, a museum and dinner",
    "show me bars around here",
    "organise my trip to Rome",
    "che ore sono?",
)


@pytest.mark.parametrize("voice", [False, True])
@pytest.mark.parametrize("words", PHRASES)
def test_the_space_tools_are_loaded_with_no_trigger(
    words: str, voice: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = offered(Situation(words, voice=voice), monkeypatch)
    for name in (*SPACE_TOOLS, "map_search", "show_places"):
        assert tools.get(name) == "loaded", (name, words, voice)
    assert {n: tools.get(n) for n in ON_A_SPACE} == dict.fromkeys(ON_A_SPACE, "search")


class _Offered:
    """A model that keeps the names of the tools each request loads, and answers plainly."""

    def __init__(self) -> None:
        self.tools: list[set[str]] = []

    async def __call__(self, messages, info):  # type: ignore[no-untyped-def]
        self.tools.append({t.name for t in info.function_tools if not t.defer_loading})
        yield "Va bene."


@pytest.mark.parametrize("shows_spaces", [False, True])
def test_the_space_tools_go_to_a_turn_whose_app_shows_spaces(  # type: ignore[no-untyped-def]
    client, db, fake_models, secrets_key, shows_spaces: bool
) -> None:
    """An app that shows no space (below contract 2.13, or one that did not pick `pisa.space`) is not
    offered the space tools: a space it opened could never be on its screen."""
    from tests.conftest import pair, set_key
    from tests.live_app import EXTENSIONS, live

    model = _Offered()
    fake_models.default = model
    set_key(db, secrets_key)
    device_id, token = pair(db)
    app_kind = {"extensions": {**EXTENSIONS, "pisa.space": 1}, "contract": "2.13"} if shows_spaces else {}
    with live(client, token, device_id, **app_kind) as app:
        app.turn("organizzami la giornata a Firenze", source="earbuds_mic")
        app.check()
    assert all((set(SPACE_TOOLS) <= tools) is shows_spaces for tools in model.tools), model.tools
    assert all("show_places" in tools for tools in model.tools)


class _Composes:
    """A model that opens a space, then changes it, one call a round; it keeps each request's tools and its
    size in tokens: about 4 characters each, the instructions and the tools once, and the turn's messages
    (each request's own copy of the instructions left out: the wire sends them once)."""

    def __init__(self) -> None:
        self.tools: list[set[str]] = []
        self.sent: list[int] = []

    async def __call__(self, messages, info):  # type: ignore[no-untyped-def]
        from dataclasses import replace

        from pydantic_ai.messages import ModelRequest, ToolReturnPart
        from pydantic_ai.models.function import DeltaToolCall

        revealed = set(info.model_request_parameters.revealed_tool_names)
        self.tools.append({t.name for t in info.function_tools if not t.defer_loading} | revealed)
        tools = json.dumps([t.parameters_json_schema | {"d": t.description} for t in info.function_tools])
        history = [replace(m, instructions=None) if isinstance(m, ModelRequest) else m for m in messages]
        self.sent.append((len(info.instructions or "") + len(tools) + len(str(history))) // 4)
        returns = [str(p.content) for p in messages[-1].parts if isinstance(p, ToolReturnPart)]
        if len(self.tools) == 1:
            opened = {"title": "Firenze", "purpose": "Il giro di sabato"}
            yield {0: DeltaToolCall(name="open_space", json_args=json.dumps(opened))}
        elif len(self.tools) == 2 and (found := re.search(r"space_id (\S+), revision (\d+)", returns[0])):
            ops = [{"op": "add", "block": {"type": "text", "text": "Sabato"}}]
            args = {"space_id": found[1], "base_revision": int(found[2]), "ops": ops}
            yield {0: DeltaToolCall(name="change_space", json_args=json.dumps(args))}
        else:
            yield "Fatto."


def test_a_turn_opens_a_space_then_changes_it_with_no_search_round(  # type: ignore[no-untyped-def]
    client, db, fake_models, secrets_key, monkeypatch
) -> None:
    """On a model that reveals by reference (a model that can't keeps the turn-start list all turn and finds
    them through search_tools)."""
    from pisa.brain import tool_search
    from tests.conftest import pair, set_key
    from tests.live_app import EXTENSIONS, live

    monkeypatch.setattr(tool_search, "by_reference", lambda model: True)
    model = _Composes()
    fake_models.default = model
    set_key(db, secrets_key)
    device_id, token = pair(db)
    with live(client, token, device_id, extensions={**EXTENSIONS, "pisa.space": 1}, contract="2.13") as app:
        app.turn("organizzami sabato a Firenze", source="earbuds_mic")
        app.check()
    assert len(model.tools) == 3, model.tools
    for name in ("change_space", "create_events"):  # they act on the space open_space returned
        assert name not in model.tools[0] and name in model.tools[1], name
    assert all("search_tools" in tools for tools in model.tools)  # offered, never called
    (blocks,) = db.execute("SELECT count(*) FROM space_blocks").fetchone() or (0,)
    assert blocks == 1
    assert max(model.sent) < 20_000, model.sent  # each call within the budget
