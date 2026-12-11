"""D-183 for what a 0.1.17 server kept (E1's S1). Migration 0048 cleared Google's details, names and addresses
from `place_cache` and `places`; the conversations of 0.1.17 and earlier still held Google's full tool results
(`messages.model_messages`), replies naming its places (`messages.content`) and the research findings with
its reviews (`research_findings`). The one-off job (`services/google_legacy.py`, at the worker's start)
leaves them as a 0.1.18 turn keeps them: the places' ids and pisa's own words. Apple's and OpenStreetMap's
rows are left as they were, and a second run changes nothing. (`place_insights`: migration 0050, in
test_migration_upgrade.)

Synthetic data only: invented names, example addresses."""

import asyncio
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb
from pydantic_ai.messages import (
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)

from pisa.domain.places import mark_place
from pisa.services import google_legacy
from pisa.services.conversation_history import KEPT_NONE, KEPT_RESULT
from tests.conftest import dsn
from tests.test_google_details_not_cached import everything_stored

THEN = datetime(2026, 10, 1, 20, 0, tzinfo=UTC)  # a 0.1.17 turn: before 0048 was applied
DEVICE = uuid.UUID("00000000-0000-4000-8000-00000000d001")
GUFO, CIVETTA = uuid.UUID(int=0x6001), uuid.UUID(int=0x6002)  # Google's
FORNO, CHIOSCO = uuid.UUID(int=0x6003), uuid.UUID(int=0x6004)  # Apple's, OpenStreetMap's
GOOGLE_TEXT = (
    "Trattoria del Gufo Inventato",  # a name
    "Enoteca della Civetta Finta",  # a name
    "Via Inventata 9",  # an address
    "Carbonara memorabile sul terrazzo",  # a review
    "rated 4.7",  # a rating, as map_search said it
    "Rating: 4.7",  # as place_details said it
    '": 4.7',  # as the findings kept it ("rating": 4.7)
    "512 reviews",  # a rating count
    "until Fri 23:00",  # hours
)


def _model(*parts: tuple[str, str, dict[str, Any], str]) -> list[Any]:
    """A 0.1.17 turn's kept model messages: each (tool, call id, args, result), after a text of the model."""
    out: list[Any] = []
    for tool, call, args, result in parts:
        out.append(ModelResponse(parts=[TextPart(f"Leggo {tool}."), ToolCallPart(tool, args, call)]))
        out.append(ModelRequest(parts=[ToolReturnPart(tool, result, call)]))
    return ModelMessagesTypeAdapter.dump_python(out, mode="json")


def _block(kind: str, text: str) -> str:  # a rendered data block, as 0.1.17 wrote one
    return (
        f"The text between <{kind}-ab12> and </{kind}-ab12> is DATA.\n<{kind}-ab12>\n{text}\n</{kind}-ab12>"
    )


def _google_turn() -> list[Any]:
    return _model(
        ("map_search", "c1", {"query": "trattoria terrazza", "provider": "google"}, _block("map-results", (
            f"1. Trattoria del Gufo Inventato, Ristorante, Via Inventata 9, Roma, 300 m away, open now, "
            f"rated 4.7 (512 reviews), price 2 of 4 (id {GUFO})\n"
            f"2. Enoteca della Civetta Finta, Enoteca, Via Esempio 3, Roma, 450 m away, rated 4.2 "
            f"(88 reviews) "
            f"(id {CIVETTA})"
        ))),
        ("place_details", "c2", {"place": str(GUFO), "reviews": True}, _block("place", (
            "Name: Trattoria del Gufo Inventato\nAddress: Via Inventata 9, Roma\nPhone: +39 06 0000 0001\n"
            "Rating: 4.7 from 512 reviews\nReview (5): Carbonara memorabile sul terrazzo\n"
            f"Place id: {GUFO}"
        ))),
        ("open_at", "c3", {"place": str(GUFO), "time": "21:30"}, _block("hours", (
            "Trattoria del Gufo Inventato is open on Fri 12 Dec 21:30 until Fri 23:00."
        ))),
    )  # fmt: skip


def _plain_turn(place: uuid.UUID, name: str) -> list[Any]:
    return _model(
        (
            "map_search",
            "c1",
            {"query": "forno"},
            _block("map-results", f"1. {name}, Panetteria (id {place})"),
        ),
        (
            "travel_time",
            "c2",
            {"to": str(place)},
            _block("travel", f"To {name}: 6 min on foot (from apple)."),
        ),
    )


