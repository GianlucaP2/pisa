"""Spaces and erasure: DELETE /v1/spaces/{id} takes a space and its history; spaces are a family of their own
(`spaces`), so his erase by age and his erase of everything (`pisa client erase all`) take them; his data
export carries them (the signed `POST /v1/data/export`, contract 2.15). Synthetic data only."""

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from pisa.domain import erase as erase_rules
from pisa.services import erase
from pisa.services.spaces import SpaceService
from tests.conftest import pair_v2_key
from tests.phone_signing import export
from tests.spaces_support import run

TEXT = {"type": "text", "text": "Day one"}


def _space(db: psycopg.Connection, title: str = "Firenze") -> str:
    async def body(s: SpaceService) -> str:
        sid = (await s.create(title, "it-IT"))["space_id"]
        await s.change(sid, 0, [{"op": "add", "block": TEXT}], actor="pisa", turn_id="t-1")
        return sid

    return str(run(db, body))


def _count(db: psycopg.Connection, table: str) -> int:
    row = db.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))).fetchone()
    return int(row[0]) if row else 0


def test_spaces_are_an_erase_family_and_in_erase_all() -> None:
    assert "spaces" in erase_rules.FAMILY_NAMES
    # a space's blocks and ops cascade with it; an active space's old ops (and their inverses) go by age
    assert [p.table for p in erase_rules.FAMILIES["spaces"]] == ["spaces", "space_ops"]


def test_an_erase_of_spaces_takes_those_changed_before_the_day(
    db: psycopg.Connection, app_settings: Any
) -> None:
    old, new = _space(db, "Vecchio"), _space(db, "Nuovo")
    long_ago = datetime.now(UTC) - timedelta(days=40)
    db.execute("UPDATE spaces SET updated_at = %s, created_at = %s WHERE id = %s", (long_ago, long_ago, old))

    async def go(before: date) -> None:
        async with await psycopg.AsyncConnection.connect(app_settings.database_url, autocommit=True) as conn:
            await erase.delete(conn, "spaces", before, app_settings.timezone, datetime.now(UTC))

    asyncio.run(go(date.today() - timedelta(days=10)))
    left = [str(r[0]) for r in db.execute("SELECT id FROM spaces").fetchall()]
    assert left == [new]
    asyncio.run(go(date.today() + timedelta(days=1)))  # everything, up to now
    assert _count(db, "spaces") == _count(db, "space_blocks") == _count(db, "space_ops") == 0


def test_an_erase_by_age_takes_an_active_space_s_old_ops_and_their_inverses(
    db: psycopg.Connection, app_settings: Any
) -> None:
    sid = _space(db)

    async def later(s: SpaceService) -> None:
        await s.change(sid, 1, [{"op": "add", "block": {"type": "text", "text": "Day two"}}], actor="owner")

    run(db, later)
    long_ago = datetime.now(UTC) - timedelta(days=40)
    db.execute("UPDATE space_ops SET at = %s WHERE revision = 1", (long_ago,))

    async def go() -> None:
        async with await psycopg.AsyncConnection.connect(app_settings.database_url, autocommit=True) as conn:
            await erase.delete(conn, "spaces", date.today() - timedelta(days=10), app_settings.timezone,
                               datetime.now(UTC))  # fmt: skip

    asyncio.run(go())
    assert [r[0] for r in db.execute("SELECT revision FROM space_ops").fetchall()] == [2]
    assert _count(db, "spaces") == 1 and _count(db, "space_blocks") == 2  # the space itself stays


def test_delete_and_export_over_rest(client: Any, db: psycopg.Connection) -> None:
    sid = _space(db)
    device_id, token, key = pair_v2_key(db)
    hdr = {"Authorization": f"Bearer {token}"}
    exported = export(client, hdr, key, "spaces", f"device-{device_id}")
    assert exported.status_code == 200, exported.text
    doc = exported.json()
    assert doc["family"] == "spaces"
    (space,) = doc["spaces"]
    assert space["space_id"] == sid and space["blocks"][0]["text"] == "Day one"
    assert space["history"][0]["actor"] == "pisa"
    assert space["history"][0]["inverse"] == [{"op": "remove", "block_id": space["blocks"][0]["block_id"]}]
    assert client.delete(f"/v1/spaces/{sid}", headers=hdr).status_code == 204
    assert client.get(f"/v1/spaces/{sid}", headers=hdr).status_code == 404
    assert _count(db, "space_ops") == 0
    assert export(client, hdr, key, "spaces", f"device-{device_id}").json()["spaces"] == []


def test_the_export_holds_every_op_with_its_inverse_and_no_code_filled_field(db: psycopg.Connection) -> None:
    sid = _space(db)
    pid = "00000000-0000-4000-8000-00000000000b"
    legacy = {"op": "update", "block_id": "m0", "fields": {"legs": [
        {"from": pid, "to": pid, "mode": "walk", "minutes": 7, "polyline": "abc"}]}}  # fmt: skip
    db.execute(  # an op an older server kept with code's fields in it
        "INSERT INTO space_ops (space_id, revision, n, actor, turn_id, op, inverse, at) "
        "VALUES (%s, 99, 0, 'owner', NULL, %s, %s, now())",
        (sid, Jsonb(legacy), Jsonb([legacy])),
    )

    async def body(s: SpaceService) -> dict[str, Any]:
        for revision in range(1, 10):  # 9 changes of 24 ops: more than a history page
            ops = [{"op": "add", "block": {"type": "divider", "group": f"g{revision}"}} for _ in range(24)]
            await s.change(sid, revision, ops, actor="owner")
        return await s.export()

    (space,) = run(db, body)["spaces"]
    history = space["history"]
    assert len(history) == 1 + 9 * 24 + 1 > 200  # pisa's add, his adds, the old row
    assert all("inverse" in h for h in history)
    assert history[-1]["inverse"] == [{"op": "remove", "block_id": space["blocks"][0]["block_id"]}]
    kept = json.dumps(history, default=str)
    assert "minutes" not in kept and "polyline" not in kept
