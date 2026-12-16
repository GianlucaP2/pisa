"""The turn situations the routing snapshot records, and what the model is offered in each.

A situation is the user's words and what is true of the turn (the rows that exist, a kept drawing, the last
research's findings, a sheet on the screen, a connector, a phone extension). `offered(situation)` builds the
real agent with stand-in services, makes the first request and returns every tool the request carries:
`loaded` (in front of the model at once) or `search` (found through `search_tools`). A tool not in the
request is not offered at all.
"""

import asyncio
import dataclasses
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from pisa.domain import offers
from tests.owner import owner_at

NOW = datetime(2026, 10, 20, 9, 30, tzinfo=UTC)


@dataclass(frozen=True)
class Situation:
    words: str = "che ore sono?"
    rows: frozenset[str] = frozenset()  # the kinds of row that hold at least one (`pisa.brain.offers.ROWS`)
    drawing: bool = False  # a drawing kept in the conversation
    tapped: bool = False  # the turn is a tap in that drawing
    findings: bool = False  # the last research's findings are kept
    sheet: bool = False  # a sheet is on the phone's screen
    views: tuple[str, ...] = ()  # the names of their saved views
    notes: int = 0  # how many notes they keep
    box: bool = True  # the drawing box is on
    known: bool = True  # the turn's rows are known (False: a listing, an eval; no condition applies)
    without: tuple[str, ...] = ()  # families this Pisa does not have (`ToolFamilies` fields)
    withheld: frozenset[str] = field(default_factory=frozenset)  # tools a connector or extension takes away
    executor: bool = False  # the executor is on (`run_plan` is registered; offered only in a clean turn)
    voice: bool = False  # a spoken turn (the talker's ask_brain): only the `voice` tier is loaded
    places_shown: bool = False  # the conversation's earlier turns showed places (a kept frame's place id)


def _row(*names: str) -> frozenset[str]:
    return frozenset(names)


# a turn that holds every condition a tool can declare: with every service, it is offered every tool
EVERYTHING = Situation(
    rows=frozenset(offers.ROWS), drawing=True, findings=True, sheet=True, notes=1, executor=True
)