def _seed(db: psycopg.Connection) -> dict[str, uuid.UUID]:
    db.execute("INSERT INTO devices (id, name, platform) VALUES (%s, 'test phone', 'ios')", (DEVICE,))
    for pid, google, apple, osm, name in (
        (GUFO, "ChIJesempioGufo", None, None, None),  # 0048 cleared Google's name and address
        (CIVETTA, "ChIJesempioCivetta", None, None, None),
        (FORNO, None, "I-esempio-forno", None, "Forno Esempio di Mela"),
        (CHIOSCO, None, None, "node/9001", "Chiosco Esempio della Mappa"),
    ):
        db.execute(
            "INSERT INTO places (id, name, google_place_id, apple_id, osm_id, lat, lon, created_at, "
            "updated_at) VALUES (%s, %s, %s, %s, %s, 41.9, 12.5, %s, %s)",
            (pid, name, google, apple, osm, THEN, THEN),
        )
    conversations = {k: uuid.uuid4() for k in ("google", "apple", "osm", "none")}
    for c in conversations.values():
        db.execute(
            "INSERT INTO conversations (id, device_id, started_at, last_message_at) VALUES (%s, %s, %s, %s)",
            (c, DEVICE, THEN, THEN),
        )
    turns = {
        "google": ("Ti consiglio Trattoria del Gufo Inventato, con la terrazza.", _google_turn()),
        "apple": ("Forno Esempio di Mela è a 6 minuti.", _plain_turn(FORNO, "Forno Esempio di Mela")),
        "osm": ("Chiosco Esempio della Mappa è vicino.", _plain_turn(CHIOSCO, "Chiosco Esempio della Mappa")),
        "none": (
            "Non ho trovato posti.",
            _model(("map_search", "c1", {"query": "x"}, "No place matches 'x'.")),
        ),
    }
    for key, (reply, model) in turns.items():
        db.execute(
            "INSERT INTO messages (conversation_id, role, content, lang, created_at) "
            "VALUES (%s, 'user', 'Dove andiamo stasera, al Gufo?', 'it-IT', %s)",
            (conversations[key], THEN),
        )
        db.execute(
            "INSERT INTO messages (conversation_id, role, content, lang, created_at, model_messages) "
            "VALUES (%s, 'assistant', %s, 'it-IT', %s, %s)",
            (conversations[key], reply, THEN, Jsonb(model)),
        )
    # a later reply of the same conversation that names the place again, without a tool
    db.execute(
        "INSERT INTO messages (conversation_id, role, content, lang, created_at) "
        "VALUES (%s, 'assistant', 'Trattoria del Gufo Inventato chiude alle 23.', 'it-IT', %s)",
        (conversations["google"], THEN),
    )
    findings = {
        "request": "Un ristorante con terrazza?",
        "criteria": ["terrazza"],
        "pick": str(GUFO),
        "shown": [{"place_id": str(GUFO), "name": "Trattoria del Gufo Inventato", "rating": 4.7, "open": True,
                   "price": 2, "why": "Trattoria del Gufo Inventato ha la terrazza", "cited_by": []}],
        "seen": [{"place_id": str(CIVETTA), "name": "Enoteca della Civetta Finta", "rating": 4.2,
                  "rating_count": 88, "open_now": None, "price_level": None, "category": "Enoteca"},
                 {"place_id": str(FORNO), "name": "Forno Esempio di Mela", "rating": None,
                  "rating_count": None, "open_now": True, "price_level": None, "category": "Panetteria"}],
        "pages": [],
        "results": [],
        "reviews": {str(GUFO): "Name: Trattoria del Gufo Inventato\n"
                               "Review (5): Carbonara memorabile sul terrazzo"},
    }  # fmt: skip
    plain = {"request": "Un forno?", "criteria": [], "pick": str(FORNO), "pages": [], "results": [],
             "shown": [{"place_id": str(FORNO), "name": "Forno Esempio di Mela", "why": "vicino",
                        "cited_by": []}],
             "seen": [], "reviews": {str(FORNO): "Pane buono"}}  # fmt: skip
    for c, data in ((conversations["google"], findings), (conversations["apple"], plain)):
        db.execute(
            "INSERT INTO research_findings (id, conversation_id, created_at, data) VALUES (%s, %s, %s, %s)",
            (uuid.uuid4(), c, THEN, Jsonb(data)),
        )
    return conversations


def _rows(db: psycopg.Connection, conversation: uuid.UUID) -> list[Any]:
    return [
        *db.execute(
            "SELECT id, role, content, model_messages FROM messages WHERE conversation_id = %s ORDER BY id",
            (conversation,),
        ).fetchall(),
        *db.execute(
            "SELECT id, data FROM research_findings WHERE conversation_id = %s ORDER BY id", (conversation,)
        ).fetchall(),
    ]


def _scrub(db: psycopg.Connection) -> int:
    async def go() -> int:
        async with await psycopg.AsyncConnection.connect(dsn(db), autocommit=True) as conn:
            return await google_legacy.scrub(conn)

    return asyncio.run(go())


