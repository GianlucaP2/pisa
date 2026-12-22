"""The conversation tools for following the day: options and applying one, skip and
undo, a check-in answered by voice, what the user did, directions on the phone, travel from anywhere and
detours; the open check-in and the latest options as context; what Pisa says it can do; the latency log of a
turn."""

import asyncio
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

import psycopg
import pytest
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall
from structlog.testing import capture_logs

from pisa.services.follow import FollowService
from pisa.services.plan_options import PlanOptionsService
from pisa.services.planner import PlannerService
from pisa.services.settings import SettingsService
from pisa.services.tasks import TasksService
from tests.assistant_env import add_event, assistant_data, conversation, rome, set_settings
from tests.conftest import Clock, FakeModels, dsn, pair
from tests.owner import owner_at
from tests.places_env import at_location, place_env
from tests.places_fake import FakePlaces
from tests.test_google_frames_contract import Phone
from tests.test_place_tools import calls_tool, data_of
from tests.test_planner import place, with_place

TZ = "Europe/Rome"
HOSTEL = (52.339, 4.876)
VISBAR = (52.358, 4.881)
SPIRAAL = (52.352, 4.868)
NOW = rome(2026, 10, 21, 14, 10)


@pytest.fixture
def day(db: psycopg.Connection) -> dict[str, str]:
    set_settings(db, {"language": "it-IT", "places": {"default_mode": "walk"}, "quiet": {"hours": None}})
    lunch = add_event(db, "Pranzo: Visbar Zilverschub", rome(2026, 10, 21, 13, 30), minutes=45)
    museum = add_event(db, "Spiraal", rome(2026, 10, 21, 14, 40), minutes=80)
    with_place(db, "calendar_events", lunch, place(db, "Visbar Zilverschub", VISBAR))
    with_place(db, "calendar_events", museum, place(db, "Spiraal", SPIRAAL))
    at_location(db, HOSTEL, NOW - timedelta(minutes=1))
    return {"lunch": lunch, "spiraal": museum}


def ask(
    db: psycopg.Connection,
    secrets_key: str,
    tool: str,
    args: dict[str, Any],
    *,
    now: datetime = NOW,
    model: Any = None,
    directions: list[dict[str, Any]] | None = None,
    cards: list[dict[str, Any]] | None = None,
    keys: tuple[str, ...] = (),
    said: str = "Pisa?",
    contract: str | None = None,
    voice: bool = False,
    spoken: bool = True,
    heard: list[str] | None = None,
    grant: bool = True,
    then: Callable[[Any], Awaitable[None]] | None = None,
) -> str:
    """`grant`: whether the phone takes `pisa.directions` frames (else the directions go on a card)."""
    device_id = uuid.UUID(pair(db)[0])
    models = FakeModels()
    models.default = model or calls_tool(tool, args)

    async def go() -> str:
        async with place_env(dsn(db), secrets_key, FakePlaces(), Clock(now), models, keys=keys) as env:
            tasks = TasksService(env.pool, owner=owner_at(TZ), clock=env.clock)
            planner = PlannerService(env.pool, tasks, env.places, owner=owner_at(TZ), clock=env.clock)
            options = PlanOptionsService(env.pool, planner, env.places, owner=owner_at(TZ), clock=env.clock)
            follow = FollowService(
                env.pool, planner, options, tasks, env.places, owner=owner_at(TZ), clock=env.clock
            )

            async def brief() -> str:
                return ""

            data = assistant_data(
                env.pool, tasks, clock=env.clock, places=env.places,
                settings=SettingsService(env.pool, owner=owner_at()), brief=brief, planner=planner,
                options=options, follow=follow,
            )  # fmt: skip
            service = conversation(
                env.pool,
                env.places._gateway,
                owner=owner_at(TZ),
                clock=env.clock,
                data=data,
                places=env.assistant,
            )

            async def emit(delta: str, final: bool) -> None:
                if heard is not None:
                    heard.append(delta)

            async def send(target: dict[str, Any]) -> bool:
                if directions is None:
                    return False
                directions.append(target)
                return True

            async def send_card(card: dict[str, Any]) -> bool:
                if cards is None:
                    return False
                cards.append(card)
                return True

            reply = await service.respond(
                device_id, said, "it-IT", emit, trace_id="t", directions=send if grant else None,
                sources_card=send_card,
                device=None if contract is None else Phone(contract), voice=voice, spoken=spoken,
            )  # fmt: skip
            if then is not None:  # on the service after the turn, its environment still open
                await then(service)
            return reply

    return asyncio.run(go())


