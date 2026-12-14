"""What the phone says of a screen Pisa showed (its ack, `pisa.surface.ack`; what the user did with it,
`pisa.surface.event`) is recorded the same on both channels: `/v2/live` and a talk's data channel each end in
`conversations.object_event`, which writes the show's outcome on its decision row (by its present_id)."""

import asyncio
from typing import Any

import pytest

from pisa.services.talk import Opening, TalkScreen
from pisa.services.talk_turns import TalkTurns
from tests.conftest import pair_v2, set_key
from tests.test_interface_tools import _calls
from tests.test_live_talk import _run, _until
from tests.test_live_v2_socket import connect, hello, opened, run
from tests.virtual_time import run_talk

NOTE = [("show_note", {"title": "Nota", "lines": ["una riga"], "purpose": "la nota"})]


@pytest.fixture
def device(db: Any) -> tuple[str, str]:
    return pair_v2(db)


def shown_note(
    client: Any, device: Any, db: Any, secrets_key: str, fake_models: Any
) -> tuple[Any, str, str, str]:
    """A note shown in a turn on `/v2/live` and acked: its socket's app, present_id, object id and surface."""
    device_id, token = device
    set_key(db, secrets_key)
    fake_models.default = _calls(NOTE, "Ecco.")
    ws = connect(client, token).__enter__()
    app = opened(ws, hello(device_id))
    app.send(run("fammi vedere una nota"))
    surface = ""
    while True:
        frame = app.receive()
        event = frame.get("event", {})
        if event.get("type") == "ACTIVITY_SNAPSHOT":
            surface = event["messageId"]
            app.send({"op": "custom", "name": "pisa.surface.ack",
                      "value": {"surfaceId": surface, "status": "shown", "surface": "phone"}})  # fmt: skip
        if event.get("type") == "RUN_FINISHED":
            break
    present_id, object_id = db.execute(
        "SELECT present_id, ref FROM pisa_decisions WHERE tool = 'show_note'"
    ).fetchone()
    return (ws, app), present_id, object_id, surface


def outcome(db: Any, present_id: str) -> str:
    return db.execute("SELECT outcome FROM pisa_decisions WHERE present_id = %s", (present_id,)).fetchone()[0]


def test_on_v2_live_a_seen_screen_is_its_show_s_outcome(  # type: ignore[no-untyped-def]
    client,
    device,
    db,
    secrets_key,
    fake_models,
) -> None:
    (ws, app), present_id, _, surface = shown_note(client, device, db, secrets_key, fake_models)
    assert outcome(db, present_id) == "shown"  # the ack
    app.send({"op": "custom", "name": "pisa.surface.event", "value": {"surfaceId": surface, "event": "seen"}})
    app.send({"op": "ping"})
    assert app.receive()["control"] == "pong"
    ws.__exit__(None, None, None)
    assert outcome(db, present_id) == "seen"


def test_in_a_talk_a_seen_screen_is_its_show_s_outcome_the_same_row(  # type: ignore[no-untyped-def]
    client,
    device,
    db,
    secrets_key,
    fake_models,
) -> None:
    """The talk's channel turns the frame into `talk.seen` (`test_talk_channel_v2`); the talk hands it to
    `TalkTurns.object_event`, the same `conversations.object_event` and row as `/v2/live`."""
    (ws, _), present_id, object_id, _ = shown_note(client, device, db, secrets_key, fake_models)
    ws.__exit__(None, None, None)
    runtime = client.app.state.runtime
    turns = TalkTurns(runtime, client.app.state.sessions, uuid_of(device[0]), "it-IT")
    client.portal.call(lambda: turns.object_event(object_id, "seen", present_id))
    assert outcome(db, present_id) == "seen"
    client.portal.call(lambda: turns.object_event(object_id, "unsupported", present_id))
    assert outcome(db, present_id) == "unsupported"  # a later ack, as /v2/live's late one


def uuid_of(value: str) -> Any:
    import uuid

    return uuid.UUID(value)


@pytest.mark.parametrize(
    ("message", "want"),
    [
        ({"type": "talk.shown", "id": "s1", "status": "shown"}, ("choice:c1", "shown", "s1")),
        ({"type": "talk.seen", "id": "s1", "event": "expanded"}, ("choice:c1", "expanded", "s1")),
        ({"type": "talk.seen", "id": "note:n9", "event": "kept"}, ("note:n9", "kept", None)),  # shown before
    ],
)
def test_the_talk_hands_the_phone_s_word_on_a_screen_to_its_hook(message: dict[str, Any], want: Any) -> None:
    talk, _, link, _ = _run()
    talk.screen = TalkScreen(link, Opening().kinds, "it-IT")
    got: list[tuple[str, str, str | None]] = []

    async def objected(object_id: str, event: str, present_id: str | None) -> None:
        got.append((object_id, event, present_id))

    talk.hooks.object_event = objected
    options = [{"id": "o1", "label": "Bar"}]
    choice = {"present_id": "s1", "focus": "take", "lang": "it-IT",
              "object": {"object_id": "choice:c1", "kind": "choice", "revision": 0,
                         "data": {"question": "Dove?", "options": options}}}  # fmt: skip

    async def go() -> None:
        task = asyncio.create_task(talk.run())
        await talk.screen.present(choice)  # type: ignore[union-attr]
        link.messages.put_nowait(message)
        await _until(lambda: bool(got))
        talk.end("owner")
        await task

    run_talk(go())
    assert got == [want]
