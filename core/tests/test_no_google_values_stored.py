"""D-183 (E1's values item): a reply (and the spoken text that replaces it) keeps no value this turn's Google
results carried: the address, phone, rating, review count, opening and closing times become the fact mark
(⟦fact⟧). Read back (`turns`) the mark is "(on the card)" / "(nella scheda)". A value that no Google result of
the turn carried stays as written.

Synthetic data only (tests/research_world.py)."""

import uuid
from typing import Any

import pytest
from pydantic_ai.messages import (
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)

from pisa.services import conversation_history
from tests import test_research_eval as research_eval
from tests.places_env import PlaceEnv, run_places
from tests.research_world import PLACES, ResearchWorld, ids
from tests.test_research_eval import NOW, research

PONTE = "Osteria sul Ponte"
ADDRESS = "Alzaia del Canale Finto 8, 20144 Milano MI, Italia"
PHONE = "+39 02 0000 1234"
RESTATED = (
    f"{PONTE}, 4.5 stelle (4,5 su 5, 820 recensioni), aperto fino alle 23:00 e dalle 12 alle 23. "
    f"{ADDRESS}, tel. {PHONE}."
)
GOOGLE_VALUES = ("4.5", "4,5", "820", "23:00", ADDRESS, PHONE, PONTE)
STEPS: list[Any] = [
    ("map_search", {"query": "terrazza naviglio", "provider": "google"}),
    ("place_details", lambda returns: {"place": ids(returns[0][1])[0]}),
]


@pytest.fixture(autouse=True)
def _phone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(PLACES[0], "internationalPhoneNumber", PHONE)


def _contents(db: Any) -> list[tuple[uuid.UUID, str]]:
    return [
        (r[0], r[1])
        for r in db.execute(
            "SELECT conversation_id, content FROM messages WHERE role = 'assistant' ORDER BY id"
        ).fetchall()
    ]


def _none_of(content: str) -> None:
    for value in GOOGLE_VALUES:
        assert value not in content, value