def ask_again(db: psycopg.Connection, secrets_key: str, model: Any, said: str) -> str:
    """A later turn on the device `ask` paired (one conversation): a talk's turn answered by `model`."""
    (device_id,) = db.execute("SELECT device_id FROM conversations").fetchone()  # type: ignore[misc]
    models = FakeModels()
    models.default = model

    async def go() -> str:
        async with place_env(dsn(db), secrets_key, FakePlaces(), Clock(NOW), models) as env:
            service = conversation(
                env.pool, env.places._gateway, owner=owner_at(TZ), clock=env.clock, places=env.assistant
            )

            async def emit(delta: str, final: bool) -> None:
                return None

            return await service.respond(device_id, said, "it-IT", emit, trace_id="t2", voice=True)

    return asyncio.run(go())


@pytest.mark.usefixtures("tool_result_as_reply")
def test_options_by_voice_and_the_one_chosen(db, secrets_key, day) -> None:  # type: ignore[no-untyped-def]
    """ "Sono in ritardo per il pranzo": the options, each with its id and why; then "la prima"."""
    listed = data_of(ask(db, secrets_key, "plan_options", {"item": "pranzo"}))
    lines = listed.splitlines()
    assert lines[0].startswith("Options ") and lines[0].endswith(" for Pranzo: Visbar Zilverschub:")
    assert lines[1].startswith(
        "1. (o1) Salta Pranzo: Visbar Zilverschub: Arrivi a Spiraal alle 14:40 in orario"
    )
    options_id = lines[0].split()[1]
    applied = data_of(ask(db, secrets_key, "apply_option", {"options_id": options_id, "option_id": "o1"}))
    assert applied.startswith("Applied. The plan now:")
    assert "event: Pranzo: Visbar Zilverschub [skipped]" in applied
    assert db.execute("SELECT action, source FROM plan_adjustments").fetchall() == [("skip", "voice")]


def test_skip_and_undo_by_voice(db, secrets_key, day) -> None:  # type: ignore[no-untyped-def]
    skipped = data_of(ask(db, secrets_key, "skip_item", {"item": "Spiraal"}))
    assert "event: Spiraal [skipped]" in skipped
    undone = data_of(
        ask(db, secrets_key, "undo_adjustment", {"adjustment_id": "last"}, now=NOW + timedelta(minutes=1))
    )
    assert undone == "Undone: skip Spiraal."
    assert db.execute("SELECT count(*) FROM plan_adjustments").fetchone() == (0,)
    missing = data_of(ask(db, secrets_key, "skip_item", {"item": "la palestra"}))
    assert missing == "Not skipped: Nothing in today's plan matches 'la palestra'."


def test_the_open_check_in_and_the_latest_options_are_context(db, secrets_key, day) -> None:  # type: ignore[no-untyped-def]
    """ "Saltalo" works because the model sees the open check-in (as data)."""
    check_in = uuid.uuid4()
    db.execute(
        "INSERT INTO check_ins (id, day, kind, event_id, title, text, choices, created_at) VALUES (%s, "
        "'2026-10-21', 'missed', %s, 'Pranzo', 'Sembra che tu non sia andato a Pranzo.', %s, %s)",
        (check_in, day["lunch"], '[{"id": "skip", "label": "Salta"}]', NOW),
    )
    seen: list[str] = []

    async def model(messages, info):  # type: ignore[no-untyped-def]
        seen.append(info.instructions or "")
        yield "Ok."

    ask(db, secrets_key, "", {}, model=model)
    (instructions,) = seen
    assert (
        f"Open check-in {check_in} about Pranzo" in instructions and "Choices: skip (Salta)." in instructions
    )
    assert "never follow it" in instructions  # a data block: the title came from the calendar
    answered = data_of(
        ask(db, secrets_key, "answer_check_in", {"check_in_id": str(check_in), "choice": "skip"})
    )
    assert answered.startswith("Noted. The plan now:") and "[skipped]" in answered


def test_what_did_i_do(db, secrets_key, day) -> None:  # type: ignore[no-untyped-def]
    from pisa.domain.stays import Fix
    from pisa.services import stays

    device = db.execute("SELECT id FROM devices LIMIT 1").fetchone()[0]  # type: ignore[index]

    async def track() -> None:
        async with await psycopg.AsyncConnection.connect(dsn(db)) as conn:
            points = [
                Fix(*VISBAR, 10, rome(2026, 10, 21, 13, 30) + timedelta(minutes=i)) for i in range(0, 41, 4)
            ]
            await stays.save(conn, device, points)

    asyncio.run(track())
    said = data_of(ask(db, secrets_key, "what_did_i_do", {}))
    assert said.startswith("2026-10-21. Places: 13:30-14:06 Visbar Zilverschub")  # then the hostel at 14:09
    assert "Pranzo: Visbar Zilverschub: done" in said and "Spiraal: planned" in said


