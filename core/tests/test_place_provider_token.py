"""Contract 2.12: every place a client gets names its provider, so the app picks the map it may be shown on
(Google's terms: a Google place only on Google's map and link). The token is "google" for a place with a
Google id, else "osm" for one with OpenStreetMap's id, else "user" (a place no provider found: the owner's
own); never null, never "apple". On the REST card (`sources.search`), on each search and nearby row
(`provider`), and on each place of a places frame and each compare row (`provider`). Synthetic data only."""

import uuid
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest

from tests.conftest import pair
from tests.places_env import PlaceEnv, run_places
from tests.places_fake import FakePlaces
from tests.research_world import ids
from tests.test_research_eval import Args, Returns, research

NOW = datetime(2026, 10, 20, 11, 0, tzinfo=UTC)
SQUARE = (45.465, 9.19)  # a point in Milan with no place of the fakes near it


def seed(db: psycopg.Connection, n: int, name: str | None, **ids_: str) -> uuid.UUID:
    """A place `n` x 100 m north of the square, with the given provider ids."""
    place = uuid.uuid4()
    source = "google" if "google_place_id" in ids_ else "osm" if "osm_id" in ids_ else None
    db.execute(
        "INSERT INTO places (id, name, lat, lon, coords_source, coords_at, google_place_id, osm_id, "
        "created_at, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (place, name, SQUARE[0] + n * 0.001, SQUARE[1], source, NOW if source else None,
         ids_.get("google_place_id"), ids_.get("osm_id"), NOW, NOW),
    )  # fmt: skip
    return place


@pytest.fixture
def three(db: psycopg.Connection) -> dict[str, uuid.UUID]:
    return {
        "google": seed(db, 1, None, google_place_id="ChIJesempioToken01"),
        "osm": seed(db, 2, "Chiosco Esempio", osm_id="node/7001"),
        "user": seed(db, 3, "Da nonna"),  # the owner's own place: no provider found it
    }


def test_the_rest_card_and_the_nearby_rows_name_the_provider(client, db, three) -> None:  # type: ignore[no-untyped-def]
    auth = {"Authorization": f"Bearer {pair(db)[1]}"}
    for token, place in three.items():
        card = client.get(f"/v1/places/{place}", headers=auth, params={"reviews": False})
        assert card.status_code == 200, card.text
        assert card.json()["sources"]["search"] == token
    near = client.get("/v1/places/search", headers=auth, params={"near": f"{SQUARE[0]},{SQUARE[1]}"})
    assert near.status_code == 200, near.text
    rows = {r["id"]: r["provider"] for r in near.json()["results"]}
    assert rows == {str(place): token for token, place in three.items()}


def search(db: psycopg.Connection, secrets_key: str, fake: FakePlaces, **kw: Any) -> list[dict[str, Any]]:
    async def go(env: PlaceEnv) -> list[dict[str, Any]]:
        plain = await env.places.search("Trattoria da Mario", near=None, limit=1)
        return [*plain, *await env.places.search("Trattoria da Mario", near=None, limit=1, rich=True)]

    return run_places(db, secrets_key, fake, NOW, go, **kw)


def test_a_google_search_row_says_google(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    rows = search(db, secrets_key, FakePlaces(), keys=("google",))
    assert [r["provider"] for r in rows] == ["google", "google"]  # a plain and a rich search


def test_an_openstreetmap_search_row_says_osm(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    fake = FakePlaces()  # no Google key: OpenStreetMap's search answers
    rows = search(db, secrets_key, fake, keys=(), osm_on=True)
    assert [r["provider"] for r in rows] == ["osm", "osm"] and fake.routes("google.search") == []


def test_a_places_frame_names_each_place_s_provider(db, secrets_key, three) -> None:  # type: ignore[no-untyped-def]
    def google(r: Returns) -> str:
        return ids([text for name, text in r if name == "map_search"][-1])[0]

    steps: list[tuple[str, Args]] = [
        ("map_search", {"query": "osteria naviglio", "provider": "google"}),
        ("place_details", {"place": str(three["osm"])}),
        ("place_details", {"place": str(three["user"])}),
        (
            "show_places",
            lambda r: {
                "title": "Tre posti",
                "request": "tre posti",
                "places": [
                    {"place_id": google(r), "why": "La terrazza"},
                    {"place_id": str(three["osm"]), "why": "Il chiosco"},
                    {"place_id": str(three["user"]), "why": "Da nonna"},
                ],
            },
        ),
    ]
    turn = research(db, secrets_key, "Tre posti per stasera?", steps)
    assert [p["provider"] for p in turn.cards[-1]["places"]] == ["google", "osm", "user"]
