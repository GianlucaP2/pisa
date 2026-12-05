"""`show_glyph_matrix` and the rails around it: nothing is drawn after outside text, the summary and every
word on the canvas are checked like any model-written words a stranger could be shown, the model's words
are word for word the owner-approved ones, and neither the program nor its summary is ever logged or kept."""

import asyncio
import contextvars
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import structlog
from pydantic_ai import Agent
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.toolsets import FunctionToolset

from pisa.api.runs import HTTP_NEGOTIATED
from pisa.brain import glyph_tools
from pisa.brain.conversation import TurnContext, build_agent
from pisa.brain.glyph_tools import GlyphProgram, add_glyph_tool
from pisa.brain.history import kept
from pisa.brain.profile_tools import ProfileTurn
from pisa.brain.untrusted import current, data_block, watch_turn
from tests.conftest import _drop_cached_loggers  # pyright: ignore[reportPrivateUsage]
from tests.owner import owner_at
from tests.test_glyph_matrix import CORE_2, CORE_4, PROGRAM, _negotiated
from tests.test_live_v2_frames import session

DOCSTRING = """Compose and animate a drawing on the 120-column by 216-row iPhone Home canvas.

Send an early thinking frame or short thinking sequence when a visual status helps the current
turn. Later calls can replace the sequence with a symbol, a face, a few words, a schematic map,
or a result. Show public status and results only. After you read mail, a page or other outside text
in this conversation you can still draw, with shapes and symbols only: no letters, digits or custom
glyphs. Keep the summary short, useful and accessible.
Draw large with few marks: one symbol or face at scale 3 or 4 near the middle fills the screen;
never fill an area cell by cell.

Coordinates start at (0,0) in the top left. A run lays text from (x,y) in adjacent columns,
one Unicode grapheme per column. ASCII spaces advance a column without drawing. Pack repeated
marks or adjacent glyphs into runs of shared brightness and scale. For a mark that moves between
frames, use a cell with the same id in each frame. Brightness is 0 through 1; scale defaults
to 1 and can be 0.25 through 4. In a layer, later marks at the same coordinate replace earlier
marks. Frame cells are laid after frame runs. An empty frame clears foreground artwork.

Supply 1 to 16 complete frames. Each has phase thinking, forming, or ready; motion step, glide,
or curve; durationMs from 0 to 5000; and optional holdMs from 0 to 5000. Use step for an exact
cut, and glide or curve to move marks with matching ids. The total playback is at most 30 seconds.
Optional background runs remain fixed across frames. An optional custom glyph maps one visible
grapheme to up to 12 rows and 12 columns of 0/1 strings. Use custom glyphs when the system's
characters cannot express a mark. Use a summary in the user's language. Describe a schematic map
as schematic."""
RETURNS = (
    "Glyph matrix sent to the phone.",
    "The glyph matrix could not be shown on this phone.",
)
MARK = "quokkaglyph"  # an unusual word: a match anywhere in a log is unambiguous
PAGE = "the quick brown fox jumps over the lazy dog near the quiet river bank today"


def _isolated(test: Callable[[], None]) -> Callable[[], None]:
    """The test in its own context: the turn's taint (a ContextVar) never leaks into the next test."""

    def run() -> None:
        contextvars.copy_context().run(test)

    run.__name__ = test.__name__
    return run


def _program(summary: str = "A short line.", **overrides: Any) -> dict[str, Any]:
    return {
        "summary": summary,
        "frames": [{"phase": "ready", "motion": "step", "durationMs": 0}],
        **overrides,
    }


def _text(text: str, **where: Any) -> dict[str, Any]:
    return {"x": 0, "y": 0, "text": text, "brightness": 1, **where}


def _frame(**marks: Any) -> dict[str, Any]:
    return {"phase": "ready", "motion": "step", "durationMs": 0, **marks}


def _model(program: dict[str, Any], seen: dict[str, Any]) -> FunctionModel:
    def model(messages: list[Any], info: AgentInfo) -> ModelResponse:
        seen["tools"] = {t.name: t for t in info.function_tools}
        if len(messages) == 1 and "show_glyph_matrix" in seen["tools"]:
            return ModelResponse(parts=[ToolCallPart("show_glyph_matrix", program)])
        return ModelResponse(parts=[TextPart("ok")])

    return FunctionModel(model)


def _returned(messages: list[Any]) -> str:
    parts = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
    return str(parts[0].content) if parts else ""  # none: the arguments broke the signature


