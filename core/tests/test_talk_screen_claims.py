"""A talk's "it's on your phone" about what its own screen already holds, and the codes that tell a talk's
screen paths apart in the logs.

The owner's talk (server 0.1.18, app build 78, contract 2.11): show_places put a list of places on the talk's
screen, and a later turn of the same talk said only that it was on the phone. Pisa replaced that with
NOT_SHOWN ("Non sono riuscito a mostrartelo sul telefono."), though nothing failed to show and the list was
still on the screen. In a talk the claim is backed by what this turn showed or by what the talk's own screen
still shows (not dismissed, not expired); never across talks, and `/v2/live` is unchanged.
"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import structlog
from pydantic_ai.messages import UserPromptPart

from pisa.domain import claims as claim_rules
from pisa.domain.sheet import OBJECT_KINDS
from pisa.domain.whisper import Kind
from pisa.services.talk import TalkScreen
from pisa.services.talk_turns import TalkTurns, turn_senders
from tests import test_research_eval
from tests.research_world import ids
from tests.test_live_talk import _run  # pyright: ignore[reportPrivateUsage]
from tests.test_live_v2_frames import FULL, session
from tests.test_research_eval import Returns, research
from tests.test_talk_channel_v2 import channel

LATER = "me li fai vedere?"
CLAIM = "Te li ho messi sul telefono."
NOT_SHOWN = claim_rules.NOT_SHOWN["it-IT"]


class Link:
    """The talk's data channel: what was sent on it."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def send(self, message: dict[str, Any]) -> None:
        self.sent.append(message)


def screen_of(link: Link) -> TalkScreen:
    return TalkScreen(link, frozenset(OBJECT_KINDS), "it-IT", contract="2.11")  # type: ignore[arg-type]


def _show(r: Returns) -> dict[str, Any]:
    found = ids([text for name, text in r if name == "map_search"][-1])[:3]
    return {"title": "Osterie sul Naviglio", "request": "tre osterie sul naviglio",
            "places": [{"place_id": p, "why": "Cucina lombarda, vicina."} for p in found]}  # fmt: skip


def two_turns(
    db: Any,
    secrets_key: str,
    monkeypatch: Any,
    between: Callable[[TalkScreen, Link], Awaitable[TalkScreen]] | None = None,
) -> tuple[TalkScreen, Link, str, tuple[int, int]]:
    """A talk's research turn shows places on its screen; a later turn's reply is only the claim. `between`:
    what happens to the screen before the later turn (it returns the screen that turn uses). (the first
    screen, its link, the later turn's reply, the later turn's record: failed, unbacked)"""
    first = test_research_eval.script

    def script(steps: Any, final: Any, offered: set[str]) -> Any:
        planned = first(steps, final, offered)

        async def reply(messages, info):  # type: ignore[no-untyped-def]
            asked = [p for m in messages for p in m.parts if isinstance(p, UserPromptPart)]
            if asked and LATER in str(asked[-1].content):
                yield CLAIM
                return
            async for out in planned(messages, info):
                yield out

        return reply

    monkeypatch.setattr(test_research_eval, "script", script)
    link = Link()
    screen = screen_of(link)
    later: list[str] = []
    record: list[tuple[int, int]] = []

    async def then(service: Any) -> None:
        [device_id] = list(service._last_turn)
        now = await between(screen, link) if between is not None else screen
        now.turn()  # the talk's next turn (`talk_turns.turn_senders`)

        async def emit(delta: str, final: bool) -> None:
            return None

        later.append(
            await service.respond(device_id, LATER, "it-IT", emit, trace_id="t2", voice=True, device=now)
        )
        record.append(service.record_of(device_id, "t2"))

    steps = [("map_search", {"query": "osteria naviglio", "provider": "google"}), ("show_places", _show)]
    research(db, secrets_key, "Tre osterie sul Naviglio?", steps, "Ecco tre osterie.", voice=True,
             screen=screen, then=then)  # fmt: skip
    return screen, link, later[0], record[0]


def test_a_talk_s_claim_about_the_list_its_screen_still_shows_is_never_not_shown(  # type: ignore[no-untyped-def]
    db, secrets_key, monkeypatch
) -> None:
    screen, link, later, (_, unbacked) = two_turns(db, secrets_key, monkeypatch)
    shown = [m for m in link.sent if m["type"] == "talk.present"]
    assert [m["object"]["kind"] for m in shown] == ["places"]  # on the talk's screen, still there
    assert screen.shown(shown[0]["id"]) is not None
    assert later != NOT_SHOWN, later
    assert CLAIM in later  # the claim is true: it stays
    assert unbacked == 0  # backed by the talk's screen, never a claim without a record


def test_after_the_talk_dismissed_the_list_a_claim_alone_is_not_shown_again(  # type: ignore[no-untyped-def]
    db, secrets_key, monkeypatch
) -> None:
    async def dismissed(screen: TalkScreen, link: Link) -> TalkScreen:
        [shown] = [m for m in link.sent if m["type"] == "talk.present"]
        assert await screen.close(shown["object"]["object_id"])  # talk.dismiss: its deleteSurface
        return screen

    _, link, later, (_, unbacked) = two_turns(db, secrets_key, monkeypatch, dismissed)
    assert [m["type"] for m in link.sent if m["type"] == "talk.dismiss"] == ["talk.dismiss"]
    assert later == NOT_SHOWN
    assert unbacked == 1


