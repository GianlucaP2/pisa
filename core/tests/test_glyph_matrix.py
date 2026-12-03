"""The negotiated GlyphMatrix tool (core:4) and the real wire snapshot it publishes, on the live socket and on
the talk's data channel. core:3 (PixelMatrix, `show_pixels`) is gone: no released app ever listed it."""

import asyncio
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from pisa_conformance.paths import FIXTURES
from pisa_conformance.validate import server_frame_errors
from pydantic import ValidationError
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from pisa.api.live import HelloFrame, negotiate
from pisa.api.runs import HTTP_NEGOTIATED
from pisa.brain.conversation import TurnContext, build_agent
from pisa.brain.glyph_tools import GlyphProgram
from pisa.brain.history import kept
from pisa.domain import protocol_versions
from pisa.domain import tools as tool_registry
from pisa.services import a2ui
from pisa.services.session import Negotiated
from pisa.services.talk import TalkScreen
from pisa.services.talk_turns import TalkTurns, turn_senders
from tests.owner import owner_at
from tests.test_live_talk import _run
from tests.test_live_v2_frames import hello, session
from tests.test_talk_heard_once import ChannelLink

CORE_1 = "urn:pisa:a2ui:catalog:core:1"
CORE_2 = "urn:pisa:a2ui:catalog:core:2"
CORE_4 = "urn:pisa:a2ui:catalog:core:4"
FIXTURE = json.loads((FIXTURES / "events" / "glyph_matrix.json").read_text())
CONTENT = FIXTURE["event"]["content"]
COMPONENT = CONTENT["a2ui_operations"][0]["createSurface"]["components"][0]
PROGRAM = {key: COMPONENT[key] for key in ("summary", "frames", "glyphs", "background")}
CLEAR = {"summary": "Blank glyph display.", "frames": [{"phase": "ready", "motion": "step", "durationMs": 0}]}
CHANNEL_MESSAGE_MAX = 65_536  # RFC 8841's default `max-message-size`, and what pisa's own peer advertises


def _negotiated(*catalogs: str) -> Negotiated:
    picked = negotiate(
        HelloFrame.model_validate(hello(a2ui={"1.0": {"supportedCatalogIds": list(catalogs)}}))
    )
    assert isinstance(picked, Negotiated)
    assert picked.catalogs == list(catalogs)
    return picked


def _call(senders, *programs, voice=False):
    offered = []

    def model(messages, info: AgentInfo) -> ModelResponse:
        offered.extend(t.name for t in info.function_tools)
        if len(messages) == 1 and "show_glyph_matrix" in offered:
            return ModelResponse(
                parts=[
                    ToolCallPart("show_glyph_matrix", program, tool_call_id=f"glyph-{index}")
                    for index, program in enumerate(programs or (PROGRAM,))
                ]
            )
        return ModelResponse(parts=[TextPart("The drawing is ready.")])

    agent = build_agent(
        FunctionModel(model),
        TurnContext(
            owner=owner_at(),
            clock=lambda: datetime.now(UTC),
            voice=voice,
            glyph_matrix=senders.get("glyph_matrix"),
        ),
    )
    result = asyncio.run(agent.run("Draw a glyph pattern."))
    return offered, result.all_messages()


def _returned(messages: list[Any]) -> list[str]:
    return [str(p.content) for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]


def _activity(frames):
    (frame,) = [f for f in frames if f.get("event", {}).get("activityType") == "a2ui-surface"]
    assert server_frame_errors(frame) == []
    event = frame["event"]
    assert event["messageId"].startswith("glyph-matrix:")
    uuid.UUID(event["messageId"].split(":", 1)[1])
    surface = event["content"]["a2ui_operations"][0]["createSurface"]
    assert surface["surfaceId"] == event["messageId"]
    assert surface["catalogId"] == CORE_4
    return frame, surface["components"][0]


# --- core:3 is gone, core:4 replaces it ---