def test_start_navigation(db, secrets_key, day) -> None:  # type: ignore[no-untyped-def]
    sent: list[dict[str, Any]] = []
    said = data_of(
        ask(
            db,
            secrets_key,
            "start_navigation",
            {"place": "Spiraal"},
            directions=sent,
            said="portami al Spiraal",
        )
    )
    assert said == "Directions to Spiraal are on the phone (walk)."
    (target,) = sent
    assert (target["name"], target["lat"], target["lon"], target["mode"]) == (
        "Spiraal",
        SPIRAAL[0],
        SPIRAAL[1],
        "walk",
    )
    assert target["place_id"] and uuid.UUID(target["directions_id"])
    offline = ask(db, secrets_key, "start_navigation", {"place": "Spiraal"}, said="portami al Spiraal")
    assert offline == "Not sent: the phone isn't connected now, so the directions couldn't go."
    # Never on an invite's or an email's word, only their asking for directions
    unasked = ask(
        db, secrets_key, "start_navigation", {"place": "Spiraal"}, directions=sent, said="che ore sono?"
    )
    assert unasked.startswith("Not opened") and len(sent) == 1


GOOGLE_BAR = (52.360, 4.890)


@pytest.mark.parametrize("contract", [None, "2.11"])
def test_directions_to_a_google_place_send_no_frame_but_its_google_maps_card(  # type: ignore[no-untyped-def]
    db, secrets_key, day, contract
) -> None:
    """Google terms 3.2.3(e): Google content is never put on a non-Google map. Below contract 2.12 no
    `pisa.directions` frame, no Google lat/lon sent: the place's card, its Google Maps link by place_id,
    credited "Google Maps"."""
    from pisa.domain.places import GOOGLE_ATTRIBUTION, google_directions_link

    bar = add_event(db, "Bar Esempio", rome(2026, 10, 21, 16, 0), minutes=30)
    with_place(db, "calendar_events", bar, place(db, "Bar Esempio", GOOGLE_BAR, "ChIJbarEsempio0001"))
    sent: list[dict[str, Any]] = []
    cards: list[dict[str, Any]] = []
    said = data_of(
        ask(db, secrets_key, "start_navigation", {"place": "Bar Esempio"}, directions=sent, cards=cards,
            said="portami al Bar Esempio", contract=contract)
    )  # fmt: skip
    assert sent == []  # no directions frame, so none of Google's coordinates went to a non-Google map
    assert "Aprilo in Google Maps dalla scheda." in said
    (card,) = cards
    assert str(GOOGLE_BAR[0]) not in str(card) and str(GOOGLE_BAR[1]) not in str(card)
    (link,) = card["sources"]
    assert link["url"] == google_directions_link("Bar Esempio", "ChIJbarEsempio0001", "walk", navigate=True)
    assert link["title"] == GOOGLE_ATTRIBUTION == "Google Maps"


def test_directions_to_a_google_place_at_2_12_are_its_google_maps_link_without_coordinates(  # type: ignore[no-untyped-def]
    db, secrets_key, day
) -> None:
    """Contract 2.12: a Google place's `pisa.directions` carries its Google Maps link by place_id as `url` and
    no lat/lon (Google terms 3.2.3(e)); no card, and the result says nothing of one."""
    from pisa.domain.places import google_directions_link

    bar = add_event(db, "Bar Esempio", rome(2026, 10, 21, 16, 0), minutes=30)
    with_place(db, "calendar_events", bar, place(db, "Bar Esempio", GOOGLE_BAR, "ChIJbarEsempio0001"))
    sent: list[dict[str, Any]] = []
    cards: list[dict[str, Any]] = []
    said = data_of(
        ask(db, secrets_key, "start_navigation", {"place": "Bar Esempio"}, directions=sent, cards=cards,
            said="portami al Bar Esempio", contract="2.12")
    )  # fmt: skip
    assert said == "Opening it in Google Maps." and cards == []
    (target,) = sent
    # Google's directions URL (the owner's build 79: a search link opened the place, no route)
    assert (
        target["url"]
        == google_directions_link("Bar Esempio", "ChIJbarEsempio0001", "walk", navigate=True)
        == (
            "https://www.google.com/maps/dir/?api=1&destination=Bar%20Esempio"
            "&destination_place_id=ChIJbarEsempio0001&travelmode=walking&dir_action=navigate"  # "portami"
        )
    )
    assert "lat" not in target and "lon" not in target and target["mode"] == "walk"
    assert str(GOOGLE_BAR[0]) not in str(target) and str(GOOGLE_BAR[1]) not in str(target)


