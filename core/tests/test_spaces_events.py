"""His edits come back to pisa: an owner's tick and reorder over REST are `actor: owner` ops, and pisa's next
turn reads them; after any change every app that shows spaces gets `space.changed` (pisa.space.changed); a tap
on a space's block ("ask pisa about this") becomes his turn, marked as a drawing's, and a gone block is
refused. Synthetic data only."""

import asyncio
import uuid
from typing import Any

import psycopg
import pytest
from pydantic_ai.messages import UserPromptPart

from pisa.services.spaces import SpaceService
from tests.conftest import pair, set_key
from tests.live_app import EXTENSIONS
from tests.spaces_support import run
from tests.test_spaces_grounding import in_turn, turn_tools

SPACE_APP = {**EXTENSIONS, "pisa.space": 1}  # an app that shows spaces (granted from contract 2.13)
CHECK = {"type": "checklist", "title": "Valigia", "items": [{"text": "biglietti"}, {"text": "caricatore"}]}


def _space(db: psycopg.Connection) -> tuple[str, dict[str, Any]]:
    async def body(s: SpaceService) -> tuple[str, dict[str, Any]]:
        sid = (await s.create("Firenze", "it-IT"))["space_id"]
        await s.change(sid, 0, [{"op": "add", "block": {"type": "text", "text": "Sabato"}},
                                {"op": "add", "block": CHECK}], actor="pisa", turn_id="t-1")  # fmt: skip
        return sid, await s.read(sid)

    sid, space = run(db, body)
    return str(sid), space


def test_his_tick_and_reorder_are_owner_ops_and_the_next_turn_reads_them(
    client: Any, db: psycopg.Connection
) -> None:
    sid, space = _space(db)
    _, token = pair(db)
    hdr = {"Authorization": f"Bearer {token}"}
    check = space["blocks"][1]
    ops = {"base_revision": 1, "ops": [
        {"op": "tick", "block_id": check["block_id"], "item_id": check["items"][1]["item_id"], "done": True},
        {"op": "move", "block_id": check["block_id"], "after": "start"},
    ]}  # fmt: skip
    assert client.post(f"/v1/spaces/{sid}/ops", json=ops, headers=hdr).status_code == 200
    history = client.get(f"/v1/spaces/{sid}/history", headers=hdr).json()["items"]
    two = [(h["actor"], h["op"]["op"]) for h in history if h["revision"] == 2]
    assert two == [("owner", "tick"), ("owner", "move")]

    async def body(s: SpaceService) -> str:
        return str(await turn_tools(s, "com'è la valigia?", {})["read_space"](space_id=sid))

    read = in_turn(db, body)
    assert "revision 2" in read
    lines = read.splitlines()
    first = next(i for i, line in enumerate(lines) if '"block_id"' in line)
    assert '"type":"checklist"' in lines[first] and '"done":true' in lines[first]  # moved first, ticked


def test_a_change_tells_every_app_that_shows_spaces(client: Any, db: psycopg.Connection) -> None:
    from tests.live_app import live

    sid, _ = _space(db)
    device_id, token = pair(db)
    with live(client, token, device_id, extensions=SPACE_APP, contract="2.13") as app:
        mark = len(app.frames)
        add = {"base_revision": 1, "ops": [{"op": "add", "block": {"type": "divider"}}]}
        hdr = {"Authorization": f"Bearer {token}"}
        assert client.post(f"/v1/spaces/{sid}/ops", json=add, headers=hdr).status_code == 200
        frames = app.until(lambda f: (f.get("event") or {}).get("name") == "pisa.space.changed")
        events = [f.get("event") or {} for f in frames]
        changed = [e["value"] for e in events if e.get("name") == "pisa.space.changed"]
        assert changed == [{"spaceId": sid, "revision": 2}]
        assert {"type": "space.changed", "space_id": sid, "revision": 2}.items() <= app.sent[-1].items()
        assert mark < len(app.frames)
        app.check()


def test_a_tap_on_a_block_is_his_turn_and_a_gone_one_is_refused(
    client: Any, db: psycopg.Connection, secrets_key: str, fake_models: Any
) -> None:
    from tests.live_app import live

    sid, space = _space(db)
    check = space["blocks"][1]
    fake_models.default = "Sono i biglietti del treno."
    set_key(db, secrets_key)
    device_id, token = pair(db)
    with live(client, token, device_id, extensions=SPACE_APP, contract="2.13") as app:

        def ask(space_id: str, block_id: str, item_id: str | None, label: str) -> dict[str, Any]:
            said = {"source": "space", "surfaceId": f"space:{space_id}", "elementId": block_id}
            said |= {"label": label}
            said |= {"itemId": item_id} if item_id else {}
            body = {"threadId": app.thread, "runId": f"run-{uuid.uuid4()}", "messages": [],
                    "forwardedProps": {"pisa": {"ask": said}}}  # fmt: skip
            app.send({"op": "run", "input": body})
            ended = app.run_ends(body["runId"])[-1]["event"]
            app.cursor = len(app.sent)
            return ended

        ended = ask(sid, check["block_id"], check["items"][0]["item_id"], "biglietti")
        assert ended["type"] == "RUN_FINISHED", ended
        from pisa.services import session

        # the window as long as an hour: the next ask falls inside it however long the first turn took, so no
        # wall-clock race; then none, so the next one is judged on what it asks about
        session.DRAWING_ASK_EVERY_S = 3600.0
        try:
            soon = ask(sid, check["block_id"], None, "biglietti")
            assert (soon["type"], soon["code"]) == ("RUN_ERROR", "rate_limited")
            session.DRAWING_ASK_EVERY_S = 0.0  # the next ask at once
            gone = ask(sid, "b-not-there", None, "biglietti")
        finally:
            session.DRAWING_ASK_EVERY_S = 2.0
        assert gone["type"] == "RUN_ERROR" and "no longer there" in gone["message"]
        assert gone["code"] == "not_found"
        app.check()
    asked: Any = fake_models.seen_messages[-1]
    prompt = [p.content for m in asked for p in m.parts if isinstance(p, UserPromptPart)][-1]
    assert str(prompt).startswith("Sullo spazio «Firenze»:") and "drawing-label-" in str(prompt)
    stored = db.execute("SELECT content FROM messages WHERE role = 'user' ORDER BY created_at").fetchall()
    assert stored[-1][0] == "Sullo spazio «Firenze»: biglietti"