def test_core_4_replaces_core_3_everywhere() -> None:
    assert protocol_versions.A2UI_CATALOG_IDS == [CORE_1, CORE_2, CORE_4]
    assert protocol_versions.A2UI_CATALOG_V4_ID == CORE_4 and a2ui.CATALOG_V4_ID == CORE_4
    assert not hasattr(protocol_versions, "A2UI_CATALOG_V3_ID") and not hasattr(a2ui, "CATALOG_V3_ID")
    assert (
        not hasattr(tool_registry, "SHOW_PIXELS") and tool_registry.SHOW_GLYPH_MATRIX == "show_glyph_matrix"
    )
    assert tool_registry.entry("show_pixels") is None
    assert tool_registry.entry("show_glyph_matrix") is not None
    # an app that lists only the old id is composed nothing in it
    assert "urn:pisa:a2ui:catalog:core:3" not in protocol_versions.A2UI_CATALOG_IDS


# --- the live socket ---


def test_show_glyph_matrix_is_offered_only_on_a_negotiated_core_4_text_run() -> None:
    # an app that listed the withdrawn core:3 is negotiated down to what pisa speaks
    gone = negotiate(
        HelloFrame.model_validate(
            hello(a2ui={"1.0": {"supportedCatalogIds": [CORE_2, "urn:pisa:a2ui:catalog:core:3"]}})
        )
    )
    assert isinstance(gone, Negotiated) and gone.catalogs == [CORE_2]
    for old in (HTTP_NEGOTIATED, _negotiated(CORE_2), gone):
        device = session(old)
        offered, _ = _call(device.turn_senders(None))
        assert "show_glyph_matrix" not in offered and not device.live.kept()

    device = session(_negotiated(CORE_2, CORE_4))
    frames = []
    device.live.attach(lambda line: frames.append(json.loads(line)))
    device.live.start_run(device.thread, "run-text")
    offered, messages = _call(device.turn_senders(None))
    assert "show_glyph_matrix" in offered
    frame, component = _activity(frames)
    assert frame["runId"] == "run-text"
    assert frame["event"]["replace"] is True  # the new program replaces the one displayed
    assert frame["event"]["content"]["pisa"] == CONTENT["pisa"]
    assert component == COMPONENT
    assert kept(messages) is None


def test_the_tool_text_is_the_wire_fixture_byte_for_byte() -> None:
    """What the model's program becomes on the wire is exactly the owner's fixture (the app's contract)."""
    wire = GlyphProgram.model_validate(PROGRAM).wire_component()
    assert wire == COMPONENT
    content = a2ui.glyph_matrix_content(FIXTURE["event"]["messageId"], GlyphProgram.model_validate(PROGRAM))
    assert content == CONTENT


def test_new_program_replaces_the_thinking_program_in_live_order() -> None:
    device = session(_negotiated(CORE_4))
    frames = []
    device.live.attach(lambda line: frames.append(json.loads(line)))
    device.live.start_run(device.thread, "run-text")
    thinking = dict(PROGRAM, frames=PROGRAM["frames"][:1])
    _, messages = _call(device.turn_senders(None), thinking, PROGRAM)
    first, second = [frame for frame in frames if frame["event"]["type"] == "ACTIVITY_SNAPSHOT"]
    first_event, first_root = _activity([first])
    second_event, second_root = _activity([second])
    assert first_root["frames"] == thinking["frames"]
    assert second_root == COMPONENT
    assert first_event["event"]["messageId"] != second_event["event"]["messageId"]
    assert first["seq"] < second["seq"]
    assert kept(messages) is None


# --- the talk's data channel ---


def _talk(device, *programs):
    turns = TalkTurns(None, SimpleNamespace(session=lambda _: device), device.device.id, "en-US")  # type: ignore
    opening = turns.opening("speaker", "", None)
    talk, _, _, _ = _run()
    talk.link = link = ChannelLink()
    talk.screen = TalkScreen(link, opening.kinds, "en-US", glyph_matrix=opening.glyph_matrix)
    link.send({"type": "talk.transcript", "text": "Clear the glyph display.", "final": True})
    offered, messages = _call(turn_senders(device, talk), *programs, voice=True)
    return talk, link, offered, messages