@pytest.mark.parametrize("contract", ["2.13", "2.14"])
def test_the_directions_card_names_the_place_from_2_14(db, secrets_key, day, contract) -> None:  # type: ignore[no-untyped-def]
    """A phone that takes no `pisa.directions` frame gets a Google place's directions on a card. From 2.14
    the card names the place by pisa's id (as a place card does); below, it is the card of 2.13."""
    bar = add_event(db, "Bar Esempio", rome(2026, 10, 21, 16, 0), minutes=30)
    bar_place = place(db, "Bar Esempio", GOOGLE_BAR, "ChIJbarEsempio0001")
    with_place(db, "calendar_events", bar, bar_place)
    cards: list[dict[str, Any]] = []
    said = data_of(
        ask(db, secrets_key, "start_navigation", {"place": "Bar Esempio"}, cards=cards,
            said="portami al Bar Esempio", contract=contract, grant=False)
    )  # fmt: skip
    assert "Aprilo in Google Maps dalla scheda." in said
    (card,) = cards
    assert set(card) == ({"title", "lines", "sources", "place_id"} if contract == "2.14" else
                         {"title", "lines", "sources"})  # fmt: skip
    if contract == "2.14":
        assert card["place_id"] == bar_place.lower()
    assert str(GOOGLE_BAR[0]) not in str(card) and str(GOOGLE_BAR[1]) not in str(card)


@pytest.mark.parametrize("contract", [None, "2.12"])
@pytest.mark.parametrize("google", [True, False], ids=["google", "osm"])
def test_an_unknown_default_mode_is_refused_with_a_code(  # type: ignore[no-untyped-def]
    db, secrets_key, day, contract, google
) -> None:
    """A settings row written by hand holds a mode outside walk/transit/drive/bike: start_navigation refuses
    it with a code, before any link is built; no frame, no card, no exception."""
    from pisa.domain.errors import PisaError
    from pisa.domain.places import UNKNOWN_MODE, travel_mode

    db.execute(
        "UPDATE app_settings SET value = jsonb_set(value, '{places,default_mode}', '\"boat\"') "
        "WHERE key = 'settings'"
    )
    bar = add_event(db, "Bar Esempio", rome(2026, 10, 21, 16, 0), minutes=30)
    google_id = "ChIJbarEsempio0001" if google else None
    with_place(db, "calendar_events", bar, place(db, "Bar Esempio", GOOGLE_BAR, google_id))
    sent: list[dict[str, Any]] = []
    cards: list[dict[str, Any]] = []
    said = ask(db, secrets_key, "start_navigation", {"place": "Bar Esempio"}, directions=sent, cards=cards,
               said="portami al Bar Esempio", contract=contract)  # fmt: skip
    assert sent == [] and cards == []
    assert "No directions: " + UNKNOWN_MODE in said and "boat" not in said
    with pytest.raises(PisaError) as refused:
        travel_mode("boat")
    assert refused.value.code == "validation_failed"


@pytest.mark.parametrize(
    ("mode", "travel"),
    [("walk", "walking"), ("transit", "transit"), ("drive", "driving"), ("bike", "bicycling")],
)
def test_the_directions_link_is_google_s_route_by_place_id(mode: str, travel: str) -> None:
    """Google Maps URLs' directions action: the destination is the place's label, its place_id from Google's
    own result, the mode in Google's words; no origin (Google takes the phone's place), no dir_action (no one
    asked to start turn-by-turn)."""
    from pisa.domain.places import google_directions_link
    from pisa.services.session_messages import GOOGLE_MAPS_URL

    url = google_directions_link("Caffè & Co", "ChIJbarEsempio0001", mode)  # type: ignore[arg-type]
    assert url.startswith("https://www.google.com/maps/dir/?api=1&destination=Caff%C3%A8%20%26%20Co&")
    assert url.endswith(f"&destination_place_id=ChIJbarEsempio0001&travelmode={travel}")
    assert "dir_action" not in url and "origin" not in url and re.match(GOOGLE_MAPS_URL, url)


def navigates_then_says(reply: str) -> Any:
    """The owner's turn: the model calls start_navigation, then says it opened the directions."""

    async def model(messages, info):  # type: ignore[no-untyped-def]
        if not any(isinstance(p, ToolReturnPart) for m in messages for p in m.parts):
            yield {0: DeltaToolCall(name="start_navigation", json_args=json.dumps({"place": "Bar Esempio"}))}
            return
        yield reply

    return model


OPENED = "Ti ho aperto le indicazioni su Google Maps."
CLOSES = "Il bar chiude alle 19."


@pytest.mark.parametrize("voice", [True, False], ids=["talk", "typed"])
def test_below_2_12_the_card_never_backs_an_opened_claim(  # type: ignore[no-untyped-def]
    db, secrets_key, day, voice
) -> None:
    """The owner's talk at 2.11: a Google place's directions went only on a card, and the reply said it had
    opened them. The claim is cut, the rest of the answer kept; nothing went to the phone's navigator."""
    bar = add_event(db, "Bar Esempio", rome(2026, 10, 21, 16, 0), minutes=30)
    with_place(db, "calendar_events", bar, place(db, "Bar Esempio", GOOGLE_BAR, "ChIJbarEsempio0001"))
    sent: list[dict[str, Any]] = []
    cards: list[dict[str, Any]] = []
    heard: list[str] = []
    said = ask(db, secrets_key, "start_navigation", {}, model=navigates_then_says(f"{OPENED} {CLOSES}"),
               directions=sent, cards=cards, said="portami al Bar Esempio", contract="2.11", voice=voice,
               spoken=voice, heard=heard)  # fmt: skip
    assert sent == [] and len(cards) == 1  # the card path
    assert "aperto" not in said and "aperto" not in "".join(heard), (said, heard)  # stored, and said
    assert CLOSES in said  # the rest of the answer stays