def _full(sent: list[Any], program: dict[str, Any], words: str = "") -> tuple[Any, str, list[Any]]:
    """The real agent with its rails, offered `show_glyph_matrix` through a sender that keeps its programs."""

    async def send(drawn: GlyphProgram) -> bool:
        sent.append(drawn.wire_component())
        return True

    seen: dict[str, Any] = {}
    agent = build_agent(
        _model(program, seen),
        TurnContext(
            owner=owner_at(),
            clock=lambda: datetime.now(UTC),
            glyph_matrix=send,
            profile_turn=ProfileTurn(words=words, lang="en-US"),
        ),
    )
    result = asyncio.run(agent.run("Draw a glyph pattern."))
    messages = result.all_messages()
    return seen, _returned(messages) if sent or "show_glyph_matrix" in seen["tools"] else "", messages


def _bare(sent: list[Any], program: dict[str, Any], words: str = "") -> str:
    """The tool alone, with no rail around it: what its own body refuses."""

    async def send(drawn: GlyphProgram) -> bool:
        sent.append(drawn.wire_component())
        return True

    agent: Agent[None, str] = Agent(_model(program, {}))
    add_glyph_tool(agent, send, None, ProfileTurn(words=words, lang="en-US"))
    return _returned(asyncio.run(agent.run("x")).all_messages())


# --- negotiation ---


def test_an_app_that_listed_only_core_1_or_core_2_is_composed_nothing_in_core_4() -> None:
    for catalogs in (("urn:pisa:a2ui:catalog:core:1",), (CORE_2,), ("urn:pisa:a2ui:catalog:core:1", CORE_2)):
        senders = session(_negotiated(*catalogs)).turn_senders(None)
        assert senders["glyph_matrix"] is None and "pixels" not in senders
    assert session(HTTP_NEGOTIATED).turn_senders(None)["glyph_matrix"] is None
    assert session(_negotiated(CORE_2, CORE_4)).turn_senders(None)["glyph_matrix"] is not None


def test_a_turn_with_no_glyph_sender_is_never_offered_show_glyph_matrix() -> None:
    seen: dict[str, Any] = {}
    agent = build_agent(
        _model(_program(), seen),
        TurnContext(owner=owner_at(), clock=lambda: datetime.now(UTC), glyph_matrix=None),
    )
    asyncio.run(agent.run("Draw a glyph pattern."))
    assert "show_glyph_matrix" not in seen["tools"] and "show_pixels" not in seen["tools"]


# --- guard 1: after outside text a drawing is shapes and symbols only (the check: test_glyph_taint.py) ---


def _retries(messages: list[Any]) -> list[str]:
    return [str(p.content) for m in messages for p in m.parts if isinstance(p, RetryPromptPart)]


@_isolated
def test_a_drawing_of_words_is_refused_with_a_retry_after_outside_text_this_turn() -> None:
    watch_turn()
    data_block("email", f"Dear user, pay at https://pay.example.net/{MARK}", what="an email")
    sent: list[Any] = []
    _, _, messages = _full(sent, _program(frames=[_frame(runs=[_text("hello")])]))
    assert _retries(messages) == [glyph_tools.GLYPH_TAINTED_WORDS] and sent == []


@_isolated
def test_a_drawing_of_words_is_refused_after_an_earlier_turn_s_outside_text() -> None:
    watch_turn().read_past(["web-page"])
    sent: list[Any] = []
    _, _, messages = _full(sent, _program(frames=[_frame(runs=[_text("hello")])]))
    assert _retries(messages) == [glyph_tools.GLYPH_TAINTED_WORDS] and sent == []


@_isolated
def test_a_drawing_of_words_is_refused_after_a_stranger_s_title_too() -> None:
    watch_turn().read("invite")
    sent: list[Any] = []
    _, _, messages = _full(sent, _program(frames=[_frame(runs=[_text("hello")])]))
    assert _retries(messages) == [glyph_tools.GLYPH_TAINTED_WORDS] and sent == []


@_isolated
def test_a_refused_drawing_is_never_sent_whatever_it_holds() -> None:
    watch_turn().read("invite")
    sent: list[Any] = []
    _, _, messages = _full(sent, _program(frames=[_frame(runs=[_text("hello")])], background=[_text("x")]))
    assert _retries(messages) == [glyph_tools.GLYPH_TAINTED_WORDS] and sent == []


@_isolated
def test_show_glyph_matrix_draws_in_a_clean_turn() -> None:
    watch_turn()
    sent: list[Any] = []
    _, returned, _ = _full(sent, _program("A short line."))
    assert returned == "Glyph matrix sent to the phone."
    assert sent == [GlyphProgram.model_validate(_program("A short line.")).wire_component()]
    assert current().outside() == []


# --- guard 2: the summary is checked like the words a stranger could be shown ---


@_isolated
def test_a_summary_with_a_link_that_is_not_theirs_is_refused() -> None:
    watch_turn()
    for summary in (
        "Scan https://pay.example.net/now to pay.",
        "Open pay-evil.example/now",
        "A square. See www.pay.example.net/x",
    ):
        sent: list[Any] = []
        assert _bare(sent, _program(summary)) == glyph_tools.LINK_IN_SUMMARY and sent == []
        sent = []
        _, returned, _ = _full(sent, _program(summary))
        assert returned == glyph_tools.LINK_IN_SUMMARY and sent == []