def test_show_glyph_matrix_is_offered_for_a_negotiated_natural_talk() -> None:
    device = session(_negotiated(CORE_4))
    talk, link, offered, _ = _talk(device, CLEAR)
    assert "show_glyph_matrix" in offered
    frame, component = _activity(link.frames)
    assert frame["runId"] == talk.turn_id()
    assert frame["event"]["replace"] is True
    assert component["frames"] == CLEAR["frames"]
    assert not device.live.kept()


def test_a_talk_of_an_app_without_core_4_is_offered_no_drawing() -> None:
    device = session(_negotiated(CORE_2))
    _, link, offered, _ = _talk(device, CLEAR)
    assert "show_glyph_matrix" not in offered
    assert not [f for f in link.frames if f.get("event", {}).get("activityType") == "a2ui-surface"]


def _dense_rows(count: int) -> list[dict[str, Any]]:
    return [{"x": 0, "y": n % 216, "text": "é" * 119 + "Z", "brightness": 1} for n in range(count)]


def _sized(rows: int) -> dict[str, Any]:
    frame = {"phase": "ready", "motion": "step", "durationMs": 0, "runs": _dense_rows(rows)}
    return {"summary": "A dense drawing.", "frames": [frame]}


def _wire_bytes(frame: dict[str, Any]) -> int:
    return len(json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode())


def test_the_talk_channel_s_limit_is_below_the_largest_program_plus_its_envelope() -> None:
    """The finding the cap rests on: the tool allows 256 KiB of program, and the channel carries 64 KiB a
    message (RFC 8841's default, and the value pisa's own peer advertises), so the talk path caps lower."""
    program = _sized(216)
    program["frames"] = program["frames"] * 4
    assert _valid(program)  # a legal program of the tool ...
    assert _wire_bytes(program) > CHANNEL_MESSAGE_MAX  # ... that no channel message could hold
    assert 256 * 1024 > CHANNEL_MESSAGE_MAX


def _valid(program: dict[str, Any]) -> bool:
    try:
        GlyphProgram.model_validate(program)
    except ValidationError:
        return False
    return True


