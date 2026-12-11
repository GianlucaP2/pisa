"""`GET /v1/conversations` and `GET /v1/conversations/{id}/turns`: what a relaunched app reads back of the
conversations the server kept, and what each turn showed (migration core 0049, `messages.shown`).

Synthetic data only."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from tests.conftest import pair_v2, pair_v2_key
from tests.test_conversation_delete import signed, thread

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def conversation(db: psycopg.Connection, device_id: str, lines: list[tuple[str, str]], at: datetime) -> str:
    """A conversation of this device's with these (role, text) messages, a minute apart from `at`."""
    cid = uuid.uuid4()
    last = at + timedelta(minutes=len(lines))
    db.execute(
        "INSERT INTO conversations (id, device_id, started_at, last_message_at) VALUES (%s, %s, %s, %s)",
        (cid, device_id, at, last),
    )
    for n, (role, text) in enumerate(lines):
        db.execute(
            "INSERT INTO messages (conversation_id, role, content, lang, created_at) "
            "VALUES (%s, %s, %s, 'it-IT', %s)",
            (cid, role, text, at + timedelta(minutes=n)),
        )
    return str(cid)


def test_the_list_is_newest_first_with_its_first_line_and_count_and_pages(client, db) -> None:  # type: ignore[no-untyped-def]
    device, token = pair_v2(db)
    auth = {"Authorization": f"Bearer {token}"}
    long_words = "parlami della gita di sabato " * 6
    old = conversation(db, device, [("user", "ciao"), ("assistant", "Ciao!")], NOW)
    mid = conversation(
        db,
        device,
        [("user", long_words), ("assistant", "Sì."), ("user", "e domenica?"), ("assistant", "No.")],
        NOW + timedelta(days=1),
    )  # fmt: skip
    new = conversation(
        db, device, [("user", "che ore sono?"), ("assistant", "Le nove.")], NOW + timedelta(days=2)
    )
    db.execute(  # opened by "Nuova conversazione", nothing said yet: not listed
        "INSERT INTO conversations (id, device_id, started_at, last_message_at) VALUES (%s, %s, %s, %s)",
        (uuid.uuid4(), device, NOW + timedelta(days=3), NOW + timedelta(days=3)),
    )
    other, _ = pair_v2(db)
    conversation(db, other, [("user", "segreto di un altro")], NOW)

    got = client.get("/v1/conversations", headers=auth)
    assert got.status_code == 200, got.text
    body = got.json()
    assert [c["id"] for c in body["items"]] == [new, mid, old]
    first = body["items"][1]
    assert len(first["first_line"]) <= 80 and first["first_line"].startswith("parlami della gita")
    assert first["turn_count"] == 2  # the user's turns
    assert first["started_at"].startswith("2026-12-02T09:00") and first["last_at"].startswith(
        "2026-12-02T09:04"
    )
    assert body["items"][0]["first_line"] == "che ore sono?"
    assert body["next_before"] is None
    assert "segreto" not in got.text

    page = client.get("/v1/conversations?limit=2", headers=auth).json()
    assert [c["id"] for c in page["items"]] == [new, mid] and page["next_before"] == mid
    rest = client.get(f"/v1/conversations?limit=2&before={page['next_before']}", headers=auth).json()
    assert [c["id"] for c in rest["items"]] == [old] and rest["next_before"] is None
    assert client.get("/v1/conversations?limit=0", headers=auth).status_code == 400


def test_the_turns_come_back_in_order_and_page_back_from_the_newest(client, db) -> None:  # type: ignore[no-untyped-def]
    device, token = pair_v2(db)
    auth = {"Authorization": f"Bearer {token}"}
    cid = conversation(
        db, device, [("user", "uno"), ("assistant", "Uno."), ("user", "due"), ("assistant", "Due.")], NOW
    )
    got = client.get(f"/v1/conversations/{cid}/turns", headers=auth)
    assert got.status_code == 200, got.text
    turns = got.json()["turns"]
    assert [(t["role"], t["text"]) for t in turns] == [
        ("user", "uno"), ("assistant", "Uno."), ("user", "due"), ("assistant", "Due."),
    ]  # fmt: skip
    assert turns[0]["at"].startswith("2026-12-01T09:00") and turns[0]["spoken"] is False
    assert turns[0]["shown"] == [] and got.json()["next_before"] is None
    newest = client.get(f"/v1/conversations/{cid}/turns?limit=3", headers=auth).json()
    assert [t["text"] for t in newest["turns"]] == ["Uno.", "due", "Due."]
    older = client.get(f"/v1/conversations/{cid}/turns?limit=3&before={newest['next_before']}", headers=auth)
    assert [t["text"] for t in older.json()["turns"]] == ["uno"] and older.json()["next_before"] is None
    # another device's conversation, and one that doesn't exist: 404, never its words
    other, _ = pair_v2(db)
    theirs = conversation(db, other, [("user", "segreto")], NOW)
    for unknown in (theirs, str(uuid.uuid4())):
        refused = client.get(f"/v1/conversations/{unknown}/turns", headers=auth)
        assert refused.status_code == 404 and refused.json()["error"]["code"] == "not_found"
        assert "segreto" not in refused.text


