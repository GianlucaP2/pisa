"""D-183 (E1's B1): the reply a turn stores (`messages.content`, through `_save_reply`, and the spoken text
that replaces it) holds a Google place as its mark (⟦place:id⟧), never Google's name. The history (`turns`)
names the place again from a fresh read, as it does for what the turn showed.

Synthetic data only (tests/research_world.py)."""

import uuid
from typing import Any

from pisa.services import conversation_history
from tests.places_env import PlaceEnv, run_places
from tests.research_world import ResearchWorld, ids
from tests.test_research_eval import NOW, research

PONTE = "Osteria sul Ponte"


def _replies(db: Any) -> list[tuple[uuid.UUID, str]]:
    return [
        (r[0], r[1])
        for r in db.execute(
            "SELECT conversation_id, content FROM messages WHERE role = 'assistant' ORDER BY id"
        ).fetchall()
    ]


def test_the_stored_reply_holds_the_places_mark_and_the_history_names_it_again(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    world = ResearchWorld()
    turn = research(
        db,
        secrets_key,
        "Un ristorante con terrazza sul naviglio?",
        [("map_search", {"query": "terrazza naviglio", "provider": "google"})],
        f"{PONTE}, 4.5 stelle, aperto fino alle 23:00.",
        world=world,
    )
    found = ids(turn.result("map_search"))
    assert PONTE in turn.result("map_search")  # the running turn had Google's name
    [(conversation, content)] = _replies(db)
    assert PONTE not in content  # stored: the mark, never Google's name
    assert f"⟦place:{found[0]}⟧" in content
    assert turn.device is not None
    device = turn.device

    async def read(env: PlaceEnv) -> list[dict[str, Any]]:
        async with env.pool.connection() as conn:
            page = await conversation_history.turns(conn, device, conversation, 50, None, places=env.places)
        assert page is not None
        return page[0]

    before = len(world.routes("google.details"))
    messages = run_places(db, secrets_key, world, NOW, read, keys=("google",))
    assert len(world.routes("google.details")) > before  # named again from a fresh read, not a copy
    reply = messages[-1]
    assert reply["role"] == "assistant" and reply["text"].startswith(f"{PONTE}, ")
    assert "⟦" not in reply["text"]


def test_the_spoken_reply_that_replaces_it_holds_the_mark_too(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    world = ResearchWorld()
    replaced: list[bool] = []

    async def speak(service: Any) -> None:  # the talk's voice said it: its words replace the reply
        async with service._pool.connection() as conn:
            [device] = await (await conn.execute("SELECT device_id FROM conversations")).fetchone()
        replaced.append(await service.spoken(device, "t", f"{PONTE} ha la terrazza."))

    turn = research(
        db,
        secrets_key,
        "Un ristorante con terrazza sul naviglio?",
        [("map_search", {"query": "terrazza naviglio", "provider": "google"})],
        "Ecco un posto con la terrazza.",
        world=world,
        voice=True,
        then=speak,
    )
    found = ids(turn.result("map_search"))
    assert replaced == [True]
    [(_, content)] = _replies(db)
    assert PONTE not in content and content == f"⟦place:{found[0]}⟧ ha la terrazza."