def test_an_ask_names_its_space_block_and_item_or_is_refused() -> None:
    from pisa.services.session_messages import SpaceAsk

    ok = SpaceAsk(space_id=str(uuid.uuid4()), block_id="b1", item_id="i2", label="x")
    assert ok.type == "space.ask"
    with pytest.raises(ValueError, match="block_id"):
        SpaceAsk(space_id=str(uuid.uuid4()), block_id="not ok!", label="x")
    asyncio.run(asyncio.sleep(0))


@pytest.mark.parametrize(
    ("name", "valid"),
    [("present_space", True), ("space_changed", True), ("space_ask", True),
     ("present_space_with_data", False), ("space_ask_without_block", False)],
)  # fmt: skip
def test_the_device_fixtures_parse_or_are_refused(name: str, valid: bool) -> None:
    import json

    import jsonschema
    from pydantic import ValidationError

    from tests.conftest import PROTOCOL_DIR
    from tests.live_app import message_of

    raw = json.loads(
        (PROTOCOL_DIR / "fixtures" / ("valid" if valid else "invalid") / f"{name}.json").read_text()
    )
    schema = json.loads((PROTOCOL_DIR / "schema" / "pisa-device-protocol.v1.json").read_text())
    checker = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
    assert checker.is_valid(raw) is valid
    if valid:
        assert message_of(raw).model_dump(mode="json", by_alias=True)["type"] == raw["type"]
    else:
        with pytest.raises(ValidationError):
            message_of(raw)


def test_a_tap_s_label_on_a_place_or_an_event_is_kept_as_their_marks(
    client: Any, db: psycopg.Connection, secrets_key: str, fake_models: Any
) -> None:
    """The app's label for a tapped item at a Google place, or an event, is what it showed: Google's or
    Ticketmaster's words. His turn keeps the item's own words and marks instead, never the label."""
    from pisa.ports.spaces import Grounding
    from tests.live_app import live
    from tests.spaces_support import place

    cafe = place(db)

    async def body(s: SpaceService) -> tuple[str, dict[str, Any]]:
        sid = (await s.create("Firenze", "it-IT"))["space_id"]
        slot = {"start": "2026-12-12T09:00", "title": "Colazione", "place_id": cafe}
        ops = [{"op": "add", "block": {"type": "schedule", "items": [slot]}},
               {"op": "add", "block": {"type": "events", "items": [{"tm_event_id": "Z1aaa"}]}}]  # fmt: skip
        await s.change(sid, 0, ops, actor="pisa", turn_id="t-1", grounding=Grounding(places={cafe: "google"}))
        return sid, await s.read(sid, filled=False)

    sid, space = run(db, body)
    schedule, events = space["blocks"]
    fake_models.default = "Ok."
    set_key(db, secrets_key)
    device_id, token = pair(db)
    from pisa.services import session

    session.DRAWING_ASK_EVERY_S = 0.0
    try:
        with live(client, token, device_id, extensions=SPACE_APP, contract="2.13") as app:
            taps = ((schedule, schedule["items"][0]["item_id"], "Caffè Fittizio, Via Finta 1"),
                    (events, None, "Quartetto Esempio alla Sala Esempio"))  # fmt: skip
            for block, item, label in taps:
                said = {"source": "space", "surfaceId": f"space:{sid}", "elementId": block["block_id"],
                        "label": label} | ({"itemId": item} if item else {})  # fmt: skip
                body_ = {"threadId": app.thread, "runId": f"run-{uuid.uuid4()}", "messages": [],
                         "forwardedProps": {"pisa": {"ask": said}}}  # fmt: skip
                app.send({"op": "run", "input": body_})
                assert app.run_ends(body_["runId"])[-1]["event"]["type"] == "RUN_FINISHED"
                app.cursor = len(app.sent)
            app.check()
    finally:
        session.DRAWING_ASK_EVERY_S = 2.0
    stored = [r[0] for r in db.execute(
        "SELECT content FROM messages WHERE role = 'user' ORDER BY created_at").fetchall()]  # fmt: skip
    assert stored[-2] == f"Sullo spazio «Firenze»: Colazione ⟦place:{cafe}⟧"
    assert stored[-1] == "Sullo spazio «Firenze»: ⟦event:Z1aaa⟧"