def test_an_unpaired_caller_is_401(client, db) -> None:  # type: ignore[no-untyped-def]
    device, _ = pair_v2(db)
    cid = conversation(db, device, [("user", "ciao")], NOW)
    for path in ("/v1/conversations", f"/v1/conversations/{cid}/turns"):
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"Authorization": "Bearer not-a-token"}).status_code == 401


class Phone:
    """A device that draws notes, and says it shows them."""

    kinds = frozenset({"note"})
    blocks = None

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def present(self, message: dict[str, Any]) -> tuple[str, str]:
        self.sent.append(message)
        return "shown", "phone"

    async def focus(self, *_: Any) -> tuple[str, str]:
        return "shown", "phone"

    async def close(self, _: str) -> bool:
        return True

    async def card(self, *_: Any) -> bool:
        return True


def test_a_turn_keeps_what_it_showed_as_sent_and_a_voice_turn_is_marked_spoken(  # type: ignore[no-untyped-def]
    client, db, secrets_key
) -> None:
    import json

    from pydantic_ai.models.function import DeltaToolCall

    from pisa.services.conversation import ConversationService
    from tests.conftest import FAKE_KEY, Clock, FakeModels, dsn
    from tests.gateway_env import gateway, run
    from tests.owner import owner_at

    device, token = pair_v2(db)
    auth = {"Authorization": f"Bearer {token}"}
    clock, fake = Clock(NOW), FakeModels()
    calls = 0

    async def model(messages, info):  # type: ignore[no-untyped-def]
        nonlocal calls
        calls += 1
        if calls == 1:
            args = {"title": "Spesa", "lines": ["pane", "latte"]}
            yield {0: DeltaToolCall(name="show_note", json_args=json.dumps(args), tool_call_id="n1")}
        else:
            yield "Ecco la spesa."

    fake.default = model
    phone = Phone()

    async def go() -> None:
        async with gateway(dsn(db), secrets_key, fake, clock) as (gw, pool, keys):
            async with pool.connection() as conn:
                await keys.set(conn, "openai", FAKE_KEY)
            service = ConversationService(pool, gw, owner=owner_at(), clock=clock)

            async def emit(delta: str, final: bool) -> None:
                pass

            await service.respond(
                uuid.UUID(device), "mostrami la spesa", "it-IT", emit, trace_id="a", device=phone
            )
            await service.respond(uuid.UUID(device), "grazie", "it-IT", emit, trace_id="b", voice=True)
            assert await service.spoken(uuid.UUID(device), "b", "Prego, a dopo.")

    run(go)
    (item,) = client.get("/v1/conversations", headers=auth).json()["items"]
    turns = client.get(f"/v1/conversations/{item['id']}/turns", headers=auth).json()["turns"]
    assert [t["role"] for t in turns] == ["user", "assistant", "user", "assistant"]
    assert [t["spoken"] for t in turns] == [False, False, True, True]
    assert turns[3]["text"] == "Prego, a dopo."  # what the voice said, as in the chat
    (shown,) = turns[1]["shown"]
    sent = phone.sent[0]["object"]
    assert shown == {"kind": "note", "object_id": sent["object_id"], "revision": sent["revision"],
                     "ref": None, "data": sent["data"]}  # fmt: skip
    assert shown["data"]["title"] == "Spesa" and "latte" in json.dumps(shown["data"])
    assert turns[0]["shown"] == [] and turns[2]["shown"] == [] and turns[3]["shown"] == []


def test_erasing_the_conversation_takes_what_it_showed_and_nothing_stays_readable(client, db) -> None:  # type: ignore[no-untyped-def]
    device, token, key = pair_v2_key(db, "Phone A")
    auth = {"Authorization": f"Bearer {token}"}
    cid = conversation(db, device, [("user", "zebrapane"), ("assistant", "Nota.")], NOW)
    db.execute(
        "UPDATE messages SET shown = %s WHERE conversation_id = %s AND role = 'assistant'",
        (Jsonb([{"kind": "note", "object_id": "note:1", "revision": 1, "ref": None,
                 "data": {"title": "tracciaunica"}}]), cid),
    )  # fmt: skip
    seen = client.get(f"/v1/conversations/{cid}/turns", headers=auth)
    assert "tracciaunica" in seen.text
    gone = client.delete(
        f"/v1/conversations/{thread(device)}", headers=signed(client, auth, device, key, thread(device))
    )
    assert gone.status_code == 204
    assert client.get(f"/v1/conversations/{cid}/turns", headers=auth).status_code == 404
    assert client.get("/v1/conversations", headers=auth).json()["items"] == []
    assert db.execute("SELECT count(*) FROM messages WHERE shown IS NOT NULL").fetchone() == (0,)
