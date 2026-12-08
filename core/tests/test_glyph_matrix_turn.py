"""A whole conversation turn that draws: the program reaches the phone's sender and nowhere else. The turn's
logs and every table of the database hold none of its words (the frame stays on the phone: no server copy),
and the turn's own record of its tool calls drops the arguments."""

import asyncio
import json
import uuid
from typing import Any

import psycopg
import structlog
from psycopg import sql
from pydantic_ai.messages import RetryPromptPart, ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall

from pisa.brain.glyph_tools import GlyphProgram
from tests.assistant_env import conversation
from tests.conftest import FakeModels, _drop_cached_loggers, dsn, pair, seed_catalog  # pyright: ignore[reportPrivateUsage]
from tests.owner import owner_at
from tests.places_env import place_env
from tests.places_fake import FakePlaces
from tests.test_place_tools import _clock, calls_tool
from tests.test_places import research_model

MARK = "quokkaglyph"


def _draw(
    db: psycopg.Connection,
    secrets_key: str,
    args: dict[str, Any],
    *,
    model: Any = None,
    lang: str = "en-US",
) -> tuple[str, list[dict[str, Any]], Any]:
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
    models.default = model or calls_tool("show_glyph_matrix", args)
    models.replies["research-model"] = research_model({}).default
    drawn: list[dict[str, Any]] = []

    async def go() -> str:
        async with place_env(dsn(db), secrets_key, FakePlaces(), _clock(), models) as env:
            service = conversation(
                env.pool, env.places._gateway, owner=owner_at(), clock=env.clock, places=env.assistant
            )

            async def emit(delta: str, final: bool) -> None:
                pass

            async def glyph_matrix(program: GlyphProgram) -> bool:
                drawn.append(program.wire_component())
                return True

            return await service.respond(
                device_id, "Draw me a quiet cafe", lang, emit, trace_id="t", glyph_matrix=glyph_matrix
            )

    with structlog.testing.capture_logs() as logged:
        _drop_cached_loggers()
        said = asyncio.run(go())
    return said, drawn, logged


def _everywhere(db: psycopg.Connection) -> list[str]:
    """Every table's rows that hold MARK, as `table`."""
    found = []
    for (table,) in db.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'").fetchall():
        query = sql.SQL("SELECT count(*) FROM {} t WHERE t::text LIKE %s").format(sql.Identifier(table))
        if db.execute(query, (f"%{MARK}%",)).fetchone() != (0,):
            found.append(table)
    return found


def test_a_turn_that_draws_keeps_the_program_on_the_phone_only(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    program = {
        "summary": f"A {MARK} cafe.",
        "frames": [
            {
                "phase": "ready",
                "motion": "step",
                "durationMs": 0,
                "runs": [{"x": 0, "y": 0, "text": MARK, "brightness": 1}],
                "cells": [{"id": f"{MARK}-id", "x": 3, "y": 4, "symbol": "x", "brightness": 0.5}],
            }
        ],
        "background": [{"x": 0, "y": 9, "text": MARK, "brightness": 0.1}],
    }
    _, drawn, logged = _draw(db, secrets_key, program)
    assert len(drawn) == 1 and drawn[0]["summary"] == program["summary"]  # it did reach the phone's sender
    assert MARK not in json.dumps(logged, default=str)  # no log line, at any level, carries it
    assert _everywhere(db) == []  # no table keeps it: not the history, not a trace


# --- a drawing refused after outside text never ends the turn as a provider error ---

SQUARE = {  # a square filled cell by cell: far past the 12 marks a turn that read mail may draw
    "summary": "A big square.",
    "frames": [
        {
            "phase": "ready",
            "motion": "step",
            "durationMs": 0,
            "runs": [{"x": 40, "y": 60 + n, "text": "■" * 20, "brightness": 1} for n in range(20)],
        }
    ],
}


def _then_fails(draws: bool, outage: bool = False) -> Any:
    """A model that (when `draws`) asks for the square once, then ends in a model error (`outage`: the
    provider's own, a `ModelAPIError`, not the model's behaviour)."""
    from pydantic_ai.exceptions import ModelAPIError, UnexpectedModelBehavior

    async def reply(messages, info):  # type: ignore[no-untyped-def]
        returns = [p for m in messages for p in m.parts if isinstance(p, (ToolReturnPart, RetryPromptPart))]
        if draws and not returns:
            yield {0: DeltaToolCall(name="show_glyph_matrix", json_args=json.dumps(SQUARE))}
            return
        if outage:
            raise ModelAPIError("research-model", "provider down")
        raise UnexpectedModelBehavior("Tool 'show_glyph_matrix' exceeded max retries count of 1")
        yield  # pragma: no cover

    return reply


def test_an_error_after_a_refused_drawing_answers_with_the_fixed_line(db, secrets_key, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pisa.brain import history
    from pisa.services.conversation import NO_DRAWING_HERE

    # a conversation that read mail: its history holds outside text
    monkeypatch.setattr(history, "outside_kinds", lambda past, foreign: ["email"])
    for lang in ("en-US", "it-IT"):
        said, drawn, _ = _draw(db, secrets_key, SQUARE, model=_then_fails(True), lang=lang)
        assert said.strip() == NO_DRAWING_HERE[lang] and drawn == []
    assert NO_DRAWING_HERE["en-US"] == (
        "I can't draw here, because this conversation read outside text such as a mail. "
        "Start a new conversation and ask me again."
    )
    assert NO_DRAWING_HERE["it-IT"].startswith("Qui non posso disegnare, perché questa conversazione")


def test_a_provider_outage_after_a_refused_drawing_is_a_provider_error_not_the_fixed_line(
    db, secrets_key, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    import pytest

    from pisa.brain import history
    from pisa.domain.errors import PisaError

    monkeypatch.setattr(history, "outside_kinds", lambda past, foreign: ["email"])
    with pytest.raises(PisaError) as caught:
        _draw(db, secrets_key, SQUARE, model=_then_fails(True, outage=True))
    assert caught.value.code == "provider_error"


def test_a_model_error_with_no_refused_drawing_before_it_is_a_provider_error_as_ever(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    import pytest

    from pisa.domain.errors import PisaError

    with pytest.raises(PisaError) as caught:
        _draw(db, secrets_key, SQUARE, model=_then_fails(False))
    assert caught.value.code == "provider_error"
