"""Distances, times, "the nearest" and place names come only from what this turn read (the owner's feedback on
0.1.20: "La gelateria più vicina è Gelato Esempio, in via Fittizia, a circa 300 metri" with nothing behind it,
then "i tempi a piedi non li ho verificati sulla mappa"). The owner's own words in the conversation, his
labels and his data read in the turn back them too.

Synthetic data only: the names and the street are used as the owner's sentence has them, with no real
position, and every place is invented."""

import json
import re
import time
from typing import Any

import psycopg
import pytest
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall

from pisa.domain import claims, place_facts
from pisa.services.conversation import SPOKEN_MAX
from tests import test_follow_tools
from tests.test_follow_tools import ask, says_only

day = test_follow_tools.day  # the fixture: the day's plan and where they are
OWNER = "La gelateria più vicina è Gelato Esempio, in via Fittizia, a circa 300 metri."
CHECKING = place_facts.NOT_CHECKED["it-IT"]


def reads_then_says(reply: str) -> Any:
    """A model that reads their tasks, then answers `reply`."""

    async def model(messages, info):  # type: ignore[no-untyped-def]
        if not any(isinstance(p, ToolReturnPart) for m in messages for p in m.parts):
            yield {0: DeltaToolCall(name="get_tasks", json_args=json.dumps({}))}
            return
        yield reply

    return model


def with_task(db: psycopg.Connection, title: str) -> None:
    db.execute(
        "INSERT INTO tasks (id, title, title_key, status, source_kind, created_at, updated_at) "
        "VALUES (gen_random_uuid(), %s, 'gelato', 'open', 'manual', now(), now())",
        (title,),
    )


def turn(db: Any, secrets_key: str, reply: str, *, voice: bool = True, words: str = "dove prendo un gelato?",
         model: Any = None) -> str:  # fmt: skip
    heard: list[str] = []
    said = ask(db, secrets_key, "get_tasks", {}, model=model or says_only(reply), said=words, voice=voice,
               spoken=voice, heard=heard)  # fmt: skip
    assert "".join(heard).strip() == said  # what is said is what is kept
    return said


@pytest.mark.parametrize("voice", [True, False], ids=["talk", "typed"])
def test_the_owner_s_sentence_with_nothing_read_is_not_said(db, secrets_key, day, voice) -> None:  # type: ignore[no-untyped-def]
    said = turn(db, secrets_key, OWNER, voice=voice)
    assert said == CHECKING
    (stored,) = db.execute("SELECT content FROM messages WHERE role = 'assistant'").fetchone()
    assert stored == CHECKING


@pytest.mark.parametrize("voice", [True, False], ids=["talk", "typed"])
def test_the_same_sentence_read_in_the_turn_is_kept(db, secrets_key, day, voice) -> None:  # type: ignore[no-untyped-def]
    with_task(db, "Gelato da Gelato Esempio, via Fittizia, 300 m")
    said = turn(db, secrets_key, OWNER, voice=voice, model=reads_then_says(OWNER))
    assert said == OWNER


@pytest.mark.parametrize(
    "reply, kept",
    [
        ("Sono 4 minuti a piedi.", True),
        ("Sono 9 minuti a piedi.", False),
        ("È a circa 5 minuti.", False),
    ],
    ids=["read", "not-read", "no-result"],
)
def test_a_walking_time_is_said_only_when_read(db, secrets_key, day, reply, kept) -> None:  # type: ignore[no-untyped-def]
    with_task(db, "Gelato: 4 min a piedi")
    model = None if "circa" in reply else reads_then_says(reply)
    assert turn(db, secrets_key, reply, model=model) == (reply if kept else CHECKING)


def test_the_answer_around_an_unbacked_statement_stays(db, secrets_key, day) -> None:  # type: ignore[no-untyped-def]
    said = turn(db, secrets_key, "Ha il gusto pistacchio, a circa 300 metri. Chiude alle 19.")
    assert said == "Ha il gusto pistacchio. Chiude alle 19."