def test_a_new_talk_starts_with_nothing_on_its_screen(db, secrets_key, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    async def new_talk(screen: TalkScreen, link: Link) -> TalkScreen:
        return screen_of(Link())  # the next talk's own screen: what the last one showed is not on it

    _, _, later, _ = two_turns(db, secrets_key, monkeypatch, new_talk)
    assert later == NOT_SHOWN


def _present(screen: TalkScreen, expires_at: datetime | None = None) -> None:
    message: dict[str, Any] = {"present_id": "s1", "object": {"object_id": "places:a", "kind": "places",
                               "revision": 1, "data": {}}}  # fmt: skip
    if expires_at is not None:
        message["expires_at"] = expires_at.isoformat()
    asyncio.run(screen.present(message))


def test_what_the_talk_s_screen_still_shows_leaves_out_the_expired_and_what_the_phone_closed() -> None:
    now = datetime(2026, 12, 14, 17, 32, tzinfo=UTC)
    screen = screen_of(Link())
    assert screen.showing(now) == 0
    _present(screen)
    assert screen.showing(now) == 1
    screen.closed("s1")  # the user closed it on the phone (`talk.seen` closed)
    assert screen.showing(now) == 0
    later = screen_of(Link())
    _present(later, expires_at=now + timedelta(minutes=5))
    assert later.showing(now) == 1
    assert later.showing(now + timedelta(minutes=6)) == 0


# --- a talk opened before the phone's live session: its contract arrives with the session ------------------


def test_a_talk_opened_with_no_live_session_takes_the_contract_of_one_that_attaches_later() -> None:
    talk, _, _, _ = _run()
    link = Link()
    talk.screen = TalkScreen(link, frozenset(OBJECT_KINDS), "it-IT")  # type: ignore[arg-type]
    assert talk.screen.contract is None
    turn_senders(None, talk)
    assert talk.screen.contract is None
    live = type(FULL)(FULL.catalogs, FULL.rings, FULL.mcp_apps, FULL.extensions, contract="2.11")
    turn_senders(session(live), talk)
    assert talk.screen.contract == "2.11"  # Google's places frame from this turn, never the note


# --- the codes that tell the paths apart -----------------------------------------------------------------


def test_an_unknown_ack_on_v2_live_logs_the_surface_s_kind_and_its_status_never_its_id() -> None:
    live = session()
    surface_id = "places:7d1c1ad0-0000-4000-8000-0000000000c1"
    with structlog.testing.capture_logs() as logs:
        asyncio.run(live.custom("pisa.surface.ack", {"surfaceId": surface_id, "status": "shown"}))
        asyncio.run(live.custom("pisa.surface.ack", {"surfaceId": "Via Fittizia 7", "status": "Ciao"}))
    unknown = [log for log in logs if log["event"] == "surface_ack_unknown"]
    codes = [(log["surface_kind"], log["status"]) for log in unknown]
    assert codes == [("places", "shown"), ("none", "other")]
    assert "7d1c1ad0" not in repr(logs) and "Fittizia" not in repr(logs) and "Ciao" not in repr(logs)


def test_an_unknown_ack_on_a_talk_s_channel_logs_the_surface_s_kind_and_its_status() -> None:
    ch, _ = channel()
    surface_id = "note:7d1c1ad0-0000-4000-8000-0000000000c2"
    ack = {"op": "custom", "name": "pisa.surface.ack", "value": {"surfaceId": surface_id, "status": "shown"}}
    with structlog.testing.capture_logs() as logs:
        assert ch.into(ack) == []
    [log] = [log for log in logs if log["event"] == "talk_surface_ack_unknown"]
    assert (log["surface_kind"], log["status"]) == ("note", "shown")
    assert "7d1c1ad0" not in repr(logs)


class Conversations:
    """The conversation service as a talk's turn reads it: a reply that was only the claim, not shown."""

    def __init__(self) -> None:
        self.device: Any = None

    async def respond(self, *args: Any, **senders: Any) -> str:
        self.device = senders.get("device")
        return NOT_SHOWN

    def asks_owner(self, device_id: Any) -> bool:
        return False

    def claimed(self, device_id: Any) -> bool:
        return False

    def record_of(self, device_id: Any, trace_id: str) -> tuple[int, int]:
        return 0, 1

    def screen_of(self, device_id: Any, trace_id: str) -> tuple[int, bool]:
        return 0, True

    def parts_of(self, device_id: Any, trace_id: str) -> dict[str, int]:
        return {}

    def correction_of(self, device_id: Any, trace_id: str) -> str:
        return ""


def test_a_talk_turn_logs_its_screen_its_on_screen_count_and_whether_it_said_not_shown() -> None:
    talk, _, _, _ = _run()
    talk.screen = screen_of(Link())

    async def kind_of(*args: Any) -> Kind:
        return Kind.SAY

    runtime = SimpleNamespace(
        conversations=Conversations(), clock=lambda: datetime(2026, 12, 14, tzinfo=UTC),
        talk=SimpleNamespace(run_for=lambda _: talk, kind_of=kind_of),
    )  # fmt: skip
    live = session()
    turns = TalkTurns(runtime, SimpleNamespace(session=lambda _: live), live.device.id, "it-IT")  # type: ignore[arg-type]
    with structlog.testing.capture_logs() as logs:
        asyncio.run(turns.think(LATER, "t2", False))
    [log] = [log for log in logs if log["event"] == "talk_turn_screen"]
    assert (log["screen"], log["on_screen"], log["not_shown"]) == ("talk", 0, 1)
    assert "vedere" not in repr(logs)