# name -> situation. The first is the baseline every other one is compared with.
SITUATIONS: dict[str, Situation] = {
    "plain": Situation(),
    "plain_with_everything": Situation(
        rows=_row(
            "reminders",
            "intentions_open",
            "views",
            "documents",
            "storylines_open",
            "autonomy_proposal_pending",
            "autonomy_raised",
            "courses",
            "explore",
            "people_zone",
            "aire_asked",
        ),
        sheet=True,
        drawing=True,
        findings=True,
    ),
    # row 1, 17, 18: reminders and intentions
    "cancel_reminder_words": Situation("annulla il promemoria per Anna"),
    "cancel_reminder_words_and_a_reminder": Situation(
        "annulla il promemoria per Anna", rows=_row("reminders")
    ),
    "reminder_exists_plain_words": Situation(rows=_row("reminders")),
    "waiting_words": Situation("cosa sto aspettando?"),
    "waiting_words_and_intentions": Situation("cosa sto aspettando?", rows=_row("intentions_open")),
    "resume_words": Situation("a che punto ero?"),
    "resume_words_and_intentions": Situation("a che punto ero?", rows=_row("intentions_open")),
    "intentions_plain_words": Situation(rows=_row("intentions_open")),
    # rows 2, 3, 4, 21: connectors (a connector off withholds its tool, as `tools_off` does)
    "health_words": Situation("come ho dormito?"),
    "health_words_connector_off": Situation("come ho dormito?", withheld=frozenset({"health_summary"})),
    "money_words": Situation("quanto ho speso questo mese?"),
    "obligations_words": Situation("ho scadenze questo mese?"),
    "email_words": Situation("cosa dice la mail di Marco?"),
    "email_words_google_off": Situation(
        "cosa dice la mail di Marco?", withheld=frozenset({"read_my_email", "search_my_email"})
    ),
    # rows 6, 9, 13, 14: the phone's extensions
    "message_words": Situation("scrivi a Marco su WhatsApp che arrivo alle 9"),
    "message_words_no_extension": Situation(
        "scrivi a Marco su WhatsApp che arrivo alle 9", withheld=frozenset({"prepare_message"})
    ),
    "call_words": Situation("chiama il dentista"),
    "call_words_no_extension": Situation("chiama il dentista", withheld=frozenset({"prepare_call"})),
    "ride_words": Situation("chiamami un Uber per l'aeroporto"),
    "table_words": Situation("prenota un tavolo per due"),
    # rows 10, 15, 16: the residency count (no row says it has data: found by the search), the maps
    "residency_words": Situation("quanti giorni sono stato in Italia quest'anno?"),
    "fog_words": Situation("mostrami la nebbia"),
    "fog_words_and_places": Situation("mostrami la nebbia", rows=_row("explore")),
    "map_of_life_words": Situation("la mappa della mia vita"),
    "map_of_life_words_and_places": Situation("la mappa della mia vita", rows=_row("explore")),
    # row 12: someone's hour
    "their_time_words": Situation("che ore sono da Laura?"),
    "their_time_words_and_zone": Situation("che ore sono da Laura?", rows=_row("people_zone")),
    # rows 19, 20: the app, a setting
    "open_app_words": Situation("aprimi Oggi"),
    "setting_words": Situation("il riepilogo alle 7"),
    # rows 22, 23: answers and research
    "price_words": Situation("dove le compro al prezzo migliore?"),
    "events_words": Situation("cosa c'è stasera a Roma?"),
    "slots_words": Situation("c'è posto stasera da Fittizia?"),
    "research_words": Situation("trovami una pizzeria vicino a casa"),
    # rows 24, 40: findings and the kept drawing
    "findings_kept": Situation("e il secondo?", findings=True),
    "redraw_words_no_drawing": Situation("ridisegnalo"),
    "redraw_words_drawing_kept": Situation("ridisegnalo", drawing=True),
    "save_drawing_words_drawing_kept": Situation("salvalo come meteo", drawing=True),
    "drawing_tapped": Situation("", drawing=True, tapped=True),
    "drawing_plain_words_drawing_kept": Situation(drawing=True),
    "drawing_words_box_on": Situation("disegnami il mio mese"),
    "drawing_words_box_off": Situation("disegnami il mio mese", box=False),
    # rows 25, 26: documents
    "document_words": Situation("aggiungi la scadenza della carta d'identità: marzo 2027"),
    "accountant_words": Situation("prepara i documenti per il commercialista"),
    "accountant_words_and_documents": Situation(
        "prepara i documenti per il commercialista", rows=_row("documents")
    ),
    # row 27: the app's help
    "help_words": Situation("cosa fa il pulsante in alto a sinistra?"),
    # row 28: Learn
    "course_words": Situation("cosa dicono le fonti del corso?"),
    "course_words_and_courses": Situation("cosa dicono le fonti del corso?", rows=_row("courses")),
    "courses_plain_words": Situation(rows=_row("courses")),
    # row 30, 31: a storyline, AIRE
    "storyline_words": Situation("ho già spedito il pacco"),
    "storyline_words_and_storyline": Situation("ho già spedito il pacco", rows=_row("storylines_open")),
    "aire_words": Situation("sì, sono iscritto all'AIRE"),
    "aire_words_and_question": Situation("sì, sono iscritto all'AIRE", rows=_row("aire_asked")),
    # row 32: save a view
    "save_view_words": Situation("salvala come meteo"),
    "save_view_words_sheet_on_screen": Situation("salvala come meteo", sheet=True),
    # row 35, 36: autonomy
    "autonomy_yes_words": Situation("sì, falli pure senza chiedermelo"),
    "autonomy_yes_words_and_proposal": Situation(
        "sì, falli pure senza chiedermelo", rows=_row("autonomy_proposal_pending")
    ),
    "ask_again_words": Situation("chiedimelo di nuovo"),
    "ask_again_words_and_raised": Situation("chiedimelo di nuovo", rows=_row("autonomy_raised")),
    # row 39: a view named
    "view_named": Situation("mostrami meteo", views=("meteo",)),
    "view_named_and_views": Situation("mostrami meteo", views=("meteo",), rows=_row("views")),
    # the rules that stay (cut item 5): they must offer exactly what they offered
    "place_note_words": Situation("ricordami quando sono da Esselunga di comprare il bagnoschiuma"),
    "close_day_words": Situation("chiudiamo"),
    "wish_words": Situation("vorrei che tu potessi dirmi la massima di domani a Roma"),
    "hunch_words": Situation("stasera di nuovo sushi"),
    "team_words": Situation("segnalalo al team"),
    "sheet_words": Situation("fammi vedere un grafico delle spese"),
    "intention_words": Situation("ricordami di chiamare Anna"),
    "country_words": Situation("questo si può fare ovunque"),
    "instruction_keep_words": Situation("la prossima volta dimmelo prima"),
    "instruction_forget_words": Situation("dimentica quella delle tabelle"),
    "note_words": Situation("segnati che il codice del garage è nel cassetto"),
    "notes_kept": Situation(notes=2),
}


def _services() -> Any:
    s = MagicMock(timezone="Europe/Rome")
    s.skill_names = AsyncMock(return_value=[])
    s.paired = AsyncMock(return_value=False)
    s.names = AsyncMock(return_value=[])
    return s