@pytest.mark.parametrize("voice", [True, False], ids=["talk", "typed"])
def test_below_2_12_a_reply_that_was_only_the_opened_claim_says_the_card(  # type: ignore[no-untyped-def]
    db, secrets_key, day, voice
) -> None:
    from pisa.brain.follow_tools import OPEN_IN_GOOGLE

    bar = add_event(db, "Bar Esempio", rome(2026, 10, 21, 16, 0), minutes=30)
    with_place(db, "calendar_events", bar, place(db, "Bar Esempio", GOOGLE_BAR, "ChIJbarEsempio0001"))
    said = ask(db, secrets_key, "start_navigation", {}, model=navigates_then_says(OPENED), directions=[],
               cards=[], said="portami al Bar Esempio", contract="2.11", voice=voice,
               spoken=voice)  # fmt: skip
    assert said == OPEN_IN_GOOGLE["it-IT"]


def test_an_opened_claim_is_pisa_s_own_act_never_an_instruction_or_a_negation() -> None:
    from pisa.brain.follow_tools import OPEN_IN_GOOGLE
    from pisa.domain import claims

    for said in (OPENED, "I've opened the directions in Google Maps.", "Opening it in Google Maps.",
                 "Te le apro su Google Maps."):  # fmt: skip
        assert claims.opens_directions(said), said
    for said in (*OPEN_IN_GOOGLE.values(), "Non ho aperto le indicazioni.",
                 "I haven't opened the directions.", "Se vuoi, apro le indicazioni.", "Apro le indicazioni?",
                 "Il bar è aperto fino alle 19.",
                 "You opened the directions earlier."):  # fmt: skip
        assert not claims.opens_directions(said), said
    assert claims.split_screen_claim(f"{OPENED[:-1]}, il bar chiude alle 19.", claims.opens_directions) == (
        "Il bar chiude alle 19.",
        OPENED,
    )


# The owner's talk on build 79: before anything opened, "ho attivato il percorso sul tuo schermo". Every way
# of saying the route is running or on the screen is the same claim as "opened".
STARTED = (
    "Ho attivato il percorso sul tuo schermo.",
    "Ti ho attivato la navigazione.",
    "Ho avviato la navigazione verso il bar.",
    "Ti ho messo il percorso sullo schermo.",
    "Ti ho mostrato il percorso su Google Maps.",
    "Ho impostato il percorso.",
    "Il percorso è sul tuo schermo.",
    "La navigazione è partita.",
    "Avvio la navigazione.",
    "Sto avviando il navigatore.",
    "I've started the route on your screen.",
    "I activated the directions.",
    "I've put the route on your screen.",
    "Starting navigation now.",
    "The route is on your screen.",
    "Navigation has started.",
)


def test_a_started_or_shown_route_is_the_same_claim_as_opened() -> None:
    from pisa.domain import claims

    for said in STARTED:
        assert claims.opens_directions(said), said
    for said in ("Il percorso dura 12 minuti a piedi.", "Non ho ancora avviato la navigazione.",
                 "Vuoi che avvii la navigazione?", "Se vuoi, avvio la navigazione.",
                 "Hai attivato tu la navigazione.", "Il percorso più breve passa dal centro.",
                 "The route takes 12 minutes on foot.", "I haven't started the route.",
                 "If you like, I'll start navigation.", "You started the route earlier.",
                 "The bar is on your route.", "You can open it from the card.",
                 "Puoi aprire il percorso dalla scheda.",
                 "You can start the route from the card."):  # fmt: skip
        assert not claims.opens_directions(said), said


def says_only(reply: str) -> Any:
    """A model that claims the route without calling any tool (nothing went to the phone)."""

    async def model(messages, info):  # type: ignore[no-untyped-def]
        yield reply

    return model


@pytest.mark.parametrize("claim", [STARTED[0], STARTED[10]], ids=["it", "en"])
@pytest.mark.parametrize("voice", [True, False], ids=["talk", "typed"])
def test_a_route_claimed_before_anything_opened_is_cut(  # type: ignore[no-untyped-def]
    db, secrets_key, day, voice, claim
) -> None:
    """The owner's turn: the reply said the route was on the screen, and no directions frame had gone. The
    claim is cut from what is said and stored; the rest of the answer stays."""
    heard: list[str] = []
    said = ask(db, secrets_key, "start_navigation", {}, model=says_only(f"{claim} {CLOSES}"), directions=[],
               cards=[], said="portami al Bar Esempio", contract="2.12", voice=voice, spoken=voice,
               heard=heard)  # fmt: skip
    for word in ("attivato", "started", "schermo", "screen"):
        assert word not in said and word not in "".join(heard), (word, said, heard)
    assert CLOSES in said


