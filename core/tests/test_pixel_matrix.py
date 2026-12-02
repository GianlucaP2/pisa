"""The negotiated PixelMatrix tool and the real wire snapshot it publishes."""

import asyncio
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from pisa_conformance.paths import FIXTURES
from pisa_conformance.validate import server_frame_errors
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from pisa.api.live import HelloFrame, negotiate
from pisa.api.runs import HTTP_NEGOTIATED
from pisa.brain.conversation import TurnContext, build_agent
from pisa.brain.history import kept
from pisa.services.session import Negotiated
from pisa.services.talk import TalkScreen
from pisa.services.talk_turns import TalkTurns, turn_senders
from tests.owner import owner_at
from tests.test_live_talk import _run
from tests.test_live_v2_frames import hello, session
from tests.test_talk_heard_once import ChannelLink

CORE_2 = "urn:pisa:a2ui:catalog:core:2"
CORE_3 = "urn:pisa:a2ui:catalog:core:3"
FIXTURE = json.loads((FIXTURES / "events" / "pixel_matrix.json").read_text())
CONTENT = FIXTURE["event"]["content"]
COMPONENT = CONTENT["a2ui_operations"][0]["createSurface"]["components"][0]
RUNS = COMPONENT["runs"]
SUMMARY = COMPONENT["summary"]


def _negotiated(*catalogs: str) -> Negotiated:
    picked = negotiate(
        HelloFrame.model_validate(hello(a2ui={"1.0": {"supportedCatalogIds": list(catalogs)}}))
    )
    assert isinstance(picked, Negotiated)
    assert picked.catalogs == list(catalogs)
    return picked


def _call(senders, *, runs=RUNS, summary=SUMMARY, voice=False):
    offered = []

    def model(messages, info: AgentInfo) -> ModelResponse:
        offered.extend(t.name for t in info.function_tools)
        if len(messages) == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart("show_pixels", {"summary": summary, "runs": runs})
                    if "show_pixels" in offered
                    else TextPart("No pixel display available.")
                ]
            )
        return ModelResponse(parts=[TextPart("The drawing is ready.")])

    agent = build_agent(
        FunctionModel(model),
        TurnContext(
            owner=owner_at(), clock=lambda: datetime.now(UTC), pixels=senders.get("pixels"), voice=voice
        ),
    )
    result = asyncio.run(agent.run("Draw a pixel pattern."))
    return offered, result.all_messages()


def _activity(frames):
    (frame,) = [f for f in frames if f.get("event", {}).get("activityType") == "a2ui-surface"]
    assert server_frame_errors(frame) == []
    event = frame["event"]
    assert event["messageId"].startswith("pixel-matrix:")
    uuid.UUID(event["messageId"].split(":", 1)[1])
    surface = event["content"]["a2ui_operations"][0]["createSurface"]
    assert surface["surfaceId"] == event["messageId"]
    assert surface["catalogId"] == CORE_3
    return frame, surface["components"][0]


def test_show_pixels_is_offered_only_on_a_negotiated_core_3_text_run() -> None:
    for old in (HTTP_NEGOTIATED, _negotiated(CORE_2)):
        device = session(old)
        offered, _ = _call(device.turn_senders(None))
        assert "show_pixels" not in offered and not device.live.kept()

    device = session(_negotiated(CORE_2, CORE_3))
    frames = []
    device.live.attach(lambda line: frames.append(json.loads(line)))
    device.live.start_run(device.thread, "run-text")
    offered, messages = _call(device.turn_senders(None))
    assert "show_pixels" in offered
    frame, component = _activity(frames)
    assert frame["runId"] == "run-text"
    assert frame["event"]["content"]["pisa"] == CONTENT["pisa"]
    assert component == COMPONENT
    assert kept(messages) is None


def test_show_pixels_is_offered_for_a_negotiated_natural_talk() -> None:
    device = session(_negotiated(CORE_3))
    turns = TalkTurns(None, SimpleNamespace(session=lambda _: device), device.device.id, "en-US")  # type: ignore
    opening = turns.opening("speaker", "", None)
    talk, _, _, _ = _run()
    talk.link = link = ChannelLink()
    talk.screen = TalkScreen(link, opening.kinds, "en-US", pixel_matrix=opening.pixel_matrix)
    link.send({"type": "talk.transcript", "text": "Clear the pixel display.", "final": True})
    offered, _ = _call(turn_senders(device, talk), runs=[], summary="Blank pixel display.", voice=True)
    assert "show_pixels" in offered
    frame, component = _activity(link.frames)
    assert frame["runId"] == talk.turn_id()
    assert component["runs"] == []
    assert not device.live.kept()


@pytest.mark.parametrize(
    ("summary", "runs"),
    [
        ("Draw a line.", [{"x": 75, "y": 0, "length": 2, "brightness": 1}]),
        ("Draw a line.", [{"x": True, "y": 0, "length": 2, "brightness": 1}]),
        ("Draw a line.", [{"x": 0, "y": 140, "length": 1, "brightness": 1}]),
        ("Draw a line.", [{"x": 0, "y": 0, "length": 1, "brightness": 4}]),
        ("Draw a line.", RUNS[:1] * 257),
        ("    ", RUNS),
        ("x" * 241, RUNS),
    ],
)
def test_show_pixels_refuses_invalid_data_before_emitting(summary, runs) -> None:
    device = session(_negotiated(CORE_3))
    device.live.attach(lambda _: None)
    offered, messages = _call(device.turn_senders(None), runs=runs, summary=summary)
    assert "show_pixels" in offered
    assert not device.live.kept()
    assert kept(messages) is None