def first_request(situation: Situation, monkeypatch: Any) -> tuple[Any, AgentInfo, str]:
    """The turn's agent, the first model request's info, and the fixed instructions that request carries."""
    seen: list[tuple[AgentInfo, str]] = []

    def capture(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        parts = info.model_request_parameters.instruction_parts or []
        seen.append((info, "\n\n".join(p.content for p in parts if not p.dynamic)))
        return ModelResponse(parts=[TextPart(content="ok")])

    agent = agent_for(situation, monkeypatch, capture)
    asyncio.run(agent.run(situation.words or "x"))
    return agent, *seen[0]


def offered(situation: Situation, monkeypatch: Any) -> dict[str, str]:
    """Every tool the first request carries on this turn: name -> `loaded` or `search`."""
    from pisa.brain.broker import broker_of

    agent, info, _ = first_request(situation, monkeypatch)
    loaded = {t.name for t in info.function_tools if not t.defer_loading}
    registered = set(broker_of(agent).specs())  # a tool whose condition does not hold is not one
    return {n: "loaded" if n in loaded else "search" for n in sorted(registered)}


def agent_for(situation: Situation, monkeypatch: Any, model: Any) -> Any:
    """The turn's agent, built on this situation with stand-in services; `model` is a function model's (or a
    model)."""
    from pisa.brain.conversation import ToolFamilies, TurnContext, build_agent, families
    from pisa.brain.drawing_tools import DrawingTurn
    from pisa.brain.executor import Executor
    from pisa.brain.executor_stamp import worker_binary
    from pisa.brain.present_tools import Presenter, Shown
    from pisa.brain.profile_tools import ProfileTurn
    from pisa.brain.research_turn import ResearchTurn
    from pisa.domain import experimental

    monkeypatch.setenv("PISA_DRAWING_BOX", "on" if situation.box else "off")
    s = _services()
    s.names = AsyncMock(return_value=list(situation.views))

    async def noop(_: Any) -> bool:
        return True

    async def kept_note(_: str) -> None:
        return None

    async def app_action(target: str, ident: str | None) -> str:
        return "ok"

    async def glyph_matrix(program: Any) -> bool:
        return True

    research = ResearchTurn(lang="it-IT", prompt_chars=0)
    if situation.findings:
        research.earlier, research.earlier_at = {"shown": [], "pages": []}, "14:05"
    drawing = DrawingTurn(
        lang="it-IT",
        words=situation.words,
        origin="drawing" if situation.tapped else "words",
        kept={"basis": "knowledge"} if situation.drawing else None,
    )
    held = ProfileTurn(words=situation.words, lang="it-IT")
    held.notes = situation.notes
    services = ToolFamilies(data=s, places=s, events=s, actions=s, calendar_batch=s, profile=s, views=s,
        spaces=s, trips=s, people=s, rituals=(s, s), autopilot=s, handoffs=s, money=s, public=(s, s), world=s,
        explore=s, sources=s, loops=s, memoria=s, learn=s, night=s, memory=s, settings=s,
        executor=Executor(worker_binary()) if situation.executor else None)  # fmt: skip
    presenter = Presenter(
        device=None, words=situation.words, lang="it-IT", today=NOW.date(),
        objects={"sheet:1": Shown("sheet", 0, "it-IT")} if situation.sheet else {},
    )  # fmt: skip
    extra: dict[str, Any] = {}
    if situation.known and "rows" in {f.name for f in dataclasses.fields(TurnContext)}:
        extra["rows"] = situation.rows
    if situation.places_shown:
        extra["places_shown"] = True
    enabled = experimental.ALL
    held_families = {**families(services, enabled), **dict.fromkeys(situation.without)}
    context = TurnContext(
        **held_families,
        owner=owner_at(clock=lambda: NOW),
        clock=lambda: NOW,
        compose=noop,
        call=noop,
        research=research,
        decided=s,
        defer=True,
        voice=situation.voice,
        team=kept_note,
        drawing=drawing,
        profile_turn=held,
        withheld=situation.withheld | experimental.tools_off(enabled),
        app_action=app_action,
        glyph_matrix=glyph_matrix,  # an app that negotiated core:4
        screen=lambda: presenter,
        **extra,
    )
    from pydantic_ai.models import Model

    return build_agent(model if isinstance(model, Model) else FunctionModel(model), context)


def record(monkeypatch: Any) -> dict[str, Any]:
    """The routing snapshot: the baseline's full listing, then each other situation's difference from it."""
    runs = {name: offered(s, monkeypatch) for name, s in SITUATIONS.items()}
    base = runs["plain"]
    out: dict[str, Any] = {
        "plain": {
            "loaded": sorted(n for n, v in base.items() if v == "loaded"),
            "search": sorted(n for n, v in base.items() if v == "search"),
        }
    }
    for name, run in runs.items():
        if name == "plain":
            continue
        diff = {}
        for tool in sorted(set(base) | set(run)):
            before, after = base.get(tool, "absent"), run.get(tool, "absent")
            if before != after:
                diff[tool] = f"{before} -> {after}"
        out[name] = diff
    return out
