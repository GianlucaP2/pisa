"""A shown view is confirmed by the phone, and every refusal or non-confirmation names its reason (D-184 §2).

SCAN-2 (build 77, server 0.1.17): `show_places` failed twice in 0.1 ms, refused before it ran (its arguments
broke the tool's own schema: more `fits` than the card keeps, a `why` over the card's line); `show_places` ran
with 24 places found but `shown: false`; `show_sheet` was never confirmed.
"""

from typing import Any

import psycopg

from tests.research_world import ids
from tests.test_places import auth  # noqa: F401 (the fixture: every provider configured)
from tests.test_research_eval import Args, Returns, research


def three(r: Returns) -> list[str]:
    return ids([text for name, text in r if name == "map_search"][-1])[:3]


def model_call(r: Returns) -> dict[str, Any]:
    """show_places as a model writes it: three places of the turn's search, each with a long `why`, four
    `fits`, seven checks (every limit of the schema a little over)."""
    return {
        "title": "Terrazze sul fiume, aperte ora",
        "request": "tre posti con terrazza sul fiume, aperti adesso",
        "places": [
            {
                "place_id": place,
                "why": "Terrazza tranquilla sul Naviglio, aperta fino a tardi, cucina lombarda di stagione "
                "e un menu breve che cambia ogni settimana; ci si arriva a piedi in pochi minuti dal centro, "
                "senza attraversare strade trafficate, e a quest'ora ha ancora tavoli liberi.",
                "fits": ["tranquillo", "non una catena", "all'aperto", "vicino a dove sei adesso, a piedi"],
                "checks": [
                    {"requirement": f"requisito numero {n} abbastanza descrittivo " * 2, "status": "likely"}
                    for n in range(7)
                ],
            }
            for place in three(r)
        ],
    }


def test_show_places_with_a_model_s_long_arguments_runs(db: psycopg.Connection, secrets_key: str) -> None:
    steps: list[tuple[str, Args]] = [
        ("map_search", {"query": "osteria naviglio", "provider": "google"}),
        ("show_places", model_call),
    ]
    turn = research(db, secrets_key, "Tre posti con terrazza sul fiume?", steps)
    assert [n for n, _ in turn.returns if n == "show_places"] == ["show_places"]
    assert turn.cards, turn.reply
    assert all(len(p["why"]) <= 200 and len(p["fits"]) <= 3 for p in turn.cards[-1]["places"])


# --- the presenter names every refusal ----------------------------------------------------------------------
import asyncio  # noqa: E402
from datetime import date  # noqa: E402

from pisa.brain.present_tools import Presenter, refusal_code  # noqa: E402


class Phone:
    kinds = frozenset({"places", "sheet", "note"})

    def __init__(self, answer: tuple[str, ...] | None) -> None:
        self.answer = answer

    async def present(self, message: dict[str, Any]) -> tuple[str, ...] | None:
        return self.answer

    async def focus(self, present_id: str, object_id: str, highlight: str | None) -> None:
        return None

    async def close(self, object_id: str) -> bool:
        return True

    async def card(self, kind: str, title: str, lines: list[str]) -> bool:
        return True


def shown(device: Any, kind: str = "places") -> Any:
    p = Presenter(device=device, words="", lang="it-IT", today=date(2026, 10, 31), objects={})

    async def go() -> Any:
        from pisa.domain import decisions

        with decisions.collecting():
            return await p.show("show_x", kind, f"{kind}:x", "", "take", data={})

    return asyncio.run(go())


def test_no_answer_in_time_is_ack_timeout() -> None:
    ack = shown(Phone(None))
    assert (ack.status, ack.reason) == ("sent_unconfirmed", "ack_timeout")
    assert "ack_timeout" in ack.text()


def test_a_kind_the_app_does_not_list_is_not_on_device_kinds() -> None:
    ack = shown(Phone(("shown", "phone")), "compare")
    assert (ack.status, ack.reason) == ("unsupported", "not_on_device_kinds")


def test_a_refusal_of_the_phone_carries_its_code() -> None:
    ack = shown(Phone(("unsupported", "none", "refused_by_device:block_not_drawn")))
    assert ack.reason == "refused_by_device:block_not_drawn" and "block_not_drawn" in ack.text()


def test_no_device_is_named() -> None:
    assert shown(None).reason == "no_device"


def test_a_phone_s_free_text_is_never_a_code() -> None:
    assert (
        refusal_code("refused_by_device", "Non posso mostrare la tabella di Mario")
        == "refused_by_device:other"
    )
    assert refusal_code("refused_by_device", "block_not_drawn") == "refused_by_device:block_not_drawn"


# --- the session matches and names the phone's ack ----------------------------------------------------------
import json  # noqa: E402
import uuid  # noqa: E402
from datetime import UTC, datetime  # noqa: E402

from pisa.services.agui import LiveSession  # noqa: E402
from pisa.services.devices import Device  # noqa: E402
from pisa.services.session import DeviceSession  # noqa: E402
from pisa.services.session_messages import Present  # noqa: E402
from tests.live_app import FULL  # noqa: E402

DEVICE = "00000000-0000-4000-8000-0000000000d1"
NOTE = {"object_id": "note:n1", "kind": "note", "revision": 1,
        "data": {"title": "t", "lines": ["x"], "kind": "info"}}  # fmt: skip


class Wire:
    acknowledges = True


def session() -> DeviceSession:
    device = Device(uuid.UUID(DEVICE), "iPhone", "ios", datetime(2026, 10, 20, tzinfo=UTC), None, None)
    live = LiveSession(DEVICE)
    live.attach(lambda text: None)
    return DeviceSession(Wire(), device, object(), live, FULL)  # type: ignore[arg-type]


def frame(i: int) -> Present:
    msg = {"type": "present", "present_id": f"0000000{i}-0000-4000-8000-000000000000", "reply_to": None,
           "object": NOTE, "purpose": "", "focus": "take", "lang": "it-IT"}  # fmt: skip
    return Present.model_validate_json(json.dumps(msg))


def ack(status: str, **more: Any) -> dict[str, Any]:
    return {"surfaceId": "note:n1", "status": status, "surface": "phone", **more}


def test_two_presents_of_one_object_are_each_confirmed() -> None:
    async def go() -> list[Any]:
        s = session()
        a = asyncio.create_task(s.ask(frame(1).present_id, frame(1)))
        b = asyncio.create_task(s.ask(frame(2).present_id, frame(2)))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await s.custom("pisa.surface.ack", ack("shown"))
        await s.custom("pisa.surface.ack", ack("shown"))
        return [await a, await b]

    first, second = asyncio.run(go())
    assert first[0] == "shown" and second[0] == "shown"


def test_a_refusal_ack_names_the_phone_s_reason() -> None:
    async def go() -> Any:
        s = session()
        a = asyncio.create_task(s.ask(frame(1).present_id, frame(1)))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await s.custom("pisa.surface.ack", ack("unsupported", surface="none", reason="block_not_drawn"))
        return await a

    assert asyncio.run(go()) == ("unsupported", "none", "refused_by_device:block_not_drawn")


def test_a_malformed_ack_ends_the_wait_named() -> None:
    from pisa.services.session import FrameError

    async def go() -> Any:
        s = session()
        a = asyncio.create_task(s.ask(frame(1).present_id, frame(1)))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        try:
            await s.custom("pisa.surface.ack", ack("rendered"))
        except FrameError:
            pass
        return await a

    result = asyncio.run(go())
    assert result[0] == "unavailable" and result[2] == "invalid_ack:status"
