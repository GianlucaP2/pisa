"""No tool is offered for a word the user said (D-184 §7, D-141): the regexes that did are gone, and the
phrasings that missed them (SPACES-DESIGN §2) have the tools they need loaded at once, spoken and typed,
with no search round."""

import pytest

from pisa.brain import routing_words
from pisa.domain import research
from tests.routing_situations import Situation, offered

PHRASINGS = [
    "organizzami la giornata a Firenze",
    "plan my day in Florence: breakfast, lunch, a museum and dinner",
    "show me bars around here",
    "organise my trip to Rome",
    "dove mangio stasera",
    "where can I eat sushi near me",
]
LOADED = {"map_search", "show_places"}
# The two largest screen answers stay behind the catalog (A1, the 20,000-token budget of D-185): their catalog
# lines name them, the search finds them, and the turn after a research turn offers them at once.
BEHIND_THE_CATALOG = {"show_sheet", "show_findings"}


def test_the_word_list_offers_are_gone() -> None:
    assert not hasattr(routing_words, "tools_for") and not hasattr(routing_words, "RULES")
    assert not hasattr(research, "tools_for")


@pytest.mark.parametrize("voice", [False, True], ids=["typed", "spoken"])
@pytest.mark.parametrize("words", PHRASINGS)
def test_the_tools_a_request_needs_are_loaded_with_no_search_round(
    monkeypatch: pytest.MonkeyPatch, words: str, voice: bool
) -> None:
    got = offered(Situation(words=words, voice=voice), monkeypatch)
    assert {n for n in LOADED if got.get(n) == "loaded"} == LOADED, {n: got.get(n) for n in LOADED}


def test_the_same_tools_are_loaded_whatever_was_said(monkeypatch: pytest.MonkeyPatch) -> None:
    """What is loaded does not follow the words: any two sentences have the same loaded set (state aside)."""
    one = offered(Situation(words="trovami una pizzeria vicino a casa"), monkeypatch)
    two = offered(Situation(words="che ore sono?"), monkeypatch)
    assert {n for n, v in one.items() if v == "loaded"} == {n for n, v in two.items() if v == "loaded"}


@pytest.mark.parametrize("voice", [False, True], ids=["typed", "spoken"])
def test_the_sheet_and_the_findings_are_found_not_loaded(
    monkeypatch: pytest.MonkeyPatch, voice: bool
) -> None:
    got = offered(Situation(words="dove mangio stasera", voice=voice), monkeypatch)
    assert {n: got.get(n) for n in BEHIND_THE_CATALOG} == dict.fromkeys(BEHIND_THE_CATALOG, "search")


def test_the_turn_after_a_research_turn_offers_them_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    got = offered(Situation(words="e il secondo?", findings=True), monkeypatch)
    assert {n: got.get(n) for n in BEHIND_THE_CATALOG} == dict.fromkeys(BEHIND_THE_CATALOG, "loaded")
