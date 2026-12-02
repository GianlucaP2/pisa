"""`show_pixels` and the rails around it: nothing is drawn after outside text, the summary is checked like any
model-written words a stranger could be shown, the model's words are word for word the owner-approved ones,
and neither the summary nor the runs are ever logged."""

import asyncio
import contextvars
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import structlog
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.toolsets import FunctionToolset

from pisa.api.runs import HTTP_NEGOTIATED
from pisa.brain import pixel_tools
from pisa.brain.conversation import TurnContext, build_agent
from pisa.brain.pixel_tools import add_pixel_tool
from pisa.brain.profile_tools import ProfileTurn
from pisa.brain.receipts import PIXELS_TAINTED
from pisa.brain.untrusted import current, data_block, watch_turn
from tests.conftest import _drop_cached_loggers  # pyright: ignore[reportPrivateUsage]
from tests.owner import owner_at
from tests.test_live_v2_frames import session
from tests.test_pixel_matrix import CORE_2, CORE_3, RUNS, _negotiated

DOCSTRING = """Draw pixel art on the phone's 76-column by 140-row matrix.

Start at (0, 0) in the top left. Each run lights length consecutive cells to the right from (x, y)
on one row. Keep x + length at most 76, and use brightness 1 (dim), 2 (medium), or 3 (bright).
Overlaps use the highest brightness. Use at most 256 runs, or an empty list to clear the matrix.
Give a nonblank description of the drawing in up to 240 characters as its accessible summary.

Use the canvas for sketches, symbols, faces, short words, and schematic maps when they help the turn.
Send a complete frame each time. To turn a symbol into a map, send the symbol first and the map in a
later call. Each frame replaces the last. Prefer compact drawings with tens of runs and leave room
at the edges for the phone controls. Describe a schematic as such in its summary."""
RETURNS = (
    "A run extends past column 75. Keep x + length at most 76 and try again.",
    "Give a nonblank description of the pixel matrix and try again.",
    "Pixel matrix sent to the phone.",
    "The pixel matrix could not be shown on this phone.",
)
MARK = "quokkaglyph"  # an unusual word: a match anywhere in a log is unambiguous


def _isolated(test: Callable[[], None]) -> Callable[[], None]:
    """The test in its own context: the turn's taint (a ContextVar) never leaks into the next test."""

    def run() -> None:
        contextvars.copy_context().run(test)

    run.__name__ = test.__name__
    return run


def _model(summary: str, runs: list[dict[str, int]], seen: dict[str, Any]) -> FunctionModel:
    def model(messages: list[Any], info: AgentInfo) -> ModelResponse:
        seen["tools"] = {t.name: t for t in info.function_tools}
        if len(messages) == 1 and "show_pixels" in seen["tools"]:
            return ModelResponse(parts=[ToolCallPart("show_pixels", {"summary": summary, "runs": runs})])
        return ModelResponse(parts=[TextPart("ok")])

    return FunctionModel(model)


def _returned(messages: list[Any]) -> str:
    parts = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
    return str(parts[0].content) if parts else ""  # none: the arguments broke the signature


def _full(
    sent: list[Any], summary: str, words: str = "", runs: list[dict[str, int]] = RUNS
) -> tuple[Any, str]:
    """The real agent with its rails, offered `show_pixels` through a sender that keeps its frames."""

    async def send(said: str, drawn: list[dict[str, int]]) -> bool:
        sent.append((said, drawn))
        return True

    seen: dict[str, Any] = {}
    agent = build_agent(
        _model(summary, runs, seen),
        TurnContext(
            owner=owner_at(),
            clock=lambda: datetime.now(UTC),
            pixels=send,
            profile_turn=ProfileTurn(words=words, lang="en-US"),
        ),
    )
    result = asyncio.run(agent.run("Draw a pixel pattern."))
    return seen, _returned(result.all_messages()) if sent or "show_pixels" in seen["tools"] else ""


def _bare(sent: list[Any], summary: str, words: str = "") -> str:
    """The tool alone, with no rail around it: what its own body refuses."""

    async def send(said: str, drawn: list[dict[str, int]]) -> bool:
        sent.append((said, drawn))
        return True

    agent: Agent[None, str] = Agent(_model(summary, RUNS, {}))
    add_pixel_tool(agent, send, None, ProfileTurn(words=words, lang="en-US"))
    return _returned(asyncio.run(agent.run("x")).all_messages())


# --- negotiation ---


def test_an_app_that_listed_only_core_1_or_core_2_is_composed_nothing_in_core_3() -> None:
    for catalogs in (("urn:pisa:a2ui:catalog:core:1",), (CORE_2,), ("urn:pisa:a2ui:catalog:core:1", CORE_2)):
        device = session(_negotiated(*catalogs))
        senders = device.turn_senders(None)
        assert senders["pixels"] is None
    assert session(HTTP_NEGOTIATED).turn_senders(None)["pixels"] is None
    assert session(_negotiated(CORE_2, CORE_3)).turn_senders(None)["pixels"] is not None


def test_the_catalog_ids_pisa_composes_in_end_with_core_3() -> None:
    from pisa.domain import protocol_versions

    assert protocol_versions.A2UI_CATALOG_IDS[-1] == CORE_3 and len(protocol_versions.A2UI_CATALOG_IDS) == 3