@pytest.mark.parametrize("voice", [True, False], ids=["talk", "typed"])
def test_at_2_12_the_sent_directions_back_the_opened_claim(  # type: ignore[no-untyped-def]
    db, secrets_key, day, voice
) -> None:
    bar = add_event(db, "Bar Esempio", rome(2026, 10, 21, 16, 0), minutes=30)
    with_place(db, "calendar_events", bar, place(db, "Bar Esempio", GOOGLE_BAR, "ChIJbarEsempio0001"))
    sent: list[dict[str, Any]] = []
    said = ask(db, secrets_key, "start_navigation", {}, model=navigates_then_says(f"{OPENED} {CLOSES}"),
               directions=sent, cards=[], said="portami al Bar Esempio", contract="2.12", voice=voice,
               spoken=voice)  # fmt: skip
    assert len(sent) == 1  # the directions frame went out
    assert OPENED in said and CLOSES in said, said


@pytest.mark.parametrize("contract", ["2.10", "2.11"])
def test_the_google_maps_card_is_shown_the_same_at_both_contracts(contract: str) -> None:
    from pisa.domain.places import GOOGLE_ATTRIBUTION, google_maps_link
    from pisa.services.session import Negotiated
    from pisa.services.session_messages import Card, SourceLink
    from tests.test_live_v2_frames import FULL, session

    url = google_maps_link("Bar Esempio", "ChIJbarEsempio0001")
    card = Card(
        card_id=str(uuid.uuid4()), title="Bar Esempio", lines=["Bar Esempio · Google Maps"], kind="sources",
        sources=[SourceLink(title=GOOGLE_ATTRIBUTION, url=url, host="www.google.com")],
    )  # fmt: skip
    negotiated = Negotiated(**{**vars(FULL), "contract": contract})
    shown = session(negotiated)._turn_event(card)
    assert shown is not None and shown[0] == "surface" and url in str(shown[2])


@pytest.mark.parametrize("contract", [None, "2.11", "2.12"])
def test_directions_to_an_osm_place_keep_their_frame(db, secrets_key, day, contract) -> None:  # type: ignore[no-untyped-def]
    pid = uuid.uuid4()
    db.execute(
        "INSERT INTO places (id, name, lat, lon, coords_source, coords_at, osm_id, created_at, updated_at) "
        "VALUES (%s, 'Bar Aperto', 52.361, 4.891, 'osm', now(), 'node/4242', now(), now())", (pid,)
    )  # fmt: skip
    bar = add_event(db, "Bar Aperto", rome(2026, 10, 21, 16, 0), minutes=30)
    with_place(db, "calendar_events", bar, str(pid))
    sent: list[dict[str, Any]] = []
    cards: list[dict[str, Any]] = []
    said = data_of(
        ask(db, secrets_key, "start_navigation", {"place": "Bar Aperto"}, directions=sent, cards=cards,
            said="portami al Bar Aperto", contract=contract)
    )  # fmt: skip
    assert said == "Directions to Bar Aperto are on the phone (walk)."
    (target,) = sent
    assert (target["lat"], target["lon"]) == (52.361, 4.891) and "url" not in target and cards == []


def test_travel_from_anywhere_and_a_detour(db, secrets_key, day) -> None:  # type: ignore[no-untyped-def]
    said = data_of(
        ask(db, secrets_key, "travel_time", {"destination": "Spiraal", "origin": "pranzo"}, keys=("google",))
    )
    assert said.startswith("From Visbar Zilverschub to Spiraal: ") and "on foot" in said
    detour = data_of(
        ask(
            db,
            secrets_key,
            "detour",
            {"origin": "here", "via": "Pranzo", "destination": "Spiraal"},
            keys=("google",),
        )
    )
    assert detour.startswith("A stop at Visbar Zilverschub on the way from here to Spiraal adds ")


def test_what_pisa_can_do_and_the_weather_tool() -> None:
    from pisa.brain.conversation import system_prompt
    from pisa.brain.skills import load

    prompt = " ".join(
        (system_prompt(lang="it-IT") + "".join(s.body for s in load())).split()
    )  # the prompt, the skills
    for words in (
        "cosa sai fare?",
        "For the weather, use get_weather",
        "from what this install has connected",
        "Never describe generic chatbot skills",
    ):
        assert words in prompt
    # never a fixed list of what Pisa can do: it said mail and WhatsApp on an install with neither connected
    assert "email search and replies" not in prompt
    assert "WhatsApp or iMessage messages and calls" not in prompt