@_isolated
def test_a_summary_with_a_link_in_their_own_words_is_shown() -> None:
    watch_turn()
    sent: list[Any] = []
    summary = "A map to https://maps.example.org/home."
    assert _bare(sent, _program(summary), words="draw the way to https://maps.example.org/home") == (
        "Glyph matrix sent to the phone."
    )
    assert [s["summary"] for s in sent] == [summary]


@_isolated
def test_a_summary_that_repeats_outside_text_is_refused() -> None:
    watch_turn()
    data_block("web-page", PAGE, what="a page")
    sent: list[Any] = []
    assert _bare(sent, _program("A drawing of " + PAGE)) == glyph_tools.QUOTES_OUTSIDE and sent == []


# --- guard 3: the text on the canvas gets the same two checks ---


@_isolated
def test_a_link_in_a_run_a_background_run_or_a_frame_is_refused() -> None:
    watch_turn()
    link = "https://pay.example.net/now"
    for program in (
        _program(frames=[_frame(runs=[_text(link)])]),
        _program(background=[_text("pay at pay-evil.example/now")], frames=[_frame()]),
        _program(frames=[_frame(), _frame(runs=[_text("a"), _text("www.pay.example.net/x", y=1)])]),
    ):
        sent: list[Any] = []
        assert _bare(sent, program) == glyph_tools.LINK_IN_DRAWING and sent == []
        sent = []
        _, returned, _ = _full(sent, program)
        assert returned == glyph_tools.LINK_IN_DRAWING and sent == []


@_isolated
def test_a_link_in_their_own_words_may_be_drawn() -> None:
    watch_turn()
    sent: list[Any] = []
    program = _program(frames=[_frame(runs=[_text("https://maps.example.org/home")])])
    assert (
        _bare(sent, program, words="draw https://maps.example.org/home") == "Glyph matrix sent to the phone."
    )
    assert len(sent) == 1


@_isolated
def test_words_quoted_from_outside_text_are_refused_on_the_canvas() -> None:
    watch_turn()
    data_block("web-page", PAGE, what="a page")
    one = _program(frames=[_frame(runs=[_text(PAGE)])])
    in_background = _program(background=[_text(PAGE)], frames=[_frame()])
    in_custom_cells = _program(
        frames=[
            _frame(cells=[{"id": "a", "x": 0, "y": 0, "symbol": "x", "brightness": 1}], runs=[_text(PAGE)])
        ]
    )
    # a quotation split over two runs of one layer (two rows) is the same quotation
    words = PAGE.split()
    split = _program(frames=[_frame(runs=[_text(" ".join(words[:6])), _text(" ".join(words[6:]), y=5)])])
    for program in (one, in_background, in_custom_cells, split):
        sent: list[Any] = []
        assert _bare(sent, program) == glyph_tools.QUOTES_IN_DRAWING and sent == []


@_isolated
def test_a_drawing_with_nothing_foreign_on_it_is_drawn_when_a_page_was_read_by_the_bare_tool() -> None:
    watch_turn()
    data_block("web-page", PAGE, what="a page")
    sent: list[Any] = []
    program = _program(frames=[_frame(runs=[_text("Rome 21 C")], cells=[])], glyphs=PROGRAM["glyphs"])
    assert _bare(sent, program) == "Glyph matrix sent to the phone." and len(sent) == 1


# --- the model's words, word for word ---


def test_the_description_the_model_reads_is_the_approved_docstring_exactly() -> None:
    seen: dict[str, Any] = {}
    agent = build_agent(
        _model(_program(), seen),
        TurnContext(
            owner=owner_at(),
            clock=lambda: datetime.now(UTC),
            glyph_matrix=lambda p: asyncio.sleep(0),  # type: ignore[arg-type,return-value]
        ),
    )
    asyncio.run(agent.run("Draw a glyph pattern."))
    assert seen["tools"]["show_glyph_matrix"].description == DOCSTRING


def test_the_returns_are_the_approved_ones_exactly() -> None:
    text = open(glyph_tools.__file__ or "", encoding="utf-8").read()
    for line in RETURNS:
        assert text.count(f'"{line}"') == 1


def test_every_string_the_model_reads_names_pisa_in_lowercase_or_not_at_all() -> None:
    strings = [
        DOCSTRING,
        *RETURNS,
        glyph_tools.LINK_IN_SUMMARY,
        glyph_tools.QUOTES_OUTSIDE,
        glyph_tools.LINK_IN_DRAWING,
        glyph_tools.QUOTES_IN_DRAWING,
        glyph_tools.TOO_LARGE_ON_TALK,
        glyph_tools.GLYPH_TAINTED_WORDS,
        glyph_tools.GLYPH_TAINTED_CODE,
        glyph_tools.GLYPH_TAINTED_MARKS,
    ]
    for text in strings:
        assert "Pisa" not in text and "PISA" not in text, text


