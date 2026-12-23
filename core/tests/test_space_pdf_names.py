"""From contract 2.16 a space's PDF manifest offers to name its unnamed stops: the ids the app needs to write
his own labels in one ops change (`label_by_owner`). Optional: the manifest itself is as before, a stop with
no label keeps its link, and no Places name goes. Synthetic data only."""

import json
from typing import Any

import psycopg
import pytest

from pisa.services.spaces import SpaceService
from tests.conftest import pair
from tests.spaces_support import place, run

SLOT = "2026-12-12T1{n}:00"


@pytest.fixture
def app_settings(app_settings):  # type: ignore[no-untyped-def]
    """The operator's Google server key, fake: a place's name can be read."""
    from pydantic import SecretStr

    from tests.support.fake_secrets import google_api_key

    key = SecretStr(google_api_key("-test-server-key-0000"))
    return app_settings.model_copy(update={"google_maps_server_key": key})


def a_space(db: psycopg.Connection, items: list[dict[str, Any]]) -> str:
    async def body(s: SpaceService) -> str:
        sid = (await s.create("Firenze, sabato", "it-IT"))["space_id"]
        block = {"type": "schedule", "items": items}
        await s.change(sid, 0, [{"op": "add", "block": block}], actor="owner")
        return str(sid)

    return run(db, body)


def stops(db: psycopg.Connection) -> list[dict[str, Any]]:
    gino, museum = place(db), place(db)
    return [
        {"start": SLOT.format(n=0), "title": "Colazione", "place_id": gino, "label": "il bar di Gino",
         "label_by_owner": True},
        {"start": SLOT.format(n=1), "title": "Museo", "place_id": museum, "label": "Museo Fittizio",
         "label_by_owner": False},
        {"start": SLOT.format(n=2), "title": "Passeggiata sul fiume"},
    ]  # fmt: skip


def pdf(client: Any, token: str, sid: str, contract: str | None = "2.16") -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}"}
    if contract is not None:
        headers["X-Pisa-Contract"] = contract
    got = client.get(f"/v1/spaces/{sid}/pdf", headers=headers)
    assert got.status_code == 200, got.text
    return got.json()


def test_from_2_16_the_manifest_offers_to_name_the_unnamed_stops(client: Any, db: psycopg.Connection) -> None:
    items = stops(db)
    sid = a_space(db, items)
    _, token = pair(db)
    doc = pdf(client, token, sid)
    space = client.get(f"/v1/spaces/{sid}", headers={"Authorization": f"Bearer {token}"}).json()
    block = space["blocks"][0]
    assert doc["name_stops"] == {
        "title": "Dai un nome alle tappe senza nome",
        "stops": [{"block_id": block["block_id"], "item_id": block["items"][1]["item_id"],
                   "place_id": items[1]["place_id"], "start": SLOT.format(n=1)}],
    }  # fmt: skip
    assert "Fittizio" not in json.dumps(doc, ensure_ascii=False)


@pytest.mark.parametrize("contract", [None, "2.15", "nonsense"])
def test_below_2_16_the_manifest_is_as_before(
    client: Any, db: psycopg.Connection, contract: str | None
) -> None:
    sid = a_space(db, stops(db))
    _, token = pair(db)
    doc = pdf(client, token, sid, contract)
    assert set(doc) == {"space_id", "title", "revision", "ai_label", "blocks"}


def test_a_space_with_every_stop_named_offers_nothing(client: Any, db: psycopg.Connection) -> None:
    items = stops(db)
    sid = a_space(db, [items[0], items[2]])
    _, token = pair(db)
    assert "name_stops" not in pdf(client, token, sid)


def test_nothing_is_offered_while_a_place_name_cannot_be_checked(client: Any, db: psycopg.Connection) -> None:
    """His label on a place is checked against Google's name before it is kept: while that can't be read,
    naming is refused, so it is not offered."""
    sid = a_space(db, stops(db))
    _, token = pair(db)

    async def off() -> str:
        return "off"

    client.app.state.runtime.spaces.facts.names_off = off
    doc = pdf(client, token, sid)
    assert "name_stops" not in doc and doc["blocks"][0]["items"][1]["link"]


def test_one_ops_change_with_his_labels_names_the_stops(
    client: Any, db: psycopg.Connection, http_handler: dict[str, object]
) -> None:
    from tests.places_fake import FakePlaces

    http_handler["handler"] = FakePlaces()
    sid = a_space(db, stops(db))
    _, token = pair(db)
    headers = {"Authorization": f"Bearer {token}"}
    offered = pdf(client, token, sid)
    wanted = {s["item_id"] for s in offered["name_stops"]["stops"]}
    block = client.get(f"/v1/spaces/{sid}", headers=headers).json()["blocks"][0]
    named = [
        {**i, "label": "il museo di Ada", "label_by_owner": True} if i["item_id"] in wanted else i
        for i in block["items"]
    ]
    op = {"op": "update", "block_id": block["block_id"], "fields": {"items": named}}
    done = client.post(
        f"/v1/spaces/{sid}/ops", headers=headers, json={"base_revision": offered["revision"], "ops": [op]}
    )
    assert done.status_code == 200, done.text
    after = pdf(client, token, sid)
    assert "name_stops" not in after and after["blocks"][0]["items"][1]["label"] == "il museo di Ada"