def test_a_place_the_owner_named_earlier_is_kept_and_his_distance_is_not_checked_again(  # type: ignore[no-untyped-def]
    db, secrets_key, day
) -> None:
    """The ruling: names and numbers they said themselves count; pisa's own earlier words never."""
    turn(db, secrets_key, "Va bene.", words="andiamo al bar Aurora Prova")
    said = turn_again(db, secrets_key, "Il caffè che hai nominato, Aurora Prova, è a 200 metri.")
    assert "Aurora Prova" in said and "200" not in said, said


def test_a_distance_the_owner_said_is_kept_when_repeated(db, secrets_key, day) -> None:  # type: ignore[no-untyped-def]
    reply = "Hai detto che il bar Aurora Prova è a 300 metri."
    turn(db, secrets_key, "Va bene.", words="il bar Aurora Prova è a 300 metri")
    assert turn_again(db, secrets_key, reply) == reply


@pytest.mark.parametrize(
    "follow_up",
    ["Gelato Esempio è a circa 300 metri.", "Sì, la più vicina è Gelato Esempio, a 300 metri."],
    ids=["distance", "nearest"],
)
def test_a_follow_up_from_what_pisa_already_said_is_kept(db, secrets_key, day, follow_up) -> None:  # type: ignore[no-untyped-def]
    """The ruling: pisa's stored replies back a later turn (they were grounded when said). The task the first
    turn read is gone by then: only the reply holds the facts."""
    with_task(db, "Gelato da Gelato Esempio, via Fittizia, 300 m")
    assert turn(db, secrets_key, OWNER, model=reads_then_says(OWNER)) == OWNER
    db.execute("DELETE FROM tasks")
    assert turn_again(db, secrets_key, follow_up) == follow_up


def test_what_was_cut_from_a_reply_backs_nothing_later(db, secrets_key, day) -> None:  # type: ignore[no-untyped-def]
    assert turn(db, secrets_key, "Aurora Prova è a 200 metri.") == CHECKING
    assert turn_again(db, secrets_key, "Aurora Prova è a 200 metri.") == CHECKING


def test_the_line_for_nothing_left_offers_a_check_and_promises_none() -> None:
    assert place_facts.NOT_CHECKED == {
        "it-IT": "Non l'ho ancora verificato sulla mappa: vuoi che controlli?",
        "en-US": "I haven't checked that on the map yet: shall I check?",
    }


def test_what_the_talker_said_and_nothing_had_backs_nothing_later(  # type: ignore[no-untyped-def]
    db, secrets_key, day
) -> None:
    """A talk's stored reply becomes what the voice said (`spoken`): what the brain's reply, the turn's place
    names and the user's words don't have is left out there too."""

    async def voice_said(service: Any) -> None:
        [(device, trace)] = service._reply_rows  # pyright: ignore[reportPrivateUsage]
        assert await service.spoken(device, trace, "Va bene. Aurora Prova è a 200 metri.")

    ask(db, secrets_key, "get_tasks", {}, model=says_only("Va bene."), said="un caffè?", voice=True,
        then=voice_said)  # fmt: skip
    (stored,) = db.execute("SELECT content FROM messages WHERE role = 'assistant'").fetchone()
    assert stored == "Va bene."


def turn_again(db: Any, secrets_key: str, reply: str) -> str:
    """A later turn on the same device (one conversation)."""
    return test_follow_tools.ask_again(db, secrets_key, says_only(reply), "quanto dista?")


def check(said: str, *, mapped: str = "", records: str = "", replies: str = "", words: str = "") -> str:
    sources = place_facts.Sources(mapped=mapped, records=records, replies=replies, words=words)
    return place_facts.grounded(said, sources)


@pytest.mark.parametrize(
    "said",
    [
        "La riunione dura 45 minuti.",
        "Cuoci la pasta per 9 minuti.",
        "The meeting lasts 30 minutes.",
        "Il timer è su 10 minuti.",
        "La trovi in via Fittizia.",
        "Te lo ricordo 10 minuti prima.",
        "Non è a 300 metri.",
        "Non so quale sia la più vicina.",
        "The shop isn't 5 minutes on foot.",
        "Hai 5 cose da fare e il biglietto costa 12 euro.",
    ],
)
def test_what_is_no_map_fact_is_kept(said: str) -> None:
    assert check(said) == said


