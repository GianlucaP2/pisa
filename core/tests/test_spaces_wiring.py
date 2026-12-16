"""The runtime wires what code fills in a space and the batched calendar card to the space: a space's legs
from Google's Routes API (with the server key, under the monthly cap, in place_calls), a schedule item's
hours from Google's periods, an events block from Ticketmaster, a create_events yes writing each event's id
into its schedule item, and a schedule change voiding a card still waiting. Synthetic data only."""

import functools
import uuid
from typing import Any

import httpx
import psycopg
import pytest

from pisa.connectors.ticketmaster import HOST as TM_HOST
from tests.actions_fake import connect
from tests.assistant_env import set_settings
from tests.conftest import pair
from tests.places_fake import ROUTE_POLYLINE, FakePlaces
from tests.support.fake_secrets import google_api_key, ticketmaster_key
from tests.test_approvals import pending, run
from tests.test_calendar_batch_approval import DRAFTS, Google, inserts
from tests.ticketmaster_fake import FakeTicketmaster, event

LAT, LON = 43.771, 11.254
STEP = 0.004  # about 450 m north: the second place
MARIO = "ChIJmarioTrattoria0001"  # the fake's Details with weekly periods (Tuesday 12:00-15:00)


@pytest.fixture
def app_settings(app_settings):  # type: ignore[no-untyped-def]
    """The operator's Google server key and Ticketmaster key, both fake."""
    from pydantic import SecretStr

    return app_settings.model_copy(
        update={
            "google_maps_server_key": SecretStr(google_api_key("-test-server-key-0000")),
            "ticketmaster_key": SecretStr(ticketmaster_key("0000aaaa1111bbbb2222cccc3333dddd")),
        }
    )


class Providers:
    """Google (places and routes) and Ticketmaster, by host."""

    def __init__(self) -> None:
        self.places = FakePlaces()
        self.tm = FakeTicketmaster([event("Z1aaa", "Quartetto Esempio")])

    def __call__(self, request: httpx.Request) -> httpx.Response:
        return self.tm(request) if request.url.host == TM_HOST else self.places(request)


@pytest.fixture
def providers(http_handler: dict[str, object]) -> Providers:
    fake = Providers()
    http_handler["handler"] = fake
    return fake


def place(db: psycopg.Connection, lat: float, lon: float, google_id: str | None = None) -> str:
    place_id = uuid.uuid4()
    db.execute(
        "INSERT INTO places (id, google_place_id, lat, lon, coords_source, coords_at, created_at, "
        "updated_at) VALUES (%s, %s, %s, %s, 'google', now(), now(), now())",
        (place_id, google_id or f"gid-{place_id.hex[:12]}", lat, lon),
    )
    return str(place_id)


def spaces(client: Any) -> Any:
    return client.app.state.runtime.spaces


def owner_change(client: Any) -> Any:
    return functools.partial(spaces(client).change, actor="owner")


def space_with(client: Any, *blocks: dict[str, Any]) -> str:
    """A space pisa composed in a turn that found its places (his own change would read their names)."""
    from pisa.domain.spaces import place_ids
    from pisa.ports.spaces import Grounding

    sid = run(client, spaces(client).create, "Weekend", "it-IT")["space_id"]
    ops = [{"op": "add", "block": b} for b in blocks]
    found = Grounding(places={p: "google" for b in blocks for p in place_ids(b)})
    change = functools.partial(spaces(client).change, actor="pisa", turn_id="t-1", grounding=found)
    run(client, change, sid, 0, ops)
    return sid


def read(client: Any, sid: str) -> dict[str, Any]:
    return run(client, spaces(client).read, sid)


# --- what code fills on read ----------------------------------------------------------------------------


def test_a_space_s_legs_are_filled_through_routes_and_metered_in_place_calls(  # type: ignore[no-untyped-def]
    client, db, providers
) -> None:
    a, b = place(db, LAT, LON), place(db, LAT + STEP, LON)
    sid = space_with(client, {"type": "map", "pins": [{"place_id": a, "n": 1}, {"place_id": b, "n": 2}],
                              "legs": [{"from": a, "to": b, "mode": "walk"}]})  # fmt: skip
    (leg,) = read(client, sid)["blocks"][0]["legs"]
    assert leg["polyline"] == ROUTE_POLYLINE and leg["minutes"] and leg["distance_m"]
    assert leg["mode"] == "walk" and "code" not in leg
    assert [r for r, _ in providers.places.requests] == ["google.routes"]
    rows = db.execute("SELECT provider, sku, ok FROM place_calls ORDER BY id").fetchall()
    assert rows == [("google", "google.compute_routes_essentials", True)]


