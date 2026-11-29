"""Which tools a turn offers is decided by what the turn holds, never by the user's words.

A tool declares `when=` (`pisa.domain.offers`); a family is offered while its service is there; a connector
or a phone extension that is off takes its tools away. Eleven rules stay on the words, in
`pisa.brain.routing_words` (the v0.1.8 remainder), under the language ratchet below.
"""

import asyncio
import importlib.util
from pathlib import Path
from typing import Any

import pytest

from pisa.brain import routing_words
from pisa.domain import offers
from pisa.domain.tools import TOOLS
from tests.routing_situations import Situation, offered

CORE = Path(__file__).resolve().parents[1]

# every condition a tool declares: tool -> `when`. A new one is a line here and a case below.
DECLARED = {
    "accept_autonomy": "has_rows:autonomy_proposal_pending",
    "accountant_package": "has_rows:documents",
    "ask_again": "has_rows:autonomy_raised",
    "cancel_reminder": "has_rows:reminders",
    "my_drawing": "kept:drawing",
    "my_findings": "kept:findings",
    "my_intentions": "has_rows:intentions_open",
    "note_aire": "has_rows:aire_asked",
    "resume_intention": "has_rows:intentions_open",
    "save_drawing": "kept:drawing",
    "show_fog_of_war": "has_rows:explore",
    "show_map_of_life": "has_rows:explore",
    "show_view": "has_rows:views",
    "storyline_progress": "has_rows:storylines_open",
    "their_time": "has_rows:people_zone",
}


def holding(when: str) -> Situation:
    """A turn where the condition holds, and nothing else does."""
    name, arg = offers.parse(when)
    if name == "has_rows":
        return Situation(rows=frozenset({arg}))
    return Situation(drawing=arg == "drawing", findings=arg == "findings")


def test_the_declared_conditions_are_the_tables() -> None:
    assert {t.name: t.when for t in TOOLS if t.when is not None} == DECLARED
    for when in DECLARED.values():
        offers.parse(when)
    for bad in ("has_rows:nothing", "kept:", "when:reminders", "reminders", ""):
        with pytest.raises(ValueError):
            offers.parse(bad)
    # the kinds the service reads are the kinds a tool can declare, and every kind is used
    assert {w.split(":", 1)[1] for w in DECLARED.values() if w.startswith("has_rows:")} <= set(offers.ROWS)
    assert set(offers.ROWS) - {w.split(":", 1)[1] for w in DECLARED.values()} == {
        "courses"
    }  # the Learn family
    assert {w.split(":", 1)[1] for w in DECLARED.values() if w.startswith("kept:")} == set(offers.KEPT)


def test_each_condition_offers_its_tool_and_withholds_it(monkeypatch: pytest.MonkeyPatch) -> None:
    nothing = offered(Situation(), monkeypatch)
    everything = offered(Situation(known=False), monkeypatch)  # a listing: no condition applies
    assert set(DECLARED) <= set(everything)
    assert not set(DECLARED) & set(nothing)  # nothing holds: not offered, not even found by the search
    for when in sorted(set(DECLARED.values())):
        here = offered(holding(when), monkeypatch)
        tools = {t for t, w in DECLARED.items() if w == when}
        assert tools <= set(here), when
        assert tools == set(here) - set(nothing), when  # and it brings no other tool
        # found by the search, not shown at once (the last research's findings are: the turn holds them)
        assert all(here[t] == ("loaded" if when == "kept:findings" else "search") for t in tools), when


def test_the_words_change_nothing_a_condition_decides(monkeypatch: pytest.MonkeyPatch) -> None:
    """The words that used to show a tool at once, with and without the state: the tool follows the state."""
    cases = {
        "annulla il promemoria per Anna": ("cancel_reminder", "reminders"),
        "cosa sto aspettando?": ("my_intentions", "intentions_open"),
        "a che punto ero?": ("resume_intention", "intentions_open"),
        "mostrami la nebbia": ("show_fog_of_war", "explore"),
        "che ore sono da Laura?": ("their_time", "people_zone"),
        "ho già spedito il pacco": ("storyline_progress", "storylines_open"),
        "sì, sono iscritto all'AIRE": ("note_aire", "aire_asked"),
        "prepara i documenti per il commercialista": ("accountant_package", "documents"),
        "sì, falli pure senza chiedermelo": ("accept_autonomy", "autonomy_proposal_pending"),
        "chiedimelo di nuovo": ("ask_again", "autonomy_raised"),
        "mostrami meteo": ("show_view", "views"),
    }
    for words, (tool, kind) in cases.items():
        assert tool not in offered(Situation(words), monkeypatch), words
        with_row = offered(Situation(words, rows=frozenset({kind})), monkeypatch)
        assert with_row[tool] == "search", words  # there, found by the search; never shown at once
        assert tool not in offered(Situation("che ore sono?"), monkeypatch)
        assert offered(Situation("che ore sono?", rows=frozenset({kind})), monkeypatch)[tool] == "search"


