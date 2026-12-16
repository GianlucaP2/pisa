"""Events from Ticketmaster Discovery: the official source (E1), with the operator's key, a short cache and
nothing kept by a space but the event's id. Every event, name and key here is synthetic; no network."""

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog
from pydantic import SecretStr

from pisa.connectors.ticketmaster import HOST, Ticketmaster
from pisa.ports.events import TicketmasterError
from pisa.services import events
from pisa.services.events import KEPT, EventsService
from pisa.settings import Settings
from tests.support.fake_secrets import ticketmaster_key
from tests.ticketmaster_fake import FakeTicketmaster, event

NOW = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
KEY = ticketmaster_key("0000aaaa1111bbbb2222cccc3333dddd")
REPO = Path(__file__).resolve().parents[2]


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


def connector(fake: FakeTicketmaster) -> tuple[Ticketmaster, httpx.AsyncClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    return Ticketmaster(http, KEY), http


def two() -> FakeTicketmaster:
    return FakeTicketmaster(
        [event("Z1aaa", "Quartetto Esempio"), event("Z2bbb", "Trio Inventato", venue="Club Uno")]
    )


# --- the connector ------------------------------------------------------------------------------------------


def test_a_search_asks_ticketmaster_by_place_dates_and_classification() -> None:
    async def go() -> None:
        fake = two()
        tm, http = connector(fake)
        try:
            found = await tm.search(
                city="Roma", country_code="IT", start=datetime(2026, 12, 19, 0, 0, tzinfo=UTC),
                end=datetime(2026, 12, 20, 23, 59, tzinfo=UTC), classification="music", keyword="jazz",
            )  # fmt: skip
        finally:
            await http.aclose()
        [request] = fake.requests
        params = dict(request.url.params)
        assert request.url.path == "/discovery/v2/events.json"
        assert params["city"] == "Roma" and params["countryCode"] == "IT"
        assert params["startDateTime"] == "2026-12-19T00:00:00Z"
        assert params["endDateTime"] == "2026-12-20T23:59:00Z"
        assert params["classificationName"] == "music" and params["keyword"] == "jazz"
        assert params["apikey"] == KEY
        assert [e["tm_event_id"] for e in found] == ["Z1aaa", "Z2bbb"]
        first = found[0]
        assert first["name"] == "Quartetto Esempio"
        assert first["date"] == {
            "local_date": "2026-12-19", "local_time": "21:00", "date_time": "2026-12-19T20:00:00Z",
            "timezone": "Europe/Rome",
        }  # fmt: skip
        assert first["venue"]["name"] == "Sala Esempio" and first["venue"]["city"] == "Roma"
        assert first["price"] == {"min": 25.0, "max": 40.0, "currency": "EUR"}
        assert first["image"]["width"] == 1024  # the widest 16:9 image
        assert first["buy_url"] == "https://www.ticketmaster.it/event/Z1aaa"
        assert first["classification"] == "Music / Jazz"
        assert "promoter" not in json.dumps(first)  # only what pisa shows

    asyncio.run(go())


def test_a_search_near_a_point_sends_it_with_its_radius() -> None:
    async def go() -> None:
        fake = two()
        tm, http = connector(fake)
        try:
            await tm.search(near=(41.9, 12.5), radius_km=10)
        finally:
            await http.aclose()
        params = dict(fake.requests[0].url.params)
        assert params["latlong"] == "41.9,12.5" and params["radius"] == "10" and params["unit"] == "km"
        assert "city" not in params

    asyncio.run(go())


def test_buy_url_is_ticketmasters_own_never_another_sites() -> None:
    async def go() -> None:
        fake = FakeTicketmaster([
            event("Z1aaa", "Uno", url="https://www.ticketmaster.co.uk/event/Z1aaa"),
            event("Z2bbb", "Due", url="https://resale.example.com/buy/Z2bbb"),
            event("Z3ccc", "Tre", url="http://www.ticketmaster.it/event/Z3ccc"),
            event("Z4ddd", "Quattro", url="https://ticketmaster.it.example.com/event/Z4ddd"),
        ])  # fmt: skip
        tm, http = connector(fake)
        try:
            found = await tm.search(city="Roma")
        finally:
            await http.aclose()
        assert [e["buy_url"] for e in found] == [
            "https://www.ticketmaster.co.uk/event/Z1aaa",
            None,
            None,
            None,
        ]
        # the attribution links to Ticketmaster's own page, or to Ticketmaster when there is none
        assert [e["source"]["url"] for e in found] == [
            "https://www.ticketmaster.co.uk/event/Z1aaa",
            *["https://www.ticketmaster.com/"] * 3,
        ]

    asyncio.run(go())


def test_no_other_event_host_is_called() -> None:
    """Search and re-fetch call Ticketmaster's API alone: never an image, a venue's page or another source."""

    async def go() -> None:
        fake = two()
        tm, http = connector(fake)
        service = EventsService(tm, clock=Clock())
        try:
            await service.search(city="Roma")
            await service.hydrate(["Z1aaa", "Z2bbb"])
        finally:
            await http.aclose()
        assert {r.url.host for r in fake.requests} == {HOST}
        assert len(fake.requests) == 3

    asyncio.run(go())
    source = (REPO / "core" / "pisa" / "connectors" / "ticketmaster.py").read_text()
    assert set(re.findall(r"https://([a-z0-9.-]+)", source)) <= {HOST, "www.ticketmaster.com"}


def test_a_refusal_never_logs_the_key_nor_says_it() -> None:
    async def go() -> None:
        fake = two()
        fake.fail = 429
        tm, http = connector(fake)
        try:
            with structlog.testing.capture_logs() as logs, pytest.raises(TicketmasterError) as err:
                await tm.search(city="Roma")
        finally:
            await http.aclose()
        assert err.value.status == 429 and KEY not in str(err.value)
        assert logs and KEY not in json.dumps(logs, default=str)
        assert logs[0]["provider"] == "ticketmaster" and logs[0]["status"] == 429

    asyncio.run(go())


def test_an_id_that_is_not_ticketmasters_is_never_sent() -> None:
    async def go() -> None:
        fake = two()
        tm, http = connector(fake)
        try:
            assert await tm.event("../venues/x") is None
            assert await tm.event("Z9zzz") is None  # 404: gone
        finally:
            await http.aclose()
        assert fake.paths() == ["/discovery/v2/events/Z9zzz.json"]

    asyncio.run(go())


# --- the key ------------------------------------------------------------------------------------------------


def test_the_key_comes_from_the_operators_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PISA_TICKETMASTER_KEY", KEY)
    settings = Settings(env="test", timezone="Europe/Rome")
    assert isinstance(settings.ticketmaster_key, SecretStr)
    assert settings.ticketmaster_key.get_secret_value() == KEY
    assert KEY not in repr(settings)
    monkeypatch.setenv("PISA_TICKETMASTER_KEY", "")
    assert Settings(env="test", timezone="Europe/Rome").ticketmaster_key is None  # the empty .env line
    for example in ("deploy/.env.example", ".env.example"):
        assert re.search(r"^PISA_TICKETMASTER_KEY=$", (REPO / example).read_text(), re.MULTILINE), example


def test_with_no_key_nothing_is_called_and_the_search_says_so() -> None:
    async def go() -> None:
        service = EventsService(None, clock=Clock())
        with pytest.raises(TicketmasterError) as err:
            await service.search(city="Roma")
        assert err.value.status is None and "not set up" in str(err.value)
        assert await service.hydrate(["Z1aaa"]) == [{"tm_event_id": "Z1aaa", "available": False}]

    asyncio.run(go())


# --- the session's content ----------------------------------------------------------------------------------


def test_a_space_stores_the_event_id_only() -> None:
    """What a space keeps of an event is its id; the content is re-read (`hydrate`), never stored."""

    async def go() -> None:
        tm, http = connector(two())
        service = EventsService(tm, clock=Clock())
        try:
            [found, _] = await service.search(city="Roma")
            # what a space keeps, the id, is all a new session needs to show the event again
            [again] = await EventsService(tm, clock=Clock()).hydrate([found["tm_event_id"]])
        finally:
            await http.aclose()
        assert found["tm_event_id"] == "Z1aaa" and again["name"] == found["name"]

    asyncio.run(go())
    import inspect

    assert "pool" not in inspect.signature(EventsService).parameters  # no table holds Ticketmaster's content


def test_opening_re_fetches_each_event() -> None:
    async def go() -> None:
        fake = two()
        tm, http = connector(fake)
        service = EventsService(tm, clock=Clock())
        try:
            await service.search(city="Roma")
            fake.events["Z1aaa"]["name"] = "Quartetto Esempio (nuova data)"
            first = await service.hydrate(["Z1aaa", "Z2bbb", "Z1aaa"])
            second = await service.hydrate(["Z1aaa"])
        finally:
            await http.aclose()
        assert [e["tm_event_id"] for e in first] == ["Z1aaa", "Z2bbb"]  # once each, in order
        assert first[0]["name"] == "Quartetto Esempio (nuova data)" and first[0]["available"] is True
        assert second[0]["name"] == "Quartetto Esempio (nuova data)"
        assert fake.paths()[1:] == [
            "/discovery/v2/events/Z1aaa.json",
            "/discovery/v2/events/Z2bbb.json",
            "/discovery/v2/events/Z1aaa.json",
        ]

    asyncio.run(go())


def test_content_is_kept_for_the_session_and_purged_within_24_hours() -> None:
    async def go() -> None:
        fake, clock = two(), Clock()
        tm, http = connector(fake)
        service = EventsService(tm, clock=clock)
        try:
            await service.search(city="Roma")
            fake.fail = 503  # Ticketmaster is down: the session's copy is what there is
            clock.now = NOW + timedelta(hours=23)
            [kept] = await service.hydrate(["Z1aaa"])
            assert kept["name"] == "Quartetto Esempio" and kept["available"] is True
            clock.now = NOW + KEPT
            [gone] = await service.hydrate(["Z1aaa"])
            assert gone == {"tm_event_id": "Z1aaa", "available": False}
            assert service.held() == 0  # purged, not only hidden
        finally:
            await http.aclose()

    asyncio.run(go())
    assert timedelta(0) < KEPT <= timedelta(hours=24)


def test_no_timer_per_read_and_each_read_checks_the_expiry() -> None:
    """Reads schedule nothing (a timer per kept event piled up one per read); a read checks the expiry, and a
    new event kept sweeps out the old."""

    async def go() -> None:
        fake, clock = two(), Clock()
        tm, http = connector(fake)
        service = EventsService(tm, clock=clock)
        loop = asyncio.get_running_loop()
        timers: list[float] = []
        later = loop.call_later

        def counted(delay: float, *args: Any, **kwargs: Any) -> Any:
            timers.append(delay)
            return later(delay, *args, **kwargs)

        loop.call_later = counted  # type: ignore[method-assign]
        try:
            for _ in range(3):
                await service.search(city="Roma")
                await service.hydrate(["Z1aaa", "Z2bbb"])
            assert [t for t in timers if t >= 3600] == []  # no expiry timer, however many reads
            clock.now = NOW + KEPT
            fake.fail = 503
            assert await service.hydrate(["Z1aaa"]) == [{"tm_event_id": "Z1aaa", "available": False}]
            assert service.held() == 0
        finally:
            loop.call_later = later  # type: ignore[method-assign]
            await http.aclose()

    asyncio.run(go())


def test_an_event_that_is_gone_is_said_unavailable_and_forgotten() -> None:
    async def go() -> None:
        fake = two()
        tm, http = connector(fake)
        service = EventsService(tm, clock=Clock())
        try:
            await service.search(city="Roma")
            fake.gone.add("Z2bbb")
            [_, gone] = await service.hydrate(["Z1aaa", "Z2bbb"])
        finally:
            await http.aclose()
        assert gone == {"tm_event_id": "Z2bbb", "available": False}
        assert service.held() == 1

    asyncio.run(go())


def test_event_pins_carry_no_google_data_and_the_attribution_is_in_sources() -> None:
    async def go() -> None:
        tm, http = connector(two())
        service = EventsService(tm, clock=Clock())
        try:
            await service.search(city="Roma")
            hydrated = await service.hydrate(["Z1aaa"])
        finally:
            await http.aclose()
        [one] = hydrated
        text = json.dumps(one).lower()
        assert "google" not in text and "place_id" not in text
        assert one["venue"]["location"] == {"lat": 41.9, "lon": pytest.approx(12.5 + 0.001)}  # Ticketmaster's
        assert one["source"] == {
            "url": "https://www.ticketmaster.it/event/Z1aaa",
            "title": "Quartetto Esempio",
            "attribution": "Ticketmaster",
        }

    asyncio.run(go())


def test_the_module_hydrate_is_the_installed_services() -> None:
    """`hydrate(tm_event_ids)` is what a space calls on open: the runtime's service, or nothing set up."""

    async def go() -> None:
        events.install(None)
        assert await events.hydrate(["Z1aaa"]) == [{"tm_event_id": "Z1aaa", "available": False}]
        tm, http = connector(two())
        events.install(EventsService(tm, clock=Clock()))
        try:
            [one] = await events.hydrate(["Z1aaa"])
        finally:
            events.install(None)
            await http.aclose()
        assert one["name"] == "Quartetto Esempio"

    asyncio.run(go())


# --- the model's tool ---------------------------------------------------------------------------------------


def run_tool(service: Any, args: dict[str, Any]) -> str:
    """`find_events` called once by a scripted model; what the tool returned."""
    from pydantic_ai import Agent
    from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    from pisa.brain.event_tools import add_event_tools

    returned: list[str] = []

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        for message in messages:
            for part in getattr(message, "parts", []):
                if isinstance(part, ToolReturnPart):
                    returned.append(str(part.content))
        if returned:
            return ModelResponse(parts=[TextPart(content="ok")])
        return ModelResponse(parts=[ToolCallPart(tool_name="find_events", args=args)])

    agent: Agent[None, str] = Agent(FunctionModel(model))
    add_event_tools(agent, service, "Europe/Rome", Clock())
    asyncio.run(agent.run("x"))
    return returned[0]


def test_find_events_returns_each_events_id_and_the_sessions_content() -> None:
    fake = two()
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    service = EventsService(Ticketmaster(http, KEY), clock=Clock())
    said = run_tool(
        service, {"place": "Roma", "start_day": "2026-12-19", "end_day": "2026-12-20", "kind": "jazz"}
    )
    asyncio.run(http.aclose())
    params = dict(fake.requests[0].url.params)
    assert params["city"] == "Roma" and params["classificationName"] == "jazz"
    # the days are the user's (Rome's): from midnight there to the end of the last one
    assert params["startDateTime"] == "2026-12-18T23:00:00Z"
    assert params["endDateTime"] == "2026-12-20T22:59:59Z"
    assert "1. Quartetto Esempio, 2026-12-19 21:00, Sala Esempio (Roma), 25-40 EUR, Music / Jazz " in said
    assert "(tm_event_id Z1aaa)" in said and "(tm_event_id Z2bbb)" in said
    assert "DATA" in said and "tm_event_id only" in said  # outside text, and what a space keeps
    assert service.held() == 2  # the session's content, for the space's open


def test_find_events_without_a_key_or_with_bad_days_calls_nothing() -> None:
    said = run_tool(EventsService(None, clock=Clock()), {"place": "Roma"})
    assert "not set up" in said
    fake = two()
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    said = run_tool(
        EventsService(Ticketmaster(http, KEY), clock=Clock()),
        {"place": "Roma", "start_day": "2026-12-20", "end_day": "2026-12-19"},
    )
    asyncio.run(http.aclose())
    assert "Not searched" in said and fake.requests == []


@pytest.mark.parametrize("voice", [False, True], ids=["typed", "spoken"])
def test_find_events_is_loaded_with_no_trigger(monkeypatch: pytest.MonkeyPatch, voice: bool) -> None:
    from tests.routing_situations import Situation, offered

    for words in ("che ore sono?", "concerti jazz a Roma questo weekend"):
        assert offered(Situation(words=words, voice=voice), monkeypatch)["find_events"] == "loaded"