@pytest.mark.parametrize(
    "said",
    [
        "È a 300 metri.",
        "Dista 2 chilometri.",
        "It's 3 miles.",
        "Sono 5 minuti a piedi.",
        "È a 20 minuti in macchina.",
        "Sono 7 minuti da qui.",
        "It's a 5-minute walk.",
        "It's 10 minutes away.",
        "Ci vogliono cinque minuti a piedi.",
        "È a mezz'ora di strada.",
        "Un quarto d'ora in bici.",
        "Half an hour by car.",
        "A piedi, sono 5 minuti.",
        "La più vicina è questa.",
        "Se vuoi, ti porto alla più vicina.",
        "Vuoi andare a 300 metri da lì?",
        "Non preoccuparti, è a 300 metri.",
    ],
)
def test_a_map_fact_with_nothing_behind_it_is_not_left(said: str) -> None:
    out = check(said)
    assert out != said and "300" not in out and "minut" not in out, out


@pytest.mark.parametrize(
    "said, mapped, kept",
    [
        ("Dista 1,2 km.", "1234 m away", True),
        ("È a circa 300 metri.", "287 m away", True),
        ("È a 300 metri.", "287 m away", True),
        ("È a circa 300 metri.", "265 m away", True),
        ("È a 300 metri.", "270 m away", False),
        ("È a circa 300 metri.", "240 m away", False),
        ("About 300 metres.", "265 m away", True),
        ("Sono cinque minuti a piedi.", "5 min walk", True),
        ("Sono dieci minuti a piedi.", "5 min walk", False),
        ("Sono 5 minuti a piedi.", "5 m away", False),
        ("È a 5 metri.", "5 min walk", False),
        ("Sono 7 minuti in macchina.", "5 min by car (7 with traffic)", True),
        ("È a mezz'ora di strada.", "30 min by car", True),
    ],
)
def test_a_map_fact_is_backed_by_the_same_kind_of_number(said: str, mapped: str, kept: bool) -> None:
    assert (check(said, mapped=mapped) == said) is kept


@pytest.mark.parametrize(
    "said",
    [
        "È a 5 minuti.",
        "È a circa 5 minuti.",
        "Sono a 2 ore.",
        "Si trova a about 5 minuti.",
        "La gelateria si trova a mezz'ora.",
        "It's 5 minutes away.",
        "It's 2 hours away.",
    ],
)
def test_being_a_duration_away_is_a_travel_time(said: str) -> None:
    assert check(said) == ""
    assert check(said, mapped="5 min walk, 2 h by car, 30 min by car") == said


@pytest.mark.parametrize(
    "said", ["La riunione dura 45 minuti.", "Il treno parte tra 10 minuti.", "È tra 10 minuti."]
)
def test_a_duration_that_is_no_way_to_go_is_kept(said: str) -> None:
    assert check(said) == said


@pytest.mark.parametrize("voice", [True, False], ids=["talk", "typed"])
def test_minutes_away_read_from_this_turn_s_map_are_said(db, secrets_key, day, voice) -> None:  # type: ignore[no-untyped-def]
    said_after: list[str] = []
    (spiraal,) = db.execute("SELECT id::text FROM places WHERE name = 'Spiraal'").fetchone()

    async def model(messages, info):  # type: ignore[no-untyped-def]
        read = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
        if not read:
            yield {0: DeltaToolCall(name="walk_times", json_args=json.dumps({"places": [spiraal]}))}
            return
        found = re.search(r"(\d+) min\b", str(read[-1].content))
        assert found is not None, read[-1].content
        said_after.append(f"È a circa {found[1]} minuti.")
        yield said_after[-1]

    words = "quanto è lontano lo Spiraal?"
    said = ask(db, secrets_key, "walk_times", {}, model=model, said=words, voice=voice, spoken=voice,
               keys=("google",))  # fmt: skip
    assert said == said_after[0]


@pytest.mark.parametrize(
    "said, mapped, out",
    [
        ("A piedi sono 15 minuti, in auto 5 minuti di strada.", "15 min", "A piedi sono 15 minuti."),
        ("Esempio è a 1300 metri, Prova a 300 metri.", "1300 m", "Esempio è a 1300 metri."),
    ],
    ids=["minutes", "metres"],
)
def test_only_the_clause_of_the_unbacked_measure_goes(said: str, mapped: str, out: str) -> None:
    assert check(said, mapped=mapped) == out