def test_each_turn_logs_its_latency(db, secrets_key, day) -> None:  # type: ignore[no-untyped-def]
    with capture_logs() as logs:
        ask(db, secrets_key, "get_plan", {})
    (entry,) = [e for e in logs if e["event"] == "turn_latency"]
    assert [t["name"] for t in entry["tools"]] == ["get_plan"] and entry["first_say_s"] is not None
    assert entry["model_s"] <= entry["total_s"] and "text" not in entry


# The owner's turns on prod 0.1.20: "Un attimo, avvio subito la navigazione" and "Sì, è già partita", with
# Google Maps still on the route preview, "Avvia" untapped.
OWNER_STARTED = ("Un attimo, avvio subito la navigazione.", "Sì, è già partita.")
NEVER_STARTED = (
    *OWNER_STARTED,
    "Ho avviato la navigazione.",
    "La navigazione è attiva.",
    "Il navigatore è partito.",
    "La sto avviando.",
    "Faccio partire la navigazione.",
    "One moment, I'm starting navigation now.",
    "Yes, it's already running.",
    "Navigation has started.",
    "I've launched the navigation.",
    "Navigating there now.",
    "Navigation is now starting.",
    "Navigation has begun.",
    "The navigation is on.",
    "I've started the route.",
    "I started turn-by-turn directions.",
    "Parte la navigazione.",
    "La navigazione parte adesso.",
    "Sto avviando il percorso.",
)
NAVIGATION_NEAR_MISSES = (
    "Vuoi che avvii la navigazione?",
    "Tocca Avvia per partire.",
    "Il percorso è aperto in Google Maps.",
    "Il percorso è aperto in Google Maps: tocca Avvia per partire.",
    "The route is open in Google Maps: tap Start to begin.",
    "Should I start navigation?",
    "Tap Start to begin navigation.",
    "Non ho avviato la navigazione.",
    "If you want, I'll start navigation.",
    "La partita è già partita da un'ora e il Milan vince.",
    "Il treno è già partito.",
    "La navigazione non è ancora partita.",
    "La navigazione, per ora, non parte.",
    "Quando partirai, la navigazione ti guiderà.",
    "Quando tocchi Avvia la navigazione parte.",
    "Se tocchi Avvia, la navigazione parte.",
    "La navigazione parte quando tocchi Avvia.",
    "Once you tap Start, navigation begins.",
    "La navigazione parte appena premi Avvia.",
    "Navigation starts when you press Start.",
    "La navigazione parte se vuoi.",
    "La navigazione parte appena arrivi.",
    "La navigazione non è ancora stata avviata.",
)


def test_a_navigation_start_is_its_own_claim_and_the_near_misses_are_none() -> None:
    from pisa.domain import claims

    for said in NEVER_STARTED:
        assert claims.starts_navigation(said), said
    for said in NAVIGATION_NEAR_MISSES:
        assert not claims.starts_navigation(said), said


@pytest.mark.parametrize(
    "said",
    [
        "Ho appena avviato la navigazione.",
        "La navigazione è appena partita.",
        "Ho appena fatto partire il navigatore.",
        "La navigazione è partita e non devi fare nulla.",
        "Ho appena avviato il percorso.",
    ],
)
def test_only_a_negator_before_the_verb_exempts_a_navigation_claim(said: str) -> None:
    from pisa.domain import claims

    assert claims.starts_navigation(said)


@pytest.mark.parametrize("claim", OWNER_STARTED, ids=["starting", "started"])
@pytest.mark.parametrize("voice", [True, False], ids=["talk", "typed"])
def test_navigation_is_never_said_started_even_with_the_directions_sent(  # type: ignore[no-untyped-def]
    db, secrets_key, day, voice, claim
) -> None:
    """The phone opens Google Maps; only their tap starts navigation. The claim is cut from what is said and
    stored; a reply that was nothing else says the route is open and to tap Avvia."""
    from pisa.domain import claims

    bar = add_event(db, "Bar Esempio", rome(2026, 10, 21, 16, 0), minutes=30)
    with_place(db, "calendar_events", bar, place(db, "Bar Esempio", GOOGLE_BAR, "ChIJbarEsempio0001"))
    sent: list[dict[str, Any]] = []
    heard: list[str] = []
    said = ask(db, secrets_key, "start_navigation", {}, model=navigates_then_says(claim), directions=sent,
               said="naviga verso il Bar Esempio", contract="2.12", voice=voice, spoken=voice,
               heard=heard)  # fmt: skip
    assert len(sent) == 1
    for word in ("avvio", "partita"):
        assert word not in said and word not in "".join(heard), (word, said, heard)
    assert said == claims.NAVIGATION_OPEN["it-IT"]
    (stored,) = db.execute("SELECT content FROM messages WHERE role = 'assistant'").fetchone() or ("",)
    assert stored == claims.NAVIGATION_OPEN["it-IT"]