def test_the_stored_reply_keeps_none_of_googles_values(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    turn = research(db, secrets_key, "Un ristorante con terrazza?", STEPS, RESTATED)
    assert "Phone: " + PHONE in turn.result("place_details")  # the turn's Google result carried it
    [(_, content)] = _contents(db)
    _none_of(content)
    assert conversation_history.FACT_MARK in content


def test_the_spoken_text_keeps_none_of_googles_values_either(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    replaced: list[bool] = []

    async def speak(service: Any) -> None:
        async with service._pool.connection() as conn:
            [device] = await (await conn.execute("SELECT device_id FROM conversations")).fetchone()
        replaced.append(await service.spoken(device, "t", RESTATED))

    research(db, secrets_key, "Un ristorante con terrazza?", STEPS, "Ecco.", voice=True, then=speak)
    assert replaced == [True]
    [(_, content)] = _contents(db)
    _none_of(content)
    assert conversation_history.FACT_MARK in content


def test_the_same_numbers_with_no_google_result_in_the_turn_are_stored_as_written(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    text = "Il locale di tuo cugino: 4.5 stelle, aperto fino alle 23:00, tel. +39 02 0000 1234."
    research(db, secrets_key, "Quanto è bello?", [], text)
    [(_, content)] = _contents(db)
    assert content == text


def test_a_value_is_matched_as_a_whole_token(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    text = f"{PONTE}: 14.55 e 4.5, 1820 e 820, 23 €, 123:00."
    research(db, secrets_key, "Un ristorante con terrazza?", STEPS, text)
    [(_, content)] = _contents(db)
    assert "14.55" in content and "1820" in content and "123:00" in content and "23 €" in content
    assert "4.5" not in content.replace("14.55", "") and " 820" not in content


def test_history_reads_the_fact_marks_as_the_card(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    turn = research(
        db, secrets_key, "Un ristorante con terrazza?", STEPS, "Ecco: 4.5 stelle, fino alle 23:00."
    )
    [(conversation, _)] = _contents(db)
    assert turn.device is not None
    device = turn.device

    async def read(env: PlaceEnv) -> list[dict[str, Any]]:
        async with env.pool.connection() as conn:
            page = await conversation_history.turns(conn, device, conversation, 50, None, places=env.places)
        assert page is not None
        return page[0]

    messages = run_places(db, secrets_key, ResearchWorld(), NOW, read, keys=("google",))
    text = messages[-1]["text"]
    assert "⟦" not in text and "4.5" not in text
    assert text.count("(nella scheda)") + text.count("(on the card)") == 2
    db.execute("UPDATE messages SET lang = 'it-IT'")
    messages = run_places(db, secrets_key, ResearchWorld(), NOW, read, keys=("google",))
    assert messages[-1]["text"] == "Ecco: (nella scheda) stelle, fino alle (nella scheda)."


def _model_text(db: Any) -> list[str]:
    """The text parts of the model messages the turn's later rows stored (the saved synthetic ones)."""
    stored = db.execute(
        "SELECT model_messages::text FROM messages WHERE role = 'assistant' AND model_messages IS NOT NULL "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return [stored[0]]


def _synthetic(pid: str | None) -> list[Any]:
    """A turn's kept model messages: the model says its words, then reads place_details (Google's result, if
    `pid` is a place of the turn's)."""
    detail = (
        "Name: Osteria sul Ponte\nRating: 4.5 from 820 reviews\nHours: open now. Week: day 1 12:00-23:00.\n"
    )
    out: list[Any] = [
        ModelResponse(
            parts=[
                TextPart("Ha 4.5 stelle, fino alle 23:00."),
                ToolCallPart("place_details", {"place": pid}, "c1"),
            ]
        ),
        ModelRequest(parts=[ToolReturnPart("place_details", detail + f"Place id: {pid}", "c1")]),
    ]
    return ModelMessagesTypeAdapter.dump_python(out, mode="json")


def _save_model(db: Any, secrets_key: str, *, google: bool) -> str:
    async def save(service: Any) -> None:
        async with service._pool.connection() as conn:
            [(conversation,)] = await (await conn.execute("SELECT id FROM conversations")).fetchall()
            [(pid,)] = await (
                await conn.execute("SELECT id::text FROM places WHERE google_place_id IS NOT NULL LIMIT 1")
            ).fetchall()
        model = _synthetic(pid if google else str(uuid.uuid4()))
        await service._save_reply(conversation, "Ecco.", "it-IT", model=model, named={})

    research(db, secrets_key, "Un ristorante con terrazza?", STEPS[:1], "Ecco.", then=save)
    return _model_text(db)[0]


def test_the_stored_model_messages_keep_none_of_googles_values(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    stored = _save_model(db, secrets_key, google=True)
    assert "Ha " in stored and "stelle" in stored  # the model's own text part is there
    assert "4.5 stelle" not in stored and "fino alle 23:00" not in stored


def test_model_text_with_the_same_numbers_and_no_google_result_is_stored_as_written(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    assert "Ha 4.5 stelle, fino alle 23:00." in _save_model(db, secrets_key, google=False)


def test_a_later_turns_model_reads_the_fact_marks_as_the_card(db, secrets_key, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    seen: list[str] = []
    script = research_eval.script

    def watched(*args: Any) -> Any:
        model = script(*args)

        async def reply(messages, info):  # type: ignore[no-untyped-def]
            seen.append(ModelMessagesTypeAdapter.dump_json(messages).decode())
            async for out in model(messages, info):
                yield out

        return reply

    turn = research(
        db, secrets_key, "Un ristorante con terrazza?", STEPS, "Ecco: 4.5 stelle, fino alle 23:00."
    )
    assert conversation_history.FACT_MARK in _contents(db)[0][1]  # kept as the mark
    monkeypatch.setattr(research_eval, "script", watched)
    research(db, secrets_key, "E domani?", [], "Ok.", device=turn.device)
    assert seen and "(on the card)" in seen[-1]
    assert "⟦fact⟧" not in seen[-1] and "\\u27e6fact\\u27e7" not in seen[-1]