@pytest.mark.parametrize(
    "said",
    [
        "La scadenza più vicina è la bolletta di venerdì.",
        "Il più vicino appuntamento è domani alle 10.",
        "The nearest deadline is 3 March.",
        "The nearest meeting is on Monday.",
    ],
)
def test_nearest_in_time_is_no_map_fact(said: str) -> None:
    assert check(said) == said


@pytest.mark.parametrize(
    "said",
    [
        "La gelateria più vicina è Gelato Esempio.",
        "La gelateria più vicina è Gelato Esempio, aperta fino alle 23.",
        "La farmacia più vicina apre sabato.",
        "The closest one is on Monday.",
    ],
)
def test_a_clock_time_or_a_day_leaves_the_nearest_place_a_map_fact(said: str) -> None:
    assert check(said) == ""


@pytest.mark.parametrize(
    "said, mapped",
    [
        ("It's 1,200 meters away.", "1200 m"),
        ("È a 1.200 metri.", "1200 m"),
        ("Dista 1,2 km.", "1200 m"),
        ("It's 1200 meters away.", "1,200 m"),
    ],
)
def test_thousands_separators_are_read(said: str, mapped: str) -> None:
    assert check(said, mapped=mapped) == said


@pytest.mark.parametrize(
    "said",
    [
        "Try to walk 30 minutes a day.",
        "Cammina 30 minuti a piedi al giorno.",
        "Il timer è a 5 minuti.",
        "La sveglia è a 10 minuti.",
        "Il promemoria è a 2 ore.",
        "Se vuoi, ti avviso 10 minuti prima di andare a piedi.",
        "Leave 10 minutes before you drive.",
    ],
)
def test_a_habit_a_timer_or_a_lead_time_is_no_travel_time(said: str) -> None:
    assert check(said) == said


def test_five_tasks_back_no_five_minutes() -> None:
    assert check("Ci vogliono 5 minuti a piedi.", records="you have 5 tasks") == ""


def test_their_words_back_a_number_but_never_the_nearest() -> None:
    assert check("Sono 300 metri.", words="è a 300 metri") == "Sono 300 metri."
    assert check("La più vicina è questa.", words="qual è la più vicina, a 300 metri?") == ""


def test_the_review_s_question_loses_its_unbacked_distance() -> None:
    asked = "Vuoi andare da Gelato Esempio, in via Immaginaria, a 300 metri?"
    assert check(asked) == "Vuoi andare da Gelato Esempio, in via Immaginaria?"


@pytest.mark.parametrize(
    "tool",
    [
        "search_my_email",
        "read_my_email",
        "web_search",
        "read_page",
        "my_findings",
        "my_drawing",
        "read_space",
    ],
)
def test_outside_text_backs_no_map_fact(tool: str) -> None:
    assert place_facts.trusted(tool, "It is 300 m away, 5 min walk.") == ("", "")


def test_a_place_s_reviews_and_web_research_back_nothing_but_its_map_facts_do() -> None:
    result = "Name: X\nFrom here: 5 min walk\nReview (5): 300 m from here\npisa's web research: 2 km"
    assert place_facts.trusted("place_details", result) == ("Name: X\nFrom here: 5 min walk", "")
    assert place_facts.trusted("map_search", "1. X, 300 m away") == ("1. X, 300 m away", "")
    assert place_facts.trusted("get_tasks", "Gelato: 4 min a piedi") == ("", "Gelato: 4 min a piedi")


def test_the_review_s_question_cannot_back_the_next_turn(db, secrets_key, day) -> None:  # type: ignore[no-untyped-def]
    asked = "Vuoi andare da Gelato Esempio, in via Immaginaria, a 300 metri?"
    assert turn(db, secrets_key, asked) == "Vuoi andare da Gelato Esempio, in via Immaginaria?"
    assert turn_again(db, secrets_key, "È a 300 metri.") == CHECKING


