"""Ticketmaster's content is for the session only: what a turn keeps (its model messages, its reply) holds an
event's id, never its name, venue or price. A `find_events` result is kept as its events' ids; pisa's words
naming one keep its event mark, named again from a fresh read, or the fixed word when it is gone.

Synthetic data only."""

import asyncio
import json
from typing import Any

import psycopg

from pisa.brain.event_tools import line
from pisa.domain.spaces import EVENT_WORDS, as_event_ids, mark_event
from pisa.services import conversation_history as history
from pisa.services import events
from tests.conftest import dsn

SHOW = {
    "tm_event_id": "Z1aaa",
    "name": "Quartetto Esempio",
    "date": {"local_date": "2026-12-19", "local_time": "21:00"},
    "venue": {"name": "Sala Esempio", "city": "Roma"},
    "price": {"min": 25.0, "max": 40.0, "currency": "EUR"},
    "classification": "Music / Jazz",
    "buy_url": "https://www.ticketmaster.example/e/1",
}
OTHER = {**SHOW, "tm_event_id": "Z2bbb", "name": "Coro Finto", "venue": {"name": "Teatro Inventato"},
         "price": None}  # fmt: skip
RESULT = "\n".join(line(n, e) for n, e in enumerate([SHOW, OTHER], start=1))
REPLY = "Sabato c'è Quartetto Esempio alla Sala Esempio, 25-40 EUR (da €25); poi Coro Finto."
TM_WORDS = ("Quartetto Esempio", "Sala Esempio", "25-40 EUR", "€25", "Coro Finto", "Teatro Inventato")


def _turn() -> list[Any]:
    call = {"part_kind": "tool-call", "tool_name": "find_events", "args": {"place": "Roma"},
            "tool_call_id": "c1"}  # fmt: skip
    back = {"part_kind": "tool-return", "tool_name": "find_events", "content": RESULT, "tool_call_id": "c1"}
    said = {"part_kind": "text", "content": REPLY}
    return [{"kind": "response", "parts": [call]}, {"kind": "request", "parts": [back]},
            {"kind": "response", "parts": [said]}]  # fmt: skip


def _kept(db: psycopg.Connection) -> tuple[list[Any], str, history.Values]:
    async def go() -> tuple[list[Any], str, history.Values]:
        async with await psycopg.AsyncConnection.connect(dsn(db)) as conn:
            values = await history.turn_values(conn, _turn(), {})
            model = await history.keepable_model(conn, _turn(), {}, values)
            reply = await history.keepable_text(conn, REPLY, {}, values)
            return model, reply, values

    return asyncio.run(go())


def test_a_find_events_result_is_kept_as_its_events_ids_and_the_reply_as_their_marks(
    db: psycopg.Connection,
) -> None:
    model, reply, _ = _kept(db)
    kept = json.dumps(model, ensure_ascii=False)
    for word in TM_WORDS:
        assert word not in kept, word
        assert word not in reply, word
    assert (
        history.KEPT_EVENTS.format(tool="find_events", events="1. tm_event_id Z1aaa; 2. tm_event_id Z2bbb")
        in kept
    )
    assert mark_event("Z1aaa") in reply and mark_event("Z1aaa", "venue") in reply
    assert mark_event("Z1aaa", "price") in reply and mark_event("Z2bbb") in reply
    assert "Sabato" in reply  # pisa's own words stay
    assert as_event_ids(mark_event("Z1aaa")) == "event Z1aaa"


def test_the_session_s_copy_names_an_event_whose_name_the_line_can_t_split(db: psycopg.Connection) -> None:
    odd = {**SHOW, "tm_event_id": "Z3ccc", "name": "Rossi, Bianchi e Verdi", "date": {}, "price": None}
    service = events.EventsService(None)
    service._keep(odd)  # what the turn's search held for the session
    events.install(service)
    try:
        values = history.event_values([line(1, odd)])
    finally:
        events.install(None)
    assert ("Rossi, Bianchi e Verdi", mark_event("Z3ccc")) in values


def test_a_read_back_names_an_event_again_from_a_fresh_read_or_says_the_fixed_word() -> None:
    kept = f"Sabato c'è {mark_event('Z1aaa')} alla {mark_event('Z1aaa', 'venue')}; poi {mark_event('Z2bbb')}."

    async def hydrate(ids: list[str]) -> list[dict[str, Any]]:
        assert ids == ["Z1aaa", "Z2bbb"]
        return [{**SHOW, "available": True}, events.unavailable("Z2bbb")]

    again = asyncio.run(history.events_again(kept, "it-IT", hydrate))
    gone = EVENT_WORDS["it-IT"]["name"]
    assert again == f"Sabato c'è Quartetto Esempio alla Sala Esempio; poi {gone}."
    assert asyncio.run(history.events_again(kept, "en-US")).count(EVENT_WORDS["en-US"]["name"]) == 2


def test_the_next_turn_s_model_reads_an_event_s_id_never_its_mark(db: psycopg.Connection) -> None:
    from pydantic_ai.messages import ModelMessagesTypeAdapter

    from pisa.brain.history import restored

    model, _, _ = _kept(db)
    again = ModelMessagesTypeAdapter.dump_python(restored(model, whole=True), mode="json")
    text = json.dumps(again, ensure_ascii=False)
    assert "⟦" not in text
    assert "event Z1aaa (venue)" in text and "1. tm_event_id Z1aaa; 2. tm_event_id Z2bbb" in text


def test_an_event_s_name_is_masked_in_pisa_s_words_never_in_his(db: psycopg.Connection) -> None:
    roma = {**OTHER, "tm_event_id": "Z4ddd", "name": "Roma", "venue": {"name": "Sala Esempio"}}
    said = "Sabato c'è Roma, e anche ROMA e Romagna."
    turn = [
        {"kind": "request", "parts": [{"part_kind": "user-prompt", "content": "vado a Roma sabato"}]},
        {"kind": "response", "parts": [{"part_kind": "tool-call", "tool_name": "add_event",
                                        "args": {"title": "Cena a Roma"}, "tool_call_id": "c0"}]},
        {"kind": "response", "parts": [{"part_kind": "tool-call", "tool_name": "find_events",
                                        "args": {"place": "Roma"}, "tool_call_id": "c1"}]},
        {"kind": "request", "parts": [{"part_kind": "tool-return", "tool_name": "find_events",
                                       "content": line(1, roma), "tool_call_id": "c1"}]},
        {"kind": "response", "parts": [{"part_kind": "text", "content": said}]},
    ]  # fmt: skip

    async def go() -> list[Any]:
        async with await psycopg.AsyncConnection.connect(dsn(db)) as conn:
            values = await history.turn_values(conn, turn, {})
            return await history.keepable_model(conn, turn, {}, values)

    model = asyncio.run(go())
    assert model[0]["parts"][0]["content"] == "vado a Roma sabato"
    assert model[1]["parts"][0]["args"] == {"title": "Cena a Roma"}
    assert model[2]["parts"][0]["args"] == {"place": "Roma"}
    assert "Roma" not in model[3]["parts"][0]["content"]
    assert model[4]["parts"][0]["content"] == f"Sabato c'è {mark_event('Z4ddd')}, e anche ROMA e Romagna."