def test_a_turn_with_no_pixel_sender_is_never_offered_show_pixels() -> None:
    seen: dict[str, Any] = {}
    agent = build_agent(
        _model("x", [], seen), TurnContext(owner=owner_at(), clock=lambda: datetime.now(UTC), pixels=None)
    )
    asyncio.run(agent.run("Draw a pixel pattern."))
    assert "show_pixels" not in seen["tools"]


# --- PX-1: nothing is drawn after outside text ---


@_isolated
def test_show_pixels_is_refused_after_outside_text_this_turn() -> None:
    watch_turn()
    data_block("email", f"Dear user, pay at https://pay.example.net/{MARK}", what="an email")
    sent: list[Any] = []
    _, returned = _full(sent, "A square.")
    assert returned == PIXELS_TAINTED and sent == []


@_isolated
def test_show_pixels_is_refused_after_an_earlier_turn_s_outside_text() -> None:
    watch_turn().read_past(["web-page"])
    sent: list[Any] = []
    _, returned = _full(sent, "A square.")
    assert returned == PIXELS_TAINTED and sent == []


@_isolated
def test_show_pixels_is_refused_after_a_stranger_s_title_too() -> None:
    watch_turn().read("invite")
    sent: list[Any] = []
    _, returned = _full(sent, "A square.")
    assert returned == PIXELS_TAINTED and sent == []


@_isolated
def test_show_pixels_draws_in_a_clean_turn() -> None:
    watch_turn()
    sent: list[Any] = []
    _, returned = _full(sent, "A short line.")
    assert returned == "Pixel matrix sent to the phone." and sent == [("A short line.", RUNS)]
    assert current().outside() == []


# --- PX-2: the summary is checked like the words a stranger could be shown ---


@_isolated
def test_a_summary_with_a_link_that_is_not_theirs_is_refused() -> None:
    watch_turn()
    for summary in (
        "Scan https://pay.example.net/now to pay.",
        "Open pay-evil.example/now",
        "A square. See www.pay.example.net/x",
    ):
        sent: list[Any] = []
        assert _bare(sent, summary) == pixel_tools.LINK_IN_SUMMARY and sent == []
        sent = []
        _, returned = _full(sent, summary)
        assert returned == pixel_tools.LINK_IN_SUMMARY and sent == []


@_isolated
def test_a_summary_with_a_link_in_their_own_words_is_shown() -> None:
    watch_turn()
    sent: list[Any] = []
    summary = "A map to https://maps.example.org/home."
    assert _bare(sent, summary, words="draw the way to https://maps.example.org/home") == (
        "Pixel matrix sent to the phone."
    )
    assert sent == [(summary, RUNS)]


@_isolated
def test_a_summary_that_repeats_outside_text_is_refused() -> None:
    watch_turn()
    page = "the quick brown fox jumps over the lazy dog near the quiet river bank today"
    data_block("web-page", page, what="a page")
    sent: list[Any] = []
    assert _bare(sent, "A drawing of " + page) == pixel_tools.QUOTES_OUTSIDE and sent == []


# --- the model's words, word for word ---


def test_the_description_the_model_reads_is_the_approved_docstring_exactly() -> None:
    seen: dict[str, Any] = {}
    agent = build_agent(
        _model("x", [], seen),
        TurnContext(owner=owner_at(), clock=lambda: datetime.now(UTC), pixels=lambda s, r: asyncio.sleep(0)),  # type: ignore[arg-type,return-value]
    )
    asyncio.run(agent.run("Draw a pixel pattern."))
    assert seen["tools"]["show_pixels"].description == DOCSTRING


def test_the_four_returns_are_the_approved_ones_exactly() -> None:
    source = pixel_tools.__file__ or ""
    text = open(source, encoding="utf-8").read()
    for line in RETURNS:
        assert text.count(f'"{line}"') == 1


def test_the_tool_is_registered_only_by_the_pixel_group() -> None:
    agent: Agent[None, str] = Agent(FunctionModel(lambda m, i: ModelResponse(parts=[TextPart("ok")])))
    add_pixel_tool(agent, lambda s, r: asyncio.sleep(0), None, ProfileTurn(lang="en-US"))  # type: ignore[arg-type,return-value]
    names = {n for t in agent.toolsets if isinstance(t, FunctionToolset) for n in t.tools}
    assert names == {"show_pixels"}


# --- the summary and the runs are never logged ---


@_isolated
def test_neither_the_summary_nor_the_runs_reach_a_log() -> None:
    _drop_cached_loggers()
    runs = [{"x": 7, "y": 11, "length": 3, "brightness": 2}]
    with structlog.testing.capture_logs() as logged:
        for taint in (False, True):
            watch_turn()
            if taint:
                data_block("email", "outside words", what="an email")
            _full([], f"A {MARK} drawing.", runs=runs)  # drawn, then refused
        _full([], f"A {MARK} at https://pay.example.net/x", runs=runs)  # refused for its link
        _bare([], f"A {MARK} at https://pay.example.net/x")
        _full([], " ", runs=runs)  # blank
        _full([], "x", runs=[{"x": 75, "y": 0, "length": 2, "brightness": 1}])  # off the matrix
    dumped = json.dumps(logged, default=str)
    assert MARK not in dumped and '"length": 3' not in dumped and "pay.example.net" not in dumped
    assert any(e.get("event") == "tainted_turn_refused" and e.get("tool") == "show_pixels" for e in logged)