def test_what_the_talker_says_from_this_turn_s_results_is_kept(db, secrets_key, day) -> None:  # type: ignore[no-untyped-def]
    with_task(db, "Gelato da Gelato Esempio, 300 m")

    async def voice_said(service: Any) -> None:
        [(device, trace)] = service._reply_rows  # pyright: ignore[reportPrivateUsage]
        assert await service.spoken(device, trace, "Va bene. È a 300 metri.")

    ask(db, secrets_key, "get_tasks", {}, model=reads_then_says("Va bene."), said="il gelato?", voice=True,
        then=voice_said)  # fmt: skip
    (stored,) = db.execute("SELECT content FROM messages WHERE role = 'assistant'").fetchone()
    assert stored == "Va bene. È a 300 metri."


# --- a long model reply is checked fast (0.1.22 review: seconds on 48k characters) --------------------------

LONG = 48_000
# 40 characters, so the cut at SPOKEN_MAX falls between two: one sentence is backed, the other isn't
PAIR = "Il bar è a 300 metri. È a 900 metri.    "
ONE_SENTENCE = "a 300 metri o "  # one clause, a distance every few words
JOINED = "a 300 metri e poi "  # one sentence, an "e" every few words and no comma


def long_of(unit: str) -> str:
    return (unit * (LONG // len(unit) + 1))[:LONG]


def cpu_of(work: Any) -> float:
    start = time.process_time()
    work()
    return time.process_time() - start


@pytest.mark.parametrize("unit", [PAIR, ONE_SENTENCE, JOINED], ids=["sentences", "one-clause", "joined"])
def test_a_long_reply_of_the_voice_is_cut_then_checked_fast(db, secrets_key, day, unit) -> None:  # type: ignore[no-untyped-def]
    with_task(db, "Gelato da Gelato Esempio, 300 m")
    spent: list[float] = []

    async def voice_said(service: Any) -> None:
        [(device, trace)] = service._reply_rows  # pyright: ignore[reportPrivateUsage]
        start = time.process_time()
        assert await service.spoken(device, trace, long_of(unit))
        spent.append(time.process_time() - start)

    ask(db, secrets_key, "get_tasks", {}, model=reads_then_says("Va bene."), said="il gelato?", voice=True,
        then=voice_said)  # fmt: skip
    (stored,) = db.execute("SELECT content FROM messages WHERE role = 'assistant'").fetchone()
    assert len(PAIR) == 40 and SPOKEN_MAX % 40 == 0
    kept = " ".join(["Il bar è a 300 metri."] * (SPOKEN_MAX // 40))
    assert stored == (kept if unit == PAIR else long_of(unit)[:SPOKEN_MAX].strip())
    assert spent[0] < 0.5, spent


def test_the_hedge_is_looked_for_once_a_clause() -> None:
    said = long_of(ONE_SENTENCE)
    assert cpu_of(lambda: check(said, mapped="300 m")) < 0.5


def test_what_backs_the_nearest_is_read_once_a_sentence() -> None:
    said = "la più vicina, " * 500
    replies = "È a 300 metri. " * 1000
    assert cpu_of(lambda: check(said, replies=replies)) < 0.5


def test_clauses_are_split_fast_with_many_joining_words() -> None:
    said = long_of(JOINED)
    assert cpu_of(lambda: claims.clauses(said)) < 0.5


@pytest.mark.parametrize(
    "sentence, parts",
    [
        ("Apre alle 9 e poi chiude alle 19.", ["Apre alle 9", "poi chiude alle 19"]),
        ("A e B e C è qui.", ["A", "B", "C è qui"]),
        ("Il link e la mappa, è tutto.", ["Il link e la mappa", "è tutto"]),
        ("Pane e latte, poi è chiuso", ["Pane e latte", "poi è chiuso"]),
        ("Vado e ma resto", ["Vado e", "resto"]),
        ("Costa 21,99 € e ci sono alle 15:30", ["Costa 21,99 €", "ci sono alle 15:30"]),
        ("It's near and it opens at 9; come", ["It's near", "it opens at 9", "come"]),
    ],
)
def test_where_a_sentence_splits_into_clauses(sentence: str, parts: list[str]) -> None:
    assert claims.clauses(sentence) == parts