def _with_cells(count: int) -> dict[str, Any]:
    """One dense frame and `count` tracked cells: a program that grows a few dozen bytes a step."""
    program = _sized(216)
    program["frames"][0]["cells"] = [
        {"id": f"c{n}", "x": n % 120, "y": n // 120, "symbol": "x", "brightness": 0.5} for n in range(count)
    ]
    return program


def _sent(link: ChannelLink) -> list[dict[str, Any]]:
    return [f for f in link.frames if f.get("event", {}).get("activityType") == "a2ui-surface"]


def test_a_program_just_under_the_cap_goes_on_the_talk_whole_and_one_step_over_is_refused() -> None:
    from pisa.services.talk import CHANNEL_MESSAGE_MAX as CAP
    from pisa.services.talk import FRAME_ENVELOPE_MAX

    def size(count: int) -> int:
        content = a2ui.glyph_matrix_content("glyph-matrix:x", GlyphProgram.model_validate(_with_cells(count)))
        return len(json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode())

    low, high = 0, 400  # the most cells that still fit (the size only grows with them)
    while high - low > 1:
        middle = (low + high) // 2
        low, high = (middle, high) if size(middle) <= CAP - FRAME_ENVELOPE_MAX else (low, middle)
    fits = low
    assert 0 < fits < 399
    device = session(_negotiated(CORE_4))
    _, link, _, _ = _talk(device, _with_cells(fits))
    (frame,) = _sent(link)  # sent, whole: the cells are all there
    assert (
        len(
            frame["event"]["content"]["a2ui_operations"][0]["createSurface"]["components"][0]["frames"][0][
                "cells"
            ]
        )
        == fits
    )
    assert all(
        _wire_bytes(f) <= CHANNEL_MESSAGE_MAX for f in link.frames
    )  # the real frame, envelope included
    device = session(_negotiated(CORE_4))
    _, link, _, messages = _talk(device, _with_cells(fits + 1))
    assert _sent(link) == [] and [p for m in messages for p in m.parts if p.part_kind == "retry-prompt"]


def test_a_program_the_talk_channel_cannot_carry_is_refused_with_a_retry_never_cut() -> None:
    from pisa.brain.glyph_tools import TOO_LARGE_ON_TALK

    program = _sized(216)
    program["frames"] = program["frames"] * 2  # about 120 KiB: a legal program, two channel messages long
    assert _valid(program)
    device = session(_negotiated(CORE_4))
    _, link, offered, messages = _talk(device, program)
    assert "show_glyph_matrix" in offered and _sent(link) == []
    retries = [p for m in messages for p in m.parts if p.part_kind == "retry-prompt"]
    assert [str(p.content) for p in retries] == [TOO_LARGE_ON_TALK]
    assert "too large" in TOO_LARGE_ON_TALK and "Simplify" in TOO_LARGE_ON_TALK
    assert kept(messages) is None  # the retry is cut from history like the call


def test_the_same_large_program_goes_whole_over_the_live_socket() -> None:
    """The socket has no 64 KiB message limit: a program near the tool's 256 KiB goes as it is, uncut."""
    device = session(_negotiated(CORE_4))
    frames: list[dict[str, Any]] = []
    device.live.attach(lambda line: frames.append(json.loads(line)))
    device.live.start_run(device.thread, "run-text")
    program = _sized(216)
    program["frames"] = program["frames"] * 4
    assert _valid(program)
    _call(device.turn_senders(None), program)
    (frame,) = [f for f in frames if f.get("event", {}).get("activityType") == "a2ui-surface"]
    component = frame["event"]["content"]["a2ui_operations"][0]["createSurface"]["components"][0]
    assert component["frames"] == program["frames"]  # (the schema check of a frame this size is slow)
    assert _wire_bytes(frame) > CHANNEL_MESSAGE_MAX


# --- invalid data is refused before anything is emitted ---


def ready(**marks):
    return {"phase": "ready", "motion": "step", "durationMs": 0, **marks}


def run(**overrides):
    return {"x": 0, "y": 0, "text": "a", "brightness": 1, **overrides}


def cell(**overrides):
    return {"id": "mark", "x": 0, "y": 0, "symbol": "a", "brightness": 1, **overrides}


@pytest.mark.parametrize(
    "invalid",
    [
        {"frames": [ready(runs=[run(x=119, text="aa")])]},
        {"frames": [ready(runs=[run(x=True)])]},
        {"frames": [ready(runs=[run(y=216)])]},
        {"frames": [ready(runs=[run(brightness=2)])]},
        {"frames": [ready(runs=[run(text="A\n")])]},
        {"frames": [ready(cells=[cell(symbol="ab")])]},
        {"frames": [ready(cells=[cell(), cell(x=119)])]},
        {"frames": [ready(cells=[cell(id="é"), cell(id="é", x=1)])]},
        {"frames": [ready(durationMs=5000, holdMs=5000)] * 4},
        {"frames": [ready()] * 17},
        {"glyphs": [{"symbol": "●", "bitmap": ["10", "1"]}]},
        {"glyphs": [{"symbol": "●", "bitmap": ["1"]}] * 2},
        {"summary": "    "},
        {"summary": "x" * 241},
    ],
)
def test_show_glyph_matrix_refuses_invalid_data_before_emitting(invalid) -> None:
    device = session(_negotiated(CORE_4))
    device.live.attach(lambda _: None)
    device.live.start_run(device.thread, "run-text")
    offered, messages = _call(device.turn_senders(None), dict(PROGRAM, **invalid))
    assert "show_glyph_matrix" in offered
    assert not any(frame["event"]["type"] == "ACTIVITY_SNAPSHOT" for frame in device.live.kept())
    assert kept(messages) is None


def test_a_dense_frame_can_address_every_slot_and_respects_the_wire_budget() -> None:
    rows = [run(y=y, text="é" * 119 + "Z") for y in range(216)]
    full = ready(runs=rows, cells=[cell(x=119, y=215, symbol="👩🏽‍💻")])
    assert GlyphProgram.model_validate(dict(PROGRAM, frames=[full])).wire_component()["frames"] == [full]
    with pytest.raises(ValidationError, match="256 KiB"):
        GlyphProgram.model_validate(dict(PROGRAM, frames=[full] * 8))
