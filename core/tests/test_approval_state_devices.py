"""Where `pisa.approval.state` goes: an approval made for a device (a card raised in that device's turn) is
told only to that device's socket; one that names no device (made outside any user's turn) was delivered to
every device, so each may hold its interrupt and each is told."""

import asyncio
import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

from pisa.services.session_registry import SessionRegistry
from tests.conftest import pair_v2

PAYLOAD = {"calendar": "primary", "title": "Lunch", "start": "2026-10-21T12:30:00+02:00", "lang": "en-US"}


class Socket:
    """A device's live socket: the states it was told."""

    def __init__(self, device_id: uuid.UUID) -> None:
        self.device = SimpleNamespace(id=device_id)
        self.negotiated = SimpleNamespace(contract=None)
        self.closed = False
        self.told: list[dict[str, Any]] = []

    async def approval_state(self, state: dict[str, Any]) -> bool:
        self.told.append(state)
        return True


def _registry(*devices: uuid.UUID) -> tuple[SessionRegistry, list[Socket]]:
    sessions = SessionRegistry()
    sockets = [Socket(d) for d in devices]
    for socket in sockets:
        asyncio.run(sessions.register(socket))  # type: ignore[arg-type]
    return sessions, sockets


def test_an_approval_s_state_goes_only_to_its_device_s_socket() -> None:
    mine, other = uuid.uuid4(), uuid.uuid4()
    sessions, (a, b) = _registry(mine, other)
    state = {"approval_id": str(uuid.uuid4()), "state": "rejected", "by": "watch"}
    assert asyncio.run(sessions.approval_state(mine, state)) == 1
    assert a.told == [state] and b.told == []


def test_an_approval_with_no_device_tells_every_socket() -> None:
    sessions, sockets = _registry(uuid.uuid4(), uuid.uuid4())
    state = {"approval_id": str(uuid.uuid4()), "state": "expired", "by": "server"}
    assert asyncio.run(sessions.approval_state(None, state)) == 2
    assert [s.told for s in sockets] == [[state], [state]]


class Live:
    """The process's live sockets, faked: which devices got the interrupt, and each state told."""

    def __init__(self) -> None:
        self.interrupts: list[uuid.UUID] = []
        self.states: list[tuple[object | None, str]] = []

    async def approval(self, device_id: object, approval: Any) -> bool:
        self.interrupts.append(device_id)  # type: ignore[arg-type]
        return True

    async def action_done(self, device_id: object, done: dict[str, Any]) -> bool:
        return True

    async def approval_state(self, device_id: object | None, state: dict[str, Any]) -> int:
        self.states.append((device_id, state["state"]))
        return 1

    def contract_of(self, device_id: uuid.UUID) -> str | None:
        return None


def _lunch(approvals: Any, device_id: uuid.UUID | None) -> Any:
    return approvals.create("calendar_create", "Add «Lunch» on Wednesday?", ["Wednesday 12:30"], PAYLOAD,
                            device_id=device_id, lang="en-US")  # fmt: skip


def test_a_card_for_no_device_reaches_every_device_and_its_state_names_none(client, db, clock) -> None:  # type: ignore[no-untyped-def]
    """The broadcast's reason: a card made outside any turn names no device, and its interrupt goes to every
    paired device, so each one's socket may hold it."""
    first, second = (uuid.UUID(pair_v2(db, name)[0]) for name in ("iPhone", "iPad"))
    approvals, live = client.app.state.runtime.approvals, Live()
    approvals._live = lambda: live
    view = client.portal.call(lambda: _lunch(approvals, None))
    assert sorted(live.interrupts) == sorted([first, second])
    clock.now += timedelta(minutes=11)
    assert client.portal.call(approvals.expire) == 1
    assert live.states == [(None, "expired")] and view["id"]


def test_a_card_for_one_device_reaches_only_it_and_its_state_names_it(client, db, clock) -> None:  # type: ignore[no-untyped-def]
    first = uuid.UUID(pair_v2(db, "iPhone")[0])
    pair_v2(db, "iPad")
    approvals, live = client.app.state.runtime.approvals, Live()
    approvals._live = lambda: live
    client.portal.call(lambda: _lunch(approvals, first))
    assert live.interrupts == [first]
    clock.now += timedelta(minutes=11)
    assert client.portal.call(approvals.expire) == 1
    assert live.states == [(first, "expired")]
