"""An id never reaches what pisa says or writes (the owner's feedback on 0.1.20: "Ho sbagliato prima: ti ho
dato un codice al posto del nome della gelateria").

The source: a reply that named a Google place is stored with the place's mark (⟦place:id⟧, D-183), and a
later turn's model read that mark, or "place <id>", where the name was. And the guard on the way out: an
id-shaped string is cut from what is said and stored.

Synthetic data only."""

import re
from typing import Any

import psycopg
import pytest
from pydantic_ai.messages import ModelResponse, TextPart

from pisa.domain import claims
from pisa.domain.places import as_place_ids, mark_place
from tests import test_follow_tools, test_research_eval
from tests.research_world import ResearchWorld
from tests.test_follow_tools import ask, says_only
from tests.test_no_google_reply_stored import PONTE
from tests.test_research_eval import research

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
PLACE = "3f2a9c1e-1b2d-4c5e-8f90-123456789abc"


def test_a_later_turn_reads_words_where_a_google_name_was_never_an_id(  # type: ignore[no-untyped-def]
    db, secrets_key, monkeypatch
) -> None:
    """The turn that produced it: a search named a Google place, the reply said the name (stored as the
    mark); the next turn's history gives the model words for it."""
    world = ResearchWorld()
    first = research(
        db,
        secrets_key,
        "Un ristorante con terrazza sul naviglio?",
        [("map_search", {"query": "terrazza naviglio", "provider": "google"})],
        f"{PONTE} ha la terrazza.",
        world=world,
    )
    read: list[str] = []

    def script(steps: Any, final: Any, offered: set[str]) -> Any:
        async def model(messages, info):  # type: ignore[no-untyped-def]
            read.extend(
                p.content
                for m in messages
                if isinstance(m, ModelResponse)
                for p in m.parts
                if isinstance(p, TextPart)
            )
            yield "Non lo so."

        return model

    monkeypatch.setattr(test_research_eval, "script", script)
    research(db, secrets_key, "Come si chiama?", [], world=world, device=first.device)
    (reply,) = [t for t in read if "terrazza" in t]
    assert "il posto sulla scheda ha la terrazza." in reply.lower(), reply
    assert not _UUID.search(reply) and "⟦" not in reply


def test_a_kept_result_names_a_marked_place_in_words_beside_its_id() -> None:
    """place_details needs the id: it stays, beside words the model can say."""
    assert as_place_ids(f"1. {mark_place(PLACE)}") == f"1. a Google place (id {PLACE})"


ON_CARD = "il posto sulla scheda"
CHIJ = "ChIJN1t_tDeuEmsRUsoyG83frY4"
LIST = "Ecco la lista:\n1. pane\n2. latte, due litri\n3. uova"


@pytest.mark.parametrize(
    "said, out",
    [
        (f"Gelato Esempio ({CHIJ}) è aperta.", f"Gelato Esempio ({ON_CARD}) è aperta."),
        (f"La più vicina è {CHIJ}, a due passi.", f"La più vicina è {ON_CARD}, a due passi."),
        ("È GhIJQWDl8TlQ1oARcxqNRIb4XwA.", f"È {ON_CARD}."),
        (f"Chiude alle 19: {PLACE}.\nA domani.", f"Chiude alle 19: {ON_CARD}.\nA domani."),
        (f"{mark_place(PLACE)} chiude alle 19.", "Il posto sulla scheda chiude alle 19."),
    ],
    ids=["wrapped", "bare", "ghij", "uuid-and-lines", "mark"],
)
def test_an_id_is_replaced_in_place_and_nothing_else_changes(said: str, out: str) -> None:
    assert claims.without_ids(said, "it-IT") == out


@pytest.mark.parametrize(
    "said",
    [
        "Ecco il link https://x.example/p/0123456789abcdef0123 per te.",
        f"Apri https://www.google.com/maps/search/?api=1&query_place_id={CHIJ} quando vuoi.",
        LIST,
        "Il codice di prenotazione è 9f8e7d6c5b4a39281706f5e4d3c2b1a0.",
        "La domanda (id 3f2a9c1e) aspetta.",
        "La decaffeinata è finita, Einaudi compreso.",
    ],
    ids=["link", "url-with-place-id", "list", "long-hex", "short", "words"],
)
def test_what_is_no_id_of_pisa_s_stays_exactly(said: str) -> None:
    assert claims.without_ids(said, "it-IT") == said


@pytest.mark.parametrize(
    "said",
    [
        "Einladung_Hochzeit_Marco_2026_final.pdf",
        "Eindhoven_boarding_pass_AB12.pdf",
        "Einverstandenerweiterungsbeschluss",
        "EhRAbcdefghij1234567890KLMN",
        "ChIJ2026ScanDocumentoFirmato123.pdf",
        "ChIJ_summer_holiday_photos_2026_AB",
    ],
    ids=["einladung", "eindhoven", "word", "ehr", "file", "words"],
)
def test_a_file_name_or_a_long_word_is_no_place_id(said: str) -> None:
    assert claims.without_ids(said, "it-IT") == said


def test_a_uuid_they_pasted_and_ask_back_stays() -> None:
    said = f"Your booking UUID is {PLACE}."
    assert claims.without_ids(said, "en-US", owner=f"what's my booking? {PLACE.upper()}") == said
    assert claims.without_ids(said, "en-US") == "Your booking UUID is the place on the card."


day = test_follow_tools.day  # the fixture: the day's plan and where they are


@pytest.mark.parametrize("voice", [True, False], ids=["talk", "typed"])
def test_an_id_the_model_says_is_neither_said_nor_stored(  # type: ignore[no-untyped-def]
    db: psycopg.Connection,
    secrets_key: str,
    day: dict[str, str],
    voice: bool,
) -> None:
    heard: list[str] = []
    reply = f"La gelateria è {CHIJ}. Ha il pistacchio."
    said = ask(db, secrets_key, "start_navigation", {}, model=says_only(reply), said="com'è la gelateria?",
               voice=voice, spoken=voice, heard=heard)  # fmt: skip
    assert said == f"La gelateria è {ON_CARD}. Ha il pistacchio." and "".join(heard).strip() == said
    (stored,) = db.execute("SELECT content FROM messages WHERE role = 'assistant'").fetchone() or ("",)
    assert stored == said


def test_a_uuid_pasted_in_the_turn_is_said_back(  # type: ignore[no-untyped-def]
    db,
    secrets_key,
    day,
) -> None:
    reply = f"Il tuo codice è {PLACE}."
    said = ask(db, secrets_key, "start_navigation", {}, model=says_only(reply), said=f"ripeti {PLACE}")
    assert said == reply