def test_a_cycling_leg_goes_to_routes_as_a_bike_and_stays_a_bicycle(client, db, providers) -> None:  # type: ignore[no-untyped-def]
    a, b = place(db, LAT, LON), place(db, LAT + STEP, LON)
    sid = space_with(client, {"type": "map", "pins": [{"place_id": a, "n": 1}],
                              "legs": [{"from": a, "to": b, "mode": "bicycle"}]})  # fmt: skip
    (leg,) = read(client, sid)["blocks"][0]["legs"]
    assert leg["polyline"] == ROUTE_POLYLINE and leg["mode"] == "bicycle"


def test_a_schedule_item_s_hours_come_from_google_s_periods(client, db, providers) -> None:  # type: ignore[no-untyped-def]
    mario = place(db, LAT, LON, MARIO)
    items = [
        {"item_id": "lunch", "start": "2026-10-27T13:00", "title": "Pranzo", "place_id": mario},
        {"item_id": "tea", "start": "2026-10-27T17:00", "title": "Merenda", "place_id": mario},
        {"item_id": "walk", "start": "2026-10-27T18:00", "title": "Passeggiata"},
    ]
    sid = space_with(client, {"type": "schedule", "items": items})
    lunch, tea, walk = read(client, sid)["blocks"][0]["items"]
    assert (lunch["hours"], tea["hours"]) == ("open", "closed")
    assert "hours" not in walk
    assert "google.details" in [r for r, _ in providers.places.requests]


def test_an_events_block_is_hydrated_from_ticketmaster(client, db, providers) -> None:  # type: ignore[no-untyped-def]
    sid = space_with(client, {"type": "events", "items": [{"tm_event_id": "Z1aaa"}]})
    (item,) = read(client, sid)["blocks"][0]["items"]
    assert item["tm_event_id"] == "Z1aaa"
    assert item["event"]["available"] is True and item["event"]["tm_event_id"] == "Z1aaa"
    stored = db.execute("SELECT body::text FROM space_blocks").fetchone()
    assert stored is not None and "Quartetto" not in stored[0]  # Ticketmaster's content is never kept


# --- the batched calendar card and the space ------------------------------------------------------------


@pytest.fixture
def calendar(http_handler, db, secrets_key) -> Google:  # type: ignore[no-untyped-def]
    """The fake Google calendar, connected (as the batched card's own tests)."""
    fake = Google()
    http_handler["handler"] = fake
    set_settings(db, {"language": "it-IT"})
    connect(db, secrets_key)
    return fake


@pytest.fixture
def auth(db: psycopg.Connection) -> dict[str, str]:
    return {"Authorization": f"Bearer {pair(db)[1]}", "X-Pisa-Contract": "2.13"}  # the card is 2.13's


def schedule() -> dict[str, Any]:
    return {"type": "schedule", "items": [
        {"item_id": d["item_id"], "start": f"2026-10-21T{9 + n:02d}:00", "title": d["title"]}
        for n, d in enumerate(DRAFTS)
    ]}  # fmt: skip


def test_a_create_events_yes_writes_each_event_id_into_its_schedule_item(client, db, calendar, auth) -> None:  # type: ignore[no-untyped-def]
    from tests.phone_signing import decide

    calendar.refuse = {"Museo"}
    sid = space_with(client, schedule())
    said = run(client, client.app.state.runtime.calendar_batch.create_events, sid, DRAFTS)
    assert "NOT done" in said
    (approval,) = pending(client, auth)
    assert decide(client, auth, approval["id"]).json()["status"] == "done"
    made = {b["summary"]: b["id"] for b in inserts(calendar) if b["summary"] != "Museo"}
    first, museum, concert = read(client, sid)["blocks"][0]["items"]
    assert first["event_id"] == made["Colazione al bar"] and concert["event_id"] == made["Concerto"]
    assert "event_id" not in museum  # failed: the item is unchanged
    assert read(client, sid)["revision"] == 3  # the owner's add, then one change per created event


def test_a_schedule_change_voids_a_waiting_card_and_another_block_does_not(
    client, db, calendar, auth
) -> None:  # type: ignore[no-untyped-def]
    sid = space_with(client, schedule(), {"type": "text", "text": "Portare l'ombrello"})
    run(client, client.app.state.runtime.calendar_batch.create_events, sid, DRAFTS)
    (approval,) = pending(client, auth)
    blocks = read(client, sid)["blocks"]
    note = {"op": "update", "block_id": blocks[1]["block_id"], "fields": {"text": "Portare la giacca"}}
    run(client, owner_change(client), sid, 1, [note])
    assert [a["id"] for a in pending(client, auth)] == [approval["id"]]  # not the schedule: still waiting
    items = [dict(i, start="2026-10-21T11:30") if i["item_id"] == "it-2" else i for i in schedule()["items"]]
    moved = {"op": "update", "block_id": blocks[0]["block_id"], "fields": {"items": items}}
    run(client, owner_change(client), sid, 2, [moved])
    assert pending(client, auth) == []
    voided = client.get(f"/v1/approvals/{approval['id']}", headers=auth).json()
    assert voided["status"] == "expired"
