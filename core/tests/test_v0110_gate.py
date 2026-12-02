"""The v0.1.10 gate's missing properties (synthetic rows only):

- a yes from a device that was revoked acts nothing: its signed resume, made over a challenge issued before
  the revoke, is refused, and the card is not decided;
- a signed yes replayed after it acted acts once: the same resume again is refused, a second yes cannot be
  signed, and the executor ran once;
- a calendar-opened storyline, like a chat-opened one, survives a mail disconnect (migration 0038's point)."""

import uuid
from typing import Any

import psycopg

from pisa.services import intake_purge, storylines
from pisa.services.devices import revoke_device
from tests.conftest import dsn
from tests.gateway_env import run
from tests.phone_signing import register, signed_approval
from tests.test_approvals_v2 import auth, create, device, ran  # noqa: F401 (the fixtures)
from tests.test_pair_cli import on_db
from tests.test_v018_retention import _item  # pyright: ignore[reportPrivateUsage]


def _status(db: psycopg.Connection, approval_id: str) -> str:
    return db.execute("SELECT status FROM approvals WHERE id = %s", (approval_id,)).fetchone()[0]  # type: ignore[index]


def test_a_yes_from_a_revoked_device_acts_nothing(client, device, ran, db) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    device_id, token = device
    key = register(client, auth(token))
    approval_id = create(client, device_id, biometric=True)
    resume = signed_approval(client, auth(token), key, approval_id)  # signed before the revoke
    on_db(db, lambda c: revoke_device(c, uuid.UUID(device_id)))
    refused = client.post(f"/v1/approvals/{approval_id}/resume", headers=auth(token), json=resume)
    assert refused.status_code == 401 and refused.json()["error"]["code"] == "device_revoked"
    assert ran == [] and _status(db, approval_id) != "approved" and _status(db, approval_id) != "done"


def test_a_signed_yes_replayed_after_it_acted_acts_once(client, device, ran, db) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    device_id, token = device
    key = register(client, auth(token))
    approval_id = create(client, device_id, biometric=True)
    resume = signed_approval(client, auth(token), key, approval_id)
    url = f"/v1/approvals/{approval_id}/resume"
    first = client.post(url, headers=auth(token), json=resume)
    assert first.status_code == 200, first.text
    replayed = client.post(url, headers=auth(token), json=resume)
    assert replayed.status_code in (401, 409), replayed.text
    # a second yes cannot even be signed: the decided card issues no new challenge
    body = {"action": "approval", "approval_id": approval_id, "interrupt_id": f"int-{approval_id}"}
    second = client.post("/v1/phone/challenge", headers=auth(token), json=body)
    assert second.status_code == 409 and second.json()["error"]["code"] == "approval_decided"
    assert len(ran) == 1 and _status(db, approval_id) == "done"


def test_a_calendar_opened_storyline_survives_a_mail_disconnect(db: psycopg.Connection) -> None:
    async def go() -> dict[str, Any]:
        async with await psycopg.AsyncConnection.connect(dsn(db), autocommit=True) as conn:
            await storylines._new_storyline(conn, _item("calendar", "ev-1"), "purchase_delivery", None)  # pyright: ignore[reportPrivateUsage]
            await storylines._new_storyline(conn, _item("mail", "m-1"), "purchase_delivery", None)  # pyright: ignore[reportPrivateUsage]
            return await intake_purge.purge_derived(conn, "mail")

    counts = run(go)
    assert counts["storyline"] == 1
    assert db.execute("SELECT source FROM storyline").fetchall() == [("calendar",)]
