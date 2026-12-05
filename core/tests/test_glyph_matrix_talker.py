"""A voice talk with a scripted realtime talker: on "draw a square" the talker only calls ask_brain (it says
no content itself); pisa's brain turn calls show_glyph_matrix with one square at scale 4 and the drawing
reaches the talk's data channel. The talker is told, in its rules and in the ask_brain description it is
sent, that drawing and showing something on the screen go to ask_brain."""

import asyncio
import uuid
from types import SimpleNamespace

import structlog

from pisa.connectors import talker_gemini, talker_xai
from pisa.domain.whisper import Kind, talker_rules
from pisa.ports.talker import AskBrain, OwnerSpeaking, OwnerWords, ask_brain_description
from pisa.services.talk import TalkScreen, Thought
from pisa.services.talk_turns import TalkTurns, turn_senders
from tests.assistant_env import conversation
from tests.conftest import FakeModels, _drop_cached_loggers, dsn, pair, seed_catalog  # pyright: ignore[reportPrivateUsage]
from tests.owner import owner_at
from tests.places_env import place_env
from tests.places_fake import FakePlaces
from tests.test_glyph_matrix import CORE_2, CORE_4, _negotiated
from tests.test_live_talk import CFG, _run, _until
from tests.test_live_v2_frames import session
from tests.test_place_tools import _clock, calls_tool
from tests.test_places import research_model

CLAUSE = "drawing or showing something on their screen included, call ask_brain"
SQUARE = {
    "summary": "A square.",
    "frames": [
        {
            "phase": "ready",
            "motion": "step",
            "durationMs": 0,
            "cells": [{"id": "sq", "x": 60, "y": 108, "symbol": "■", "brightness": 1, "scale": 4}],
        }
    ],
}


def test_the_talker_is_told_to_ask_the_brain_for_a_drawing() -> None:
    for lang in ("en-US", "it-IT"):
        assert " ".join(talker_rules(lang).split()).count(CLAUSE) == 1
    description = ask_brain_description("a whisper")
    assert "send, draw or show something on their screen)" in description
    assert description.startswith("Ask pisa's brain:") and "Pisa" not in description
    update = talker_xai.session_update(CFG)["session"]
    assert update["tools"][0]["description"] == ask_brain_description("a whisper")
    config = talker_gemini.connect_config(CFG)
    (decl,) = config.tools[0].function_declarations  # type: ignore[index, union-attr, misc]
    assert decl.description == ask_brain_description("this call's response")


def test_a_scripted_talker_hands_a_drawing_to_the_brain_and_the_square_reaches_the_channel(
    db, secrets_key
) -> None:  # type: ignore[no-untyped-def]
    device = session(_negotiated(CORE_2, CORE_4))
    device_id = uuid.UUID(pair(db)[0])
    seed_catalog(db, [{"ref": f"openai:{m}", "input": 1.0, "output": 2.0} for m in ("research-model", "x")])
    db.execute("UPDATE model_slots SET model_ref = 'openai:research-model' WHERE id = 'places.research'")
    models = FakeModels()
    models.default = calls_tool("show_glyph_matrix", SQUARE)
    models.replies["research-model"] = research_model({}).default
    turns = TalkTurns(None, SimpleNamespace(session=lambda _: device), device.device.id, "en-US")  # type: ignore
    opening = turns.opening("speaker", "", None)
    run, fake, link, _ = _run()
    run.screen = TalkScreen(link, opening.kinds, "en-US", glyph_matrix=opening.glyph_matrix)  # type: ignore[arg-type]
    asked: list[str] = []

    async def go() -> None:
        async with place_env(dsn(db), secrets_key, FakePlaces(), _clock(), models) as env:
            service = conversation(
                env.pool, env.places._gateway, owner=owner_at(), clock=env.clock, places=env.assistant
            )

            async def think(words: str, trace: str, yes_by_code: bool, origin: str = "words") -> Thought:
                asked.append(words)

                async def emit(delta: str, final: bool) -> None:
                    pass

                senders = turn_senders(device, run)
                await service.respond(device_id, words, "en-US", emit, trace_id=trace, voice=True, **senders)
                return Thought("Fatto.", Kind.SAY)

            run.hooks = run.hooks.__class__(**{**run.hooks.__dict__, "think": think})
            task = asyncio.create_task(run.run())
            fake.queue.put_nowait(OwnerSpeaking(True))
            fake.queue.put_nowait(OwnerSpeaking(False))
            fake.queue.put_nowait(AskBrain("c1", "draw a square"))  # the talker's whole part: it asks
            fake.queue.put_nowait(OwnerWords("draw a square", final=True))
            await _until(lambda: fake.answers)
            link.messages.put_nowait({"type": "talk.end"})
            await task

    with structlog.testing.capture_logs():
        _drop_cached_loggers()
        asyncio.run(go())
    assert asked == ["draw a square"]  # the user's own words reach the brain
    assert [s for s in link.sent if s["type"] == "talk.transcript" and s.get("who") == "pisa"] == []
    (surface,) = [m for m in link.sent if m["type"] == "talk.surface"]
    assert surface["surface_id"].startswith("glyph-matrix:") and surface["replace"] is True
    cell = surface["content"]["a2ui_operations"][0]["createSurface"]["components"][0]["frames"][0]["cells"][0]
    assert cell["symbol"] == "■" and cell["scale"] == 4