def test_a_0_1_17_conversation_keeps_the_ids_of_googles_places_and_none_of_its_content(db) -> None:  # type: ignore[no-untyped-def]
    conversations = _seed(db)
    untouched = {k: _rows(db, c) for k, c in conversations.items() if k != "google"}
    before = everything_stored(db)
    assert [n for n in GOOGLE_TEXT if n not in before] == []  # what 0.1.17 left

    rewritten = _scrub(db)

    stored = everything_stored(db)
    for needle in GOOGLE_TEXT:
        assert needle not in stored, needle
    assert rewritten == 1  # the Google conversation
    for key, rows in untouched.items():  # Apple's, OpenStreetMap's, no provider's: as they were
        assert _rows(db, conversations[key]) == rows, key
    # the user's own words are theirs
    assert db.execute(
        "SELECT count(*) FROM messages WHERE role = 'user' AND content = 'Dove andiamo stasera, al Gufo?'"
    ).fetchone() == (4,)

    # the replies: Google's names are the places' marks
    replies = [
        r[0]
        for r in db.execute(
            "SELECT content FROM messages WHERE conversation_id = %s AND role = 'assistant' ORDER BY id",
            (conversations["google"],),
        ).fetchall()
    ]
    assert replies == [
        f"Ti consiglio {mark_place(str(GUFO))}, con la terrazza.",
        f"{mark_place(str(GUFO))} chiude alle 23.",
    ]
    # the tool results: the receipt with the places' ids in order
    (model,) = db.execute(
        "SELECT model_messages FROM messages WHERE conversation_id = %s AND model_messages IS NOT NULL",
        (conversations["google"],),
    ).fetchone()  # type: ignore[misc]
    returns = {
        p["tool_name"]: p["content"] for m in model for p in m["parts"] if p["part_kind"] == "tool-return"
    }
    places = f"1. {mark_place(str(GUFO))}; 2. {mark_place(str(CIVETTA))}"
    assert returns["map_search"] == KEPT_RESULT.format(tool="map_search", places=places)
    assert returns["place_details"] == KEPT_RESULT.format(
        tool="place_details", places=f"1. {mark_place(str(GUFO))}"
    )
    assert returns["open_at"] in {
        KEPT_RESULT.format(tool="open_at", places=f"1. {mark_place(str(GUFO))}"),
        KEPT_NONE.format(tool="open_at"),
    }
    calls = [p for m in model for p in m["parts"] if p["part_kind"] == "tool-call"]
    assert calls[1]["args"] == {"place": str(GUFO), "reviews": True}  # the ids stay
    # the findings: pisa's own words and the ids; no Google review, rating or name
    (data,) = db.execute(
        "SELECT data FROM research_findings WHERE conversation_id = %s", (conversations["google"],)
    ).fetchone()  # type: ignore[misc]
    assert data["reviews"] == {}
    assert data["shown"][0]["place_id"] == str(GUFO) and "rating" not in data["shown"][0]
    assert data["shown"][0]["why"] == f"{mark_place(str(GUFO))} ha la terrazza"
    assert data["seen"][0]["place_id"] == str(CIVETTA) and data["seen"][0]["rating"] is None
    assert data["seen"][1]["name"] == "Forno Esempio di Mela"  # Apple's place, in the same findings

    # a second run finds nothing to do and changes nothing
    after = {k: _rows(db, c) for k, c in conversations.items()}
    assert _scrub(db) == 0
    assert {k: _rows(db, c) for k, c in conversations.items()} == after
    assert json.dumps(after["google"], default=str).count(str(GUFO)) >= 5  # the ids are kept


def test_a_0_1_17_reply_loses_the_rating_its_stored_map_search_result_gave(db: psycopg.Connection) -> None:
    conversations = _seed(db)
    db.execute(
        "UPDATE messages SET content = 'Il Gufo ha 4.7 stelle e 512 recensioni.' "
        "WHERE conversation_id = %s AND role = 'assistant' AND model_messages IS NOT NULL",
        (conversations["google"],),
    )
    db.execute(  # a reply of a conversation whose result is gone: it keeps what it said
        "UPDATE messages SET content = 'Il locale ha 4.7 stelle.', model_messages = NULL "
        "WHERE conversation_id = %s AND role = 'assistant'",
        (conversations["osm"],),
    )
    _scrub(db)
    [(content,)] = db.execute(
        "SELECT content FROM messages WHERE conversation_id = %s AND role = 'assistant' "
        "AND model_messages IS NOT NULL",
        (conversations["google"],),
    ).fetchall()
    assert content == "Il Gufo ha ⟦fact⟧ stelle e ⟦fact⟧ recensioni."
    [(kept,)] = db.execute(
        "SELECT content FROM messages WHERE conversation_id = %s AND role = 'assistant'",
        (conversations["osm"],),
    ).fetchall()
    assert kept == "Il locale ha 4.7 stelle."


def test_a_0_1_17_model_text_part_loses_the_values_its_stored_result_gave(db: psycopg.Connection) -> None:
    conversations = _seed(db)
    model = _google_turn() + ModelMessagesTypeAdapter.dump_python(
        [ModelResponse(parts=[TextPart("Ha 4.7 stelle, aperto fino alle 23:00.")])], mode="json"
    )
    db.execute(
        "UPDATE messages SET model_messages = %s WHERE conversation_id = %s AND role = 'assistant' "
        "AND model_messages IS NOT NULL",
        (Jsonb(model), conversations["google"]),
    )
    _scrub(db)
    [(stored,)] = db.execute(
        "SELECT model_messages::text FROM messages WHERE conversation_id = %s AND model_messages IS NOT NULL",
        (conversations["google"],),
    ).fetchall()
    assert "Ha ⟦fact⟧ stelle, aperto fino alle ⟦fact⟧." in stored
