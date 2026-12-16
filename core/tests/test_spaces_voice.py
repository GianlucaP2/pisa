"""What a talk shows of a lasting kind lands on the main page: a space, places or a place shown on the talk's
channel also goes out on `/v2/live`, in the conversation's thread (a reconnect replays it), and stays when
the talk ends; other kinds stay the talk's. The same open_space turn by voice and by text shows the same
space, and the voice one reaches `/v2/live` as `pisa.space.changed`. Synthetic data only."""

import asyncio
import json
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

import psycopg
import pytest
from pisa_conformance.validate import check_lifecycle, server_frame_errors
from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel

from pisa.brain.present_tools import Presenter
from pisa.brain.profile_tools import ProfileTurn
from pisa.brain.space_tools import add_space_tools
from pisa.services import a2ui
from pisa.services.agui import LiveSession
from pisa.services.devices import Device
from pisa.services.session import DeviceSession, Negotiated
from pisa.services.spaces import SpaceService
from pisa.services.talk import LASTING, TalkScreen
from pisa.services.talk_turns import turn_senders
from tests.spaces_support import run
from tests.test_spaces_grounding import in_turn

DEVICE = "00000000-0000-4000-8000-0000000000d7"


class Link:
    """The talk's channel, as far as its screen uses it: what was sent on it."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def send(self, message: dict[str, Any]) -> None:
        self.sent.append(message)


def talk_screen(link: Link, kinds: set[str]) -> TalkScreen:
    return TalkScreen(cast(Any, link), frozenset(kinds), "it-IT")


def live_session(spaces: bool = True) -> DeviceSession:
    """A live session whose welcome granted the places' and, with `spaces`, the spaces' extension."""
    device = Device(uuid.UUID(DEVICE), "iPhone", "ios", datetime(2026, 12, 12, tzinfo=UTC), None, None)
    granted = {"pisa.surface": 1} | ({"pisa.space": 1} if spaces else {})
    negotiated = Negotiated([a2ui.CATALOG_ID], [0, 1], False, granted, [])
    return DeviceSession(object(), device, object(), LiveSession(DEVICE), negotiated)  # type: ignore[arg-type]


def present(kind: str, object_id: str, **body: Any) -> dict[str, Any]:
    obj = {"object_id": object_id, "kind": kind, "revision": 3, **body}
    return {"present_id": str(uuid.uuid4()), "reply_to": None, "purpose": "Il giro di domani",
            "focus": "offer", "lang": "it-IT", "object": obj}  # fmt: skip


# a places card as the protocol's own fixture shows it
FIXTURE = Path(__file__).resolve().parents[2] / "protocol" / "fixtures" / "valid" / "present_places.json"
PLACES = json.loads(FIXTURE.read_text())["object"]["data"]


def test_only_the_lasting_kinds_also_reach_the_live_session() -> None:
    went: list[dict[str, Any]] = []
    screen = talk_screen(Link(), {"space", "places", "note"})
    screen.lasting = lambda message: went.append(message) or True
    space = present("space", f"space:{uuid.uuid4()}", ref={"space_id": str(uuid.uuid4()), "revision": 3})
    note = present("note", f"note:{uuid.uuid4()}", data={"title": "x", "lines": ["y"], "kind": "info"})
    for message in (space, note, present("places", f"places:{uuid.uuid4()}", data=PLACES)):
        asyncio.run(screen.present(message))
    assert [m["object"]["kind"] for m in went] == ["space", "places"]
    assert LASTING == {"space", "places", "place"}


def test_the_live_session_writes_them_in_the_conversation_thread() -> None:
    s = live_session()
    space_id = str(uuid.uuid4())
    assert s.lasting(present("space", f"space:{space_id}", ref={"space_id": space_id, "revision": 3}))
    assert s.lasting(present("places", f"places:{uuid.uuid4()}", data=PLACES))
    frames = s.live.kept()
    assert [e for f in frames for e in server_frame_errors(f)] == [] and check_lifecycle(frames) == []
    events = [f["event"] for f in frames if f.get("threadId") == f"conversation:{DEVICE}"]
    changed = [e["value"] for e in events if e.get("name") == "pisa.space.changed"]
    assert changed == [{"spaceId": space_id, "revision": 3, "focus": "offer", "purpose": "Il giro di domani"}]
    assert any(e.get("activityType") == "a2ui-surface" for e in events)  # the places card, on the main page
    older = live_session(spaces=False)  # an app that did not pick spaces: no space, its places still go
    assert not older.lasting(present("space", f"space:{space_id}", ref={"space_id": space_id, "revision": 3}))


def test_a_talk_s_screen_is_wired_to_the_live_session() -> None:
    s = live_session()
    screen = talk_screen(Link(), {"space"})
    run_ = type("Run", (), {"screen": screen})()
    turn_senders(s, run_)  # type: ignore[arg-type]
    assert screen.lasting == s.lasting


@pytest.mark.parametrize("voice", [True, False])
def test_open_space_by_voice_and_by_text_shows_the_same_space(db: psycopg.Connection, voice: bool) -> None:
    s = live_session()
    sid = str(run(db, lambda svc: svc.create("Firenze", "it-IT"))["space_id"])
    link = Link()
    talk = talk_screen(link, {"space"})
    talk.lasting = s.lasting
    device: Any = talk if voice else type("Phone", (), {"kinds": frozenset({"space"}), "present": _ack})()

    async def body(service: SpaceService) -> str:
        presenter = Presenter(device=device, words="apri il giro di Firenze", lang="it-IT",
                              today=date(2026, 12, 12), objects={})  # fmt: skip
        agent: Agent[None, str] = Agent(TestModel())
        add_space_tools(agent, service, lambda: presenter, ProfileTurn(words="", lang="it-IT"))
        tools = agent._function_toolset.tools  # pyright: ignore[reportPrivateUsage]
        opened: Any = tools["open_space"].function
        return str(await opened(title="Firenze"))

    said = in_turn(db, body)
    assert f"space_id {sid}" in said and "Shown" in said
    if voice:
        (shown,) = [m for m in link.sent if m["type"] == "talk.present"]
        assert shown["object"]["ref"] == {"space_id": sid, "revision": 0}
        events = [f.get("event") or {} for f in s.live.kept()]
        changed = [e["value"] for e in events if e.get("name") == "pisa.space.changed"]
        assert changed and changed[0]["spaceId"] == sid  # on the main page too


async def _ack(self: Any, message: dict[str, Any]) -> tuple[str, str]:
    assert message["object"]["kind"] == "space" and message["object"]["ref"]["revision"] == 0
    return ("shown", "phone")


def test_a_space_on_the_talk_s_own_channel_is_pisa_space_changed() -> None:
    """The talk's channel speaks contract 2 too: a space shown there is the event the app reads it by, in the
    talk's run, and passes the kit; the phone's ack names `space:<id>`."""
    from pisa_conformance.validate import check_seq

    from tests.test_talk_channel_v2 import channel

    ch, frames = channel()
    space_id = str(uuid.uuid4())
    message = present("space", f"space:{space_id}", ref={"space_id": space_id, "revision": 3})
    ch.out({"type": "talk.present", "id": "show-1", "object": message["object"], "focus": "take",
            "purpose": "Il giro di domani"})  # fmt: skip
    ch.out({"type": "talk.ended", "reason": "owner"})
    problems = [e for f in frames for e in server_frame_errors(f)]
    assert problems == [] and check_lifecycle([f for f in frames if "event" in f]) == []
    assert check_seq(frames, 1) == []
    values = [
        f["event"]["value"] for f in frames if (f.get("event") or {}).get("name") == "pisa.space.changed"
    ]
    assert values == [{"spaceId": space_id, "revision": 3, "focus": "take", "purpose": "Il giro di domani"}]