def _searched(situation: Situation, monkeypatch: pytest.MonkeyPatch, query: str) -> tuple[str, list[str]]:
    """What the tool search answers on this turn, and the tools the agent has registered."""
    from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
    from pydantic_ai.models.function import AgentInfo

    from tests.routing_situations import agent_for

    found: list[str] = []

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        returns = [p for m in messages for p in getattr(m, "parts", []) if isinstance(p, ToolReturnPart)]
        if not returns:
            return ModelResponse(parts=[ToolCallPart("search_tools", {"queries": [query]})])
        found.append(str(returns[0].content))
        return ModelResponse(parts=[TextPart("ok")])

    agent = agent_for(situation, monkeypatch, model)
    asyncio.run(agent.run("x"))
    registered = [n for t in agent.toolsets for n in getattr(t, "tools", {})]
    return found[0], registered


def test_a_held_back_tool_stays_registered_and_is_never_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tools are the same bytes on every turn (the cached prefix): a tool whose condition does not hold
    is still registered, but the search never finds it, nothing reveals it and the broker does not list it."""
    from pisa.brain.broker import broker_of

    said, registered = _searched(Situation(), monkeypatch, "cancel_reminder")
    assert "cancel_reminder" in registered and "cancel_reminder" not in said
    said, registered_after = _searched(
        Situation(rows=frozenset({"reminders"})), monkeypatch, "cancel_reminder"
    )
    assert "cancel_reminder" in said and registered_after == registered  # found once a reminder is open
    # the broker: not listed to code or to an MCP client, and refused when called
    from tests.routing_situations import agent_for

    agent = agent_for(Situation(), monkeypatch, lambda m, i: None)  # type: ignore[arg-type,return-value]
    broker = broker_of(agent)
    assert "cancel_reminder" not in broker.exposed("code") and "get_agenda" in broker.exposed("code")
    assert "cancel_reminder" not in {t.name for t in broker.list_tools()}
    assert "no such tool here" in asyncio.run(broker.call("cancel_reminder", {"what": "x"}))


def test_a_hint_line_is_given_only_for_a_tool_the_turn_offers(monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
    from pydantic_ai.models.function import AgentInfo

    from tests.routing_situations import agent_for

    def said(situation: Situation) -> str:
        seen: list[str] = []

        def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            seen.append(info.instructions or "")
            return ModelResponse(parts=[TextPart("ok")])

        asyncio.run(agent_for(situation, monkeypatch, model).run("x"))
        return seen[0]

    words = "che ore sono da Laura?"
    assert "their_time says it" not in said(Situation(words))  # nobody with a zone: the tool is not offered
    assert "their_time says it" in said(Situation(words, rows=frozenset({"people_zone"})))
    assert "their_time says it" in said(Situation(words, known=False))


def test_what_the_turn_keeps_decides_the_kept_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "my_drawing" not in offered(Situation("fammelo vedere più semplice"), monkeypatch)
    redraw = offered(Situation("fammelo vedere più semplice", drawing=True), monkeypatch)
    assert redraw["my_drawing"] == "search" and redraw["save_drawing"] == "search"
    # a tap in the drawing, the last research's findings, the notes they keep: shown at once, as before
    assert offered(Situation("", drawing=True, tapped=True), monkeypatch)["my_drawing"] == "loaded"
    assert offered(Situation("e il secondo?", findings=True), monkeypatch)["my_findings"] == "loaded"
    assert offered(Situation("note", notes=2), monkeypatch)["find_note"] == "loaded"
    assert "find_note" not in {t for t, v in offered(Situation("note"), monkeypatch).items() if v == "loaded"}
    # saving a view needs no sheet on the screen (what was said in words too): found by the search
    assert offered(Situation("salvala come meteo"), monkeypatch)["save_view"] == "search"


def test_the_learn_family_follows_the_courses(monkeypatch: pytest.MonkeyPatch) -> None:
    learn = {"learn_ask", "learn_sources"}
    words = "cosa dicono le fonti del corso?"
    assert not learn & set(offered(Situation(words), monkeypatch))  # no course: not on any words
    assert not learn & set(offered(Situation(words, known=False), monkeypatch))  # not known: not offered
    from tests.test_tool_definitions_snapshot import definitions

    assert {"learn_ask", "learn_sources"} <= {  # a listing of every tool lists them
        n.removeprefix("registered:") for n, _ in definitions("every_tool", monkeypatch)
    }
    assert learn <= set(offered(Situation("che ore sono?", rows=frozenset({"courses"})), monkeypatch))
    assert not learn & set(
        offered(Situation(words, rows=frozenset({"courses"}), without=("learn",)), monkeypatch)
    )


def test_a_family_is_offered_while_its_service_is_there(monkeypatch: pytest.MonkeyPatch) -> None:
    """The rows that were words with a feature gate: the research and the answers need places, the documents
    the autopilot, a setting the settings, a drawing the box."""
    research = {"map_search", "place_details", "open_at", "web_search", "read_page", "show_findings"}
    answers = {"shop_prices", "show_products", "events_on", "show_events", "table_slots"}
    here = offered(Situation("trovami una pizzeria"), monkeypatch)
    assert research | answers <= set(here)
    assert all(here[t] == "search" for t in answers)  # found by the search, not shown on a word
    gone = offered(Situation("trovami una pizzeria", without=("places",)), monkeypatch)
    assert not (research | answers) & set(gone)
    assert {"add_document", "list_documents"} <= set(here)
    assert not {"add_document", "list_documents"} & set(
        offered(Situation(without=("autopilot",)), monkeypatch)
    )
    assert "propose_setting_change" in here
    assert "propose_setting_change" not in offered(Situation(without=("settings",)), monkeypatch)
    assert "show_drawing" in offered(Situation("disegnami il mese"), monkeypatch)
    assert "show_drawing" not in offered(Situation("disegnami il mese", box=False), monkeypatch)
    assert "app_help" in here  # always there


def test_a_connector_or_an_extension_that_is_off_takes_its_tools_away(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pisa.domain import connectors, tools

    assert connectors.HEALTH_TOOLS | connectors.MONEY_TOOLS | connectors.ADMIN_TOOLS <= connectors.tools_off(
        {}
    )
    assert {"health_summary", "money_recent", "obligations"} & connectors.tools_off({"google": "on"}) == {
        "health_summary",
        "money_recent",
        "obligations",
    }
    assert "read_my_email" in connectors.tools_off({"google": "off"})
    assert "read_my_email" not in connectors.tools_off({"google": "on"})
    # a phone act needs the extension its client granted
    asked = {
        "prepare_message": "pisa.compose",
        "prepare_call": "pisa.call",
        "prepare_ride": "pisa.directions",
    }
    for tool, extension in asked.items():
        assert tools.phone_acts_withheld(["pisa.surface"]) >= {tool}
        assert tool not in tools.phone_acts_withheld([extension])
    assert {"prepare_table"} <= tools.phone_acts_withheld(["pisa.call"])
    assert "prepare_table" not in tools.phone_acts_withheld(["pisa.surface"])
    # and the turn drops them
    held = frozenset({"prepare_message", "health_summary"})
    got = offered(Situation(withheld=held), monkeypatch)
    assert not held & set(got) and {"prepare_call", "money_recent"} <= set(got)


# --- the eleven rules that stay on the words ---------------------------------------------

THE_ELEVEN = {
    "remember_at_place": ("ricordami quando sono da Esselunga di comprare il latte", "remember_at_place"),
    "close_day": ("chiudiamo", "close_day"),
    "wish_skill": ("vorrei che tu potessi dirmi la massima di domani", "wish_skill"),
    "note_hunch": ("stasera di nuovo sushi", "note_hunch"),
    "tell_the_team": ("segnalalo al team", "tell_the_team"),
    "show_sheet": ("fammi vedere un grafico delle spese", "show_sheet"),
    "keep_intention": ("ricordami di chiamare Anna", "keep_intention"),
    "set_task_country": ("questo si può fare ovunque", "set_task_country"),
    "remember_instruction": ("la prossima volta dimmelo prima", "remember_instruction"),
    "forget_instruction": ("dimentica quella delle tabelle", "forget_instruction"),
    "save_note": ("segnati che il codice del garage è nel cassetto", "save_note"),
}


def test_the_eleven_rules_offer_their_tool_on_their_words() -> None:
    assert set(routing_words.RULES) == set(THE_ELEVEN) and len(routing_words.RULES) == 11
    for rule, (words, tool) in THE_ELEVEN.items():
        assert routing_words.says(rule, words), rule
        assert tool in routing_words.tools_for(words), rule
        assert not routing_words.says(rule, "che ore sono?"), rule
    assert routing_words.tools_for("che ore sono?") == frozenset()
    # a place named keeps its note a place note
    assert "keep_intention" not in routing_words.tools_for(
        "ricordami quando sono da Esselunga di comprare il pane"
    )


def test_the_hint_lines_name_a_tool_the_turn_has() -> None:
    habit = "stasera di nuovo sushi, che buono"
    assert "note_hunch" in routing_words.hints(habit, {"note_hunch"})
    assert routing_words.hints(habit, set()) == ""
    assert "their_time" in routing_words.hints("che ore sono da Laura?", {"their_time"})
    assert routing_words.hints("che ore sono da Laura?", {"note_hunch"}) == ""


# --- the language ratchet ---------------------------------------------


def _ratchet() -> Any:
    spec = importlib.util.spec_from_file_location(
        "language_rules", CORE.parent / "scripts" / "ci" / "language_rules.py"
    )
    assert spec and spec.loader
    rules = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rules)
    return rules


# The one allowlist: the v0.1.8 remainder. Eleven rules, and the regexes with words they hold today.
ROUTING_WORDS_RULES = 11
ROUTING_WORDS_REGEXES = 6


def test_no_language_rules() -> None:
    """The routing code reads no word: no regex with letters in the conversation's routing functions, in the
    conditions (`domain/offers.py`) or in the service that reads the state. `routing_words.py` is the one
    exception, and it holds exactly eleven rules."""
    rules = _ratchet()
    code = [
        CORE / "pisa" / "brain" / "conversation.py",
        CORE / "pisa" / "brain" / "registry.py",
        CORE / "pisa" / "brain" / "tool_search.py",
        CORE / "pisa" / "domain" / "offers.py",
        CORE / "pisa" / "services" / "offers.py",
    ]
    assert rules.regex_sites(code) == []
    for module in code[3:]:
        assert "import re" not in module.read_text() and "from re " not in module.read_text()
    allowed = CORE / "pisa" / "brain" / "routing_words.py"
    assert len(routing_words.RULES) == ROUTING_WORDS_RULES
    assert len(rules.regex_sites([allowed])) == ROUTING_WORDS_REGEXES
    # tool_choice.py is gone (no alias), and the offers' own `offers()` names no rule module of its own
    assert not (CORE / "pisa" / "domain" / "tool_choice.py").exists()
    conversation = (CORE / "pisa" / "brain" / "conversation.py").read_text()
    assert "tool_choice" not in conversation and "routing_words" in conversation
    # the ratchet itself finds a word in a pattern and lets classes and ranges be
    assert not rules.has_letters(r"^\s*\d{1,2}[:.]") and rules.has_letters("prenota")


# --- the state the service reads ---------------------------------------------


def test_the_service_reads_which_kinds_of_row_exist(db: Any, test_database_url: str) -> None:
    from pisa.db.pool import open_pool
    from pisa.services.offers import OfferFacts

    async def rows(aire: bool = False) -> frozenset[str]:
        async def asked() -> bool:
            return aire

        pool = await open_pool(test_database_url, max_size=2)
        try:
            return await OfferFacts(pool, asked).rows()
        finally:
            await pool.close()

    assert asyncio.run(rows()) == frozenset()
    db.execute("INSERT INTO storyline (state) VALUES ('done')")
    assert asyncio.run(rows()) == frozenset()  # a closed storyline is no open one
    db.execute("INSERT INTO storyline (state) VALUES ('waiting')")
    db.execute(
        "INSERT INTO people (id, name, name_key, source, tz, created_at, updated_at) "
        "VALUES (gen_random_uuid(), 'Laura', 'laura', 'owner', 'Europe/London', now(), now())"
    )
    assert asyncio.run(rows(aire=True)) == {"storylines_open", "people_zone", "aire_asked"}
    db.execute("UPDATE people SET hidden = true")
    assert "people_zone" not in asyncio.run(rows())