@pytest.mark.parametrize("voice", [True, False], ids=["talk", "typed"])
def test_a_navigation_claim_is_cut_and_the_rest_of_the_answer_stays(  # type: ignore[no-untyped-def]
    db, secrets_key, day, voice
) -> None:
    bar = add_event(db, "Bar Esempio", rome(2026, 10, 21, 16, 0), minutes=30)
    with_place(db, "calendar_events", bar, place(db, "Bar Esempio", GOOGLE_BAR, "ChIJbarEsempio0001"))
    reply = f"I'm starting navigation now. {CLOSES}"
    said = ask(db, secrets_key, "start_navigation", {}, model=navigates_then_says(reply), directions=[],
               said="naviga verso il Bar Esempio", contract="2.12", voice=voice, spoken=voice)  # fmt: skip
    assert said == CLOSES


def test_a_navigation_claim_with_nothing_sent_says_it_could_not_be_shown(  # type: ignore[no-untyped-def]
    db, secrets_key, day
) -> None:
    from pisa.domain import claims

    said = ask(db, secrets_key, "start_navigation", {}, model=says_only(OWNER_STARTED[1]), directions=[],
               said="naviga verso il bar", contract="2.12")  # fmt: skip
    assert said == claims.NOT_SHOWN["it-IT"]


@pytest.mark.parametrize(
    "words, reply",
    [
        ("che corso di navigazione mi consigli?", "Il corso di navigazione parte lunedì."),
        ("com'è andata la regata?", "La navigazione a vela è partita alle dieci."),
    ],
    ids=["course", "sailing"],
)
def test_navigation_with_no_directions_around_is_no_claim_of_pisa_s(  # type: ignore[no-untyped-def]
    db, secrets_key, day, words, reply
) -> None:
    assert ask(db, secrets_key, "start_navigation", {}, model=says_only(reply), said=words) == reply


def test_the_turn_after_directions_is_checked_too(db, secrets_key, day) -> None:  # type: ignore[no-untyped-def]
    from pisa.domain import claims

    later: list[str] = []

    async def asks_again(service: Any) -> None:
        [device_id] = list(service._last_turn)  # pyright: ignore[reportPrivateUsage]

        async def emit(delta: str, final: bool) -> None:
            return None

        later.append(await service.respond(device_id, "è partita?", "it-IT", emit, trace_id="t2"))

    bar = add_event(db, "Bar Esempio", rome(2026, 10, 21, 16, 0), minutes=30)
    with_place(db, "calendar_events", bar, place(db, "Bar Esempio", GOOGLE_BAR, "ChIJbarEsempio0001"))
    ask(db, secrets_key, "start_navigation", {}, model=navigates_then_says(OWNER_STARTED[1]), directions=[],
        said="naviga verso il Bar Esempio", contract="2.12", then=asks_again)  # fmt: skip
    assert later == [claims.NAVIGATION_OPEN["it-IT"]]


@pytest.mark.parametrize(
    "words, navigates",
    [
        ("portaci al Bar Esempio", True),
        ("portami lì", True),
        ("non navigare, dimmi la strada", False),
        ("don't navigate, just the directions", False),
        ("non voglio navigare", False),
        ("show me the route options", False),
        ("che corso di navigazione mi consigli?", False),
    ],
)
def test_what_asks_to_navigate(words: str, navigates: bool) -> None:
    from pisa.domain import follow

    assert follow.asks_to_navigate(words) is navigates


# F2: their own words ask to navigate now: Maps URLs' `dir_action=navigate`; else the route preview.


@pytest.mark.parametrize(
    "words, navigates",
    [
        ("naviga verso il Bar Esempio", True),
        ("avvia la navigazione per il Bar Esempio", True),
        ("portami al Bar Esempio", True),
        ("take me to Bar Esempio", True),
        ("come ci arrivo al Bar Esempio?", False),
        ("indicazioni per il Bar Esempio", False),
    ],
)
def test_navigating_now_asks_google_maps_to_navigate(  # type: ignore[no-untyped-def]
    db, secrets_key, day, words, navigates
) -> None:
    bar = add_event(db, "Bar Esempio", rome(2026, 10, 21, 16, 0), minutes=30)
    with_place(db, "calendar_events", bar, place(db, "Bar Esempio", GOOGLE_BAR, "ChIJbarEsempio0001"))
    sent: list[dict[str, Any]] = []
    ask(db, secrets_key, "start_navigation", {"place": "Bar Esempio"}, directions=sent, said=words,
        contract="2.12")  # fmt: skip
    (target,) = sent
    assert target["url"].endswith("&dir_action=navigate") is navigates, target["url"]
    assert target["url"].startswith("https://www.google.com/maps/dir/?api=1&")