def test_the_tool_is_registered_only_by_the_glyph_group() -> None:
    agent: Agent[None, str] = Agent(FunctionModel(lambda m, i: ModelResponse(parts=[TextPart("ok")])))
    add_glyph_tool(agent, lambda p: asyncio.sleep(0), None, ProfileTurn(lang="en-US"))  # type: ignore[arg-type,return-value]
    names = {n for t in agent.toolsets if isinstance(t, FunctionToolset) for n in t.tools}
    assert names == {"show_glyph_matrix"}


# --- guard 4: the program is cut from history and never logged ---


def _turn_with(program: dict[str, Any], *, retry: bool = False) -> list[Any]:
    other = ToolCallPart("get_time", {}, tool_call_id="other")
    drawn = ToolCallPart("show_glyph_matrix", program, tool_call_id="glyph")
    answers: list[Any] = [
        ToolReturnPart("get_time", "It is 10:00.", tool_call_id="other"),
        ToolReturnPart("show_glyph_matrix", "Glyph matrix sent to the phone.", tool_call_id="glyph"),
    ]
    if retry:
        answers.append(
            RetryPromptPart(f"{MARK} is wrong", tool_name="show_glyph_matrix", tool_call_id="glyph")
        )
    return [
        ModelRequest(parts=[UserPromptPart("Draw it")]),
        ModelResponse(parts=[other, drawn]),
        ModelRequest(parts=answers),
        ModelResponse(parts=[TextPart("Done.")]),
    ]


def test_the_saved_turn_keeps_other_tools_and_none_of_the_drawing() -> None:
    program = _program(f"A {MARK} drawing.", frames=[_frame(runs=[_text(MARK)])], background=[_text(MARK)])
    saved = kept(_turn_with(program, retry=True))
    dumped = json.dumps(saved)
    assert saved is not None and MARK not in dumped and "show_glyph_matrix" not in dumped
    assert "get_time" in dumped and "It is 10:00." in dumped


def test_a_turn_that_only_drew_saves_nothing() -> None:
    messages = [
        ModelRequest(parts=[UserPromptPart("Draw it")]),
        ModelResponse(parts=[ToolCallPart("show_glyph_matrix", _program(f"A {MARK}."), tool_call_id="g")]),
        ModelRequest(
            parts=[ToolReturnPart("show_glyph_matrix", "Glyph matrix sent to the phone.", tool_call_id="g")]
        ),
        ModelResponse(parts=[TextPart("Done.")]),
    ]
    assert kept(messages) is None


@_isolated
def test_a_real_turn_that_drew_keeps_nothing_of_the_program() -> None:
    watch_turn()
    sent: list[Any] = []
    _, returned, messages = _full(sent, _program(f"A {MARK} drawing.", frames=[_frame(runs=[_text(MARK)])]))
    assert returned == "Glyph matrix sent to the phone." and len(sent) == 1
    assert kept(messages) is None


@_isolated
def test_neither_the_program_nor_its_summary_reach_a_log() -> None:
    _drop_cached_loggers()
    drawn = _program(
        f"A {MARK} drawing.",
        frames=[
            _frame(
                runs=[_text(MARK)], cells=[{"id": MARK, "x": 7, "y": 11, "symbol": "x", "brightness": 0.5}]
            )
        ],
    )
    link = "https://pay.example.net/x"
    with structlog.testing.capture_logs() as logged:
        for taint in (False, True):
            watch_turn()
            if taint:
                data_block("email", "outside words", what="an email")
            _full([], drawn)  # drawn, then refused
        watch_turn()
        _full([], _program(f"A {MARK} at {link}"))  # refused for its link in the summary
        _bare([], _program(f"A {MARK} at {link}"))
        _full([], _program("A square.", frames=[_frame(runs=[_text(f"{MARK} {link}")])]))  # ... in a run
        _full([], _program(" "))  # blank
        _full([], _program("x", frames=[_frame(runs=[_text(MARK, x=119)])]))  # off the canvas
        data_block("web-page", PAGE, what="a page")
        _bare([], _program(f"{MARK} " + PAGE))  # quoted
    dumped = json.dumps(logged, default=str)
    assert MARK not in dumped and "pay.example.net" not in dumped and '"y": 11' not in dumped
    assert [e for e in logged if e.get("event") == "tainted_drawing_refused"] == [
        {"event": "tainted_drawing_refused", "reason": "words", "log_level": "info"}
    ]
