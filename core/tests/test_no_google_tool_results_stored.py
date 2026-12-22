"""D-183 (A1's ruling): Google's tool results live only in the running turn. What a turn keeps for the next
ones (`messages.model_messages`, its tool returns, `research_findings`) holds the places' ids and pisa's own
text, never Google's name, rating or review text. A follow-up ("e il secondo?") still finds the place by its
id in the kept history, and place_details reads it fresh from Google.

Synthetic data only (tests/research_world.py)."""

import asyncio
import json
import re
import uuid
from typing import Any

import psycopg
from pydantic_ai.messages import ModelMessagesTypeAdapter

from pisa.brain.history import restored
from pisa.domain.places import MARKED_PLACE
from pisa.services import conversation_history
from tests.conftest import dsn
from tests.research_world import ResearchWorld, ids
from tests.test_google_details_not_cached import everything_stored
from tests.test_research_eval import research

PONTE, ANSA = "Osteria sul Ponte", "Bistrot dell'Ansa"
GOOGLE = (
    PONTE,
    ANSA,
    "Alzaia del Canale Finto",  # an address
    "Terrazza proprio sul Naviglio",  # a review
    "Cucina italiana di casa",  # a review
    "La terrazza sul canale",  # Google's review summary
    "4.5 from 820",  # a rating, as place_details says it
)


def _kept_history(db: Any) -> list[Any]:
    rows = db.execute(
        "SELECT model_messages FROM messages WHERE role = 'assistant' AND model_messages IS NOT NULL "
        "ORDER BY id"
    ).fetchall()
    return [r[0] for r in rows]


def test_a_turn_keeps_its_places_ids_and_a_follow_up_reads_the_second_again(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    world = ResearchWorld()
    first = research(
        db,
        secrets_key,
        "Un ristorante con terrazza sul naviglio?",
        [
            ("map_search", {"query": "terrazza naviglio", "provider": "google"}),
            ("place_details", lambda r: {"place": ids(r[0][1])[0], "reviews": True}),
        ],
        "Ecco due posti con la terrazza.",
        world=world,
    )
    found = ids(first.result("map_search"))
    assert len(found) == 2 and PONTE in first.result("map_search")  # the running turn had it all
    assert "Terrazza proprio sul Naviglio" in first.result("place_details")
    stored = everything_stored(db)
    for needle in GOOGLE:
        assert needle not in stored, needle
    assert db.execute("SELECT count(*) FROM research_findings").fetchone() == (1,)
    (findings,) = db.execute("SELECT data FROM research_findings").fetchone()  # type: ignore[misc]
    kept = json.dumps(findings, ensure_ascii=False)
    assert found[0] in kept and found[1] in kept  # the places, by id
    # the kept history, as the next turn's model reads it: the places' ids in order, no Google text
    (model,) = _kept_history(db)
    again = ModelMessagesTypeAdapter.dump_python(restored(model, whole=True), mode="json")
    text = json.dumps(again, ensure_ascii=False)
    for n, pid in enumerate(found[:2], start=1):
        assert f"{n}. a Google place (id {pid})" in text
    assert "place_details" in text and "⟦" not in text

    # "e il secondo?": the second place of the kept list, read again from Google
    second = re.search(r"2\. a Google place \(id ([0-9a-f-]{36})\)", text)
    assert second is not None and second.group(1) == found[1]
    before = len(world.routes("google.details"))
    follow = research(
        db,
        secrets_key,
        "e il secondo?",
        [("place_details", {"place": second.group(1)})],
        "Il secondo ha la terrazza sull'acqua.",
        world=world,
        device=first.device,
    )
    assert len(world.routes("google.details")) == before + 1  # fresh, never from a copy
    assert ANSA in follow.result("place_details")
    for needle in GOOGLE:
        assert needle not in everything_stored(db), needle


def _keep(db: Any, messages: list[Any], names: dict[str, str]) -> list[Any]:
    async def go() -> list[Any]:
        async with await psycopg.AsyncConnection.connect(dsn(db)) as conn:
            return await conversation_history.keepable_model(conn, messages, names)

    return asyncio.run(go())


def _place(db: Any, google_id: str | None) -> str:
    pid = str(uuid.uuid4())
    db.execute(
        "INSERT INTO places (id, name, google_place_id, created_at, updated_at) VALUES (%s, NULL, %s, now(), "
        "now())",
        (pid, google_id),
    )
    return pid


def _returned(tool: str, content: str) -> dict[str, Any]:
    return {"kind": "request", "parts": [{"part_kind": "tool-return", "tool_name": tool, "content": content,
                                          "tool_call_id": "c1"}]}  # fmt: skip


def test_a_google_result_is_kept_as_its_places_marks_only(db) -> None:  # type: ignore[no-untyped-def]
    ponte, ansa = _place(db, "ChIJkeptreceipt01"), _place(db, "ChIJkeptreceipt02")
    result = f"1. {PONTE} (place {ponte}) 4.5 from 820, Alzaia del Canale Finto\n2. {ANSA} (place {ansa})"
    [kept] = _keep(db, [_returned("map_search", result)], {ponte: PONTE, ansa: ANSA})
    content = kept["parts"][0]["content"]
    assert content == conversation_history.KEPT_RESULT.format(
        tool="map_search", places=f"1. ⟦place:{ponte}⟧; 2. ⟦place:{ansa}⟧"
    )
    left = MARKED_PLACE.sub("", content)
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}", left)  # every id it keeps is a mark
    for needle in GOOGLE:
        assert needle not in content, needle


def test_a_google_tools_result_with_no_place_and_no_name_is_not_kept(db) -> None:  # type: ignore[no-untyped-def]
    _place(db, "ChIJkeptreceipt03")  # a Google place this turn knew, named nowhere in these results
    travel = "To Via Finta 3: 12 min by car, 4.1 km (from google)."
    where = "Address: Via Finta 3, Milano\nCoordinates: 45.45200, 9.08100\nLocation age: 2 min"
    kept = _keep(db, [_returned("travel_time", travel), _returned("where_am_i", where)], {})
    assert [m["parts"][0]["content"] for m in kept] == [
        conversation_history.KEPT_NONE.format(tool="travel_time"),
        conversation_history.KEPT_NONE.format(tool="where_am_i"),
    ]
