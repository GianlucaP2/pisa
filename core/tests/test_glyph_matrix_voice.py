"""A voice talk draws on the home canvas (D-176 section 5): the phone's live session negotiated core:4, the
talk opens with a drawing screen, and the brain's voice turn (`respond(voice=True)`, what `ask_brain` runs) is
offered `show_glyph_matrix`; its drawing reaches the talk's data channel as a surface."""

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import psycopg
import structlog

from pisa.services.talk import TalkScreen
from pisa.services.talk_turns import TalkTurns, turn_senders
from tests.assistant_env import conversation
from tests.conftest import FakeModels, _drop_cached_loggers, dsn, pair, seed_catalog  # pyright: ignore[reportPrivateUsage]
from tests.owner import owner_at
from tests.places_env import place_env
from tests.places_fake import FakePlaces
from tests.test_glyph_matrix import CORE_2, CORE_4, PROGRAM, _negotiated
from tests.test_live_talk import _run
from tests.test_live_v2_frames import session
from tests.test_place_tools import _clock, calls_tool
from tests.test_places import research_model
from tests.test_talk_heard_once import ChannelLink


def _voice_turn(
    db: psycopg.Connection,
    secrets_key: str,
    device: Any,
    opened_with: Any = None,
    model: Any = None,
    said: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """A voice talk on `device`'s live session: the talk opens (`opening`), the voice turn runs the real
    conversation service with the talk's senders. (the talk's frames, the tool names the model was offered)"""
    device_id = uuid.UUID(pair(db)[0])
    if db.execute("SELECT count(*) FROM model_catalog").fetchone() == (0,):
        seed_catalog(
            db,
            [
                {"ref": f"openai:{m}", "input": 1.0, "output": 2.0}
                for m in ("research-model", "summary-model")
            ],
        )
    db.execute("UPDATE model_slots SET model_ref = 'openai:research-model' WHERE id = 'places.research'")
    models = FakeModels()
    drawing = calls_tool("show_glyph_matrix", PROGRAM)
    offered: list[str] = []

    def fake(messages: Any, info: Any) -> Any:
        offered.extend(t.name for t in info.function_tools)
        return drawing(messages, info)

    models.default = model or fake
    models.replies["research-model"] = research_model({}).default
    turns = TalkTurns(None, SimpleNamespace(session=lambda _: device), device.device.id, "en-US")  # type: ignore
    opening = turns.opening("speaker", "", None)
    talk, _, _, _ = _run()
    talk.link = link = ChannelLink()
    talk.screen = TalkScreen(link, opening.kinds, "en-US", glyph_matrix=opening.glyph_matrix)
    senders = turn_senders(opened_with if opened_with is not None else device, talk)

    async def go() -> None:
        async with place_env(dsn(db), secrets_key, FakePlaces(), _clock(), models) as env:
            service = conversation(
                env.pool, env.places._gateway, owner=owner_at(), clock=env.clock, places=env.assistant
            )

            async def emit(delta: str, final: bool) -> None:
                pass

            reply = await service.respond(
                device_id, "Draw me a quiet cafe", "en-US", emit, trace_id="t", voice=True, **senders
            )
            if said is not None:
                said.append(reply.strip())

    with structlog.testing.capture_logs():
        _drop_cached_loggers()
        asyncio.run(go())
    return link.frames, offered


def _surfaces(frames: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [f for f in frames if f.get("event", {}).get("activityType") == "a2ui-surface"]


def test_a_voice_turn_of_a_core_4_talk_is_offered_the_drawing_and_draws_on_the_talk_channel(db, secrets_key):  # type: ignore[no-untyped-def]
    frames, offered = _voice_turn(db, secrets_key, session(_negotiated(CORE_2, CORE_4)))
    assert "show_glyph_matrix" in offered  # not deferred behind search_tools on the voice path
    (frame,) = _surfaces(frames)
    assert frame["event"]["messageId"].startswith("glyph-matrix:")
    assert frame["event"]["content"]["a2ui_operations"][0]["createSurface"]["components"][0]["summary"]


def test_a_voice_turn_of_a_talk_without_core_4_is_offered_no_drawing(db, secrets_key):  # type: ignore[no-untyped-def]
    frames, offered = _voice_turn(db, secrets_key, session(_negotiated(CORE_2)))
    assert "show_glyph_matrix" not in offered
    assert _surfaces(frames) == []


def test_a_phone_that_gets_core_4_mid_talk_draws_on_the_next_turn_and_never_loses_it() -> None:
    """The talk's screen is built at the talk's start; each turn re-reads the live session's catalogs and
    only ever turns the drawing on (a reconnect without core:4 never takes it away mid-talk)."""
    before = session(_negotiated(CORE_2))
    after = session(_negotiated(CORE_2, CORE_4))
    talk, _, _, _ = _run()
    talk.link = ChannelLink()
    talk.screen = TalkScreen(talk.link, frozenset(), "en-US", glyph_matrix=False)  # opened without core:4
    assert turn_senders(before, talk)["glyph_matrix"] is None
    assert turn_senders(after, talk)["glyph_matrix"] is not None  # the next turn draws
    assert talk.screen.glyph_matrix is True
    assert turn_senders(before, talk)["glyph_matrix"] is not None  # never True to False mid-talk
    assert turn_senders(None, talk)["glyph_matrix"] is not None


def test_a_voice_turn_of_a_tainted_talk_that_keeps_redrawing_a_cell_filled_square_ends_in_words(
    db, secrets_key, monkeypatch
):  # type: ignore[no-untyped-def]
    """The voice path is the same `respond` (`TalkTurns.think`), so row 5's backstop holds on it: a talk that
    read mail and whose model ends in a model error after a refused cell-filled drawing answers with the fixed
    line (what pisa's voice says), never a provider error, and nothing is drawn."""
    from pisa.brain import history
    from pisa.services.conversation import NO_DRAWING_HERE
    from tests.test_glyph_matrix_turn import _then_fails

    monkeypatch.setattr(history, "outside_kinds", lambda past, foreign: ["email"])
    said: list[str] = []
    frames, _ = _voice_turn(
        db, secrets_key, session(_negotiated(CORE_2, CORE_4)), model=_then_fails(True), said=said
    )
    assert said == [NO_DRAWING_HERE["en-US"]] and _surfaces(frames) == []
