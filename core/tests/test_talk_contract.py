"""A talk's channel shows its surfaces at the contract the phone negotiated (2.14's `pisa.places` included),
read at each show: a phone that reconnects during the talk is read again. The talk takes the live session's
contract, else the one the device last negotiated, else none."""

import asyncio
import json
import uuid
from typing import Any

from pisa.api.talk import talk_contract
from pisa.api.talk_channel import TalkChannel
from pisa.services.session_registry import SessionRegistry
from tests.test_contract_2_14 import _findings_present  # pyright: ignore[reportPrivateUsage]
from tests.test_live_v2_frames import DEVICE, FULL, session
from tests.test_talk_channel_v2 import THREAD


def _channel(contract: Any) -> tuple[TalkChannel, list[dict[str, Any]]]:
    frames: list[dict[str, Any]] = []
    ch = TalkChannel(DEVICE, THREAD, "it-IT", contract=contract)
    ch.attach(lambda text: frames.append(json.loads(text)))
    return ch, frames


def _shown_pisa(frames: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The `pisa` of each a2ui surface the channel sent."""
    return [
        f["event"]["content"]["pisa"]
        for f in frames
        if f.get("event", {}).get("type") == "ACTIVITY_SNAPSHOT"
        and f["event"].get("activityType") == "a2ui-surface"
    ]


def _present() -> dict[str, Any]:
    body = _findings_present()
    return {"type": "talk.present", "id": str(uuid.uuid4()), "object": body["object"], "focus": "take",
            "purpose": body["purpose"]}  # fmt: skip


def test_a_findings_surface_in_a_talk_names_its_places_from_2_14_only() -> None:
    for contract, named in (("2.14", True), ("2.13", False), (None, False)):
        ch, frames = _channel(lambda contract=contract: contract)
        ch.out(_present())
        [pisa] = _shown_pisa(frames)
        assert ("places" in pisa) is named, contract


def test_the_contract_is_read_at_each_show_so_a_reconnect_counts() -> None:
    now: list[str | None] = ["2.13"]
    ch, frames = _channel(lambda: now[0])
    ch.out(_present())
    now[0] = "2.14"  # the phone reconnected mid-talk at 2.14
    ch.out(_present())
    assert ["places" in pisa for pisa in _shown_pisa(frames)] == [False, True]


def _negotiated(contract: str | None) -> Any:
    return type(FULL)(FULL.catalogs, FULL.rings, FULL.mcp_apps, FULL.extensions, contract=contract)


def test_the_talk_takes_the_live_session_s_contract_else_the_last_known_else_none() -> None:
    sessions = SessionRegistry()
    device = uuid.UUID(DEVICE)
    contract = talk_contract(sessions, device)
    assert contract() is None  # never connected since the start
    first = session(_negotiated("2.13"))
    asyncio.run(sessions.register(first))
    assert contract() == "2.13"
    sessions.unregister(first)
    second = session(_negotiated("2.14"))
    asyncio.run(sessions.register(second))
    assert contract() == "2.14"  # the phone reconnected: the new session's
    sessions.unregister(second)
    assert sessions.session(device) is None and contract() == "2.14"  # gone: the last one it negotiated
