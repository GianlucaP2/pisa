"""0.1.18 stops storing Apple Maps results (A1, 11 Dec; Apple Developer Program License Agreement,
Attachment 6: Map Data may not be cached, stored or surfaced without the Apple map). The Apple code stays
until 0.1.19 (D-122), behind a refusal: the server's Apple providers are never used, setup refuses to turn
them on, nothing of Apple's is written to `places`, Google's coordinates are never put under Apple's, and
the city at a point comes from OpenStreetMap or from nobody.

Every test here runs with the refusal in force (the rest of the suite opens it: see conftest). Synthetic data
only."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from pisa import cli
from pisa.domain import guide
from pisa.domain import settings as rules
from pisa.domain.errors import PisaError
from pisa.infra.keys import KeyStore
from pisa.ports.places import ProviderPlace
from pisa.services.place_providers import set_maps_key
from pisa.services.places import prune
from tests.conftest import dsn
from tests.places_env import HERE_MILAN, PlaceEnv, run_places
from tests.places_fake import FakePlaces
from tests.test_push import p8

pytestmark = pytest.mark.apple_stopped

NOW = datetime(2026, 10, 20, 11, 0, tzinfo=UTC)
AMSTERDAM = (52.420, 4.868)
MARIO_GOOGLE = "ChIJmarioTrattoria0001"
APPLE_ROUTES = ("apple.token", "apple.search", "apple.etas", "apple.reverse", "apple.geocode")


def apple_first(db: psycopg.Connection) -> None:
    """A server configured as 0.1.17 allowed: Apple first for a search and a travel time."""
    db.execute(
        "INSERT INTO app_settings (key, value) VALUES ('settings', %s) ON CONFLICT (key) DO UPDATE SET "
        "value = EXCLUDED.value",
        (Jsonb({"places": {"search": ["apple", "google"], "routes": ["apple", "google"]}}),),
    )


def no_apple_call(fake: FakePlaces) -> None:
    assert [r for r in fake.routes() if r.startswith("apple.")] == []


# --- 1. providers off ---------------------------------------------------------------------------------------


def test_setup_refuses_to_turn_apple_maps_on(db, secrets_key, monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    async def store() -> None:
        async with await psycopg.AsyncConnection.connect(dsn(db), autocommit=True) as conn:
            await set_maps_key(conn, KeyStore(SecretStr(secrets_key)), "AB12CD34EF", p8()[0])

    with pytest.raises(PisaError) as refused:
        asyncio.run(store())
    assert refused.value.code == "validation_failed"
    assert refused.value.message == guide.doctor_text("apple_stopped_setup", "en")
    assert db.execute("SELECT count(*) FROM server_secrets WHERE name = 'maps'").fetchone() == (0,)
    with pytest.raises(PisaError):  # a settings path: Apple in the places order
        rules.apply_patch(rules.with_defaults(None, "en-US"), {"places": {"search": ["apple", "google"]}})
    assert rules.apply_patch(rules.with_defaults(None, "en-US"), {"places": {"search": ["google"]}})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(p8()[0]))
    monkeypatch.setenv("PISA_SECRETS_KEY", secrets_key)
    monkeypatch.setattr(cli, "configure_logging", lambda level, **_: None)
    assert cli.main(["secrets", "set-maps", "--key-id", "AB12CD34EF"]) != 0
    assert guide.doctor_text("apple_stopped_setup", "en") in capsys.readouterr().err


def test_a_stored_apple_key_and_order_are_ignored_and_the_doctor_warns(  # type: ignore[no-untyped-def]
    db, secrets_key, app_settings, monkeypatch, capsys
) -> None:
    apple_first(db)
    fake = FakePlaces()

    async def go(env: PlaceEnv) -> tuple[str, list[str], dict[str, Any]]:
        choice = await env.providers.choose(
            "search", lambda a: a.search("Trattoria da Mario", near=HERE_MILAN, open_now=False, limit=3,
                                         lang="it"),
            usage=lambda a: a.usage_for_search(),
        )  # fmt: skip
        status = {s["id"]: s for s in await env.providers.statuses()}
        return choice.provider, choice.skipped, status["apple"]

    provider, _, status = run_places(db, secrets_key, fake, NOW, go, keys=("apple", "google"))
    assert provider == "google" and status["configured"] is False
    no_apple_call(fake)
    monkeypatch.setattr(cli, "configure_logging", lambda level, **_: None)
    monkeypatch.setattr(
        cli,
        "get_settings",
        lambda: app_settings.model_copy(update={"database_url": dsn(db), "language": "en"}),
    )
    assert cli.main(["doctor"]) == 1
    assert guide.doctor_text("apple_stopped_doctor", "en") in capsys.readouterr().err


# --- 2. no Apple writes -------------------------------------------------------------------------------------


def test_a_search_with_an_apple_key_writes_no_apple_row_and_calls_apple_never(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    apple_first(db)
    fake = FakePlaces()

    async def go(env: PlaceEnv) -> None:
        found = await env.places.search("Trattoria da Mario", near=HERE_MILAN)
        assert found

    async def apple_row(env: PlaceEnv) -> None:
        async with env.pool.connection() as conn:
            with pytest.raises(PisaError):  # a result of Apple's is never written, whoever hands it over
                await env.places.upsert(conn, ProviderPlace("apple", "I1", "Bar Esempio", 45.4, 9.1))

    run_places(db, secrets_key, fake, NOW, go, keys=("apple", "google"))
    run_places(db, secrets_key, fake, NOW, apple_row, keys=("apple", "google"))
    no_apple_call(fake)
    assert db.execute(
        "SELECT count(*) FROM places WHERE apple_id IS NOT NULL OR coords_source = 'apple'"
    ).fetchone() == (0,)
    assert db.execute(
        "SELECT count(*) FROM places WHERE google_place_id = %s", (MARIO_GOOGLE,)
    ).fetchone() == (1,)


# --- 3. relink guard ----------------------------------------------------------------------------------------


def seed_place(db: psycopg.Connection, **columns: Any) -> uuid.UUID:
    place = uuid.uuid4()
    values = {"name": "Trattoria da Mario", "lat": 45.465, "lon": 9.094} | columns
    values |= {"id": place, "created_at": NOW, "updated_at": NOW}
    db.execute(
        sql.SQL("INSERT INTO places ({}) VALUES ({})").format(
            sql.SQL(", ").join(map(sql.Identifier, values)),
            sql.SQL(", ").join(sql.Placeholder() * len(values)),
        ),
        list(values.values()),
    )
    return place


def test_a_place_that_came_from_apple_is_never_relinked_to_google(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    apple = seed_place(db, apple_id="I7C6F6E2B1A0F9D3E", coords_source="apple", coords_at=NOW)
    apple_coords = seed_place(db, name=None, coords_source="apple", coords_at=NOW, category="restaurant")
    osm = seed_place(db, osm_id="node/101", coords_source="osm", coords_at=NOW)
    fake = FakePlaces()

    async def go(env: PlaceEnv) -> None:
        for place in (apple, apple_coords, osm):
            await env.places.details(place, reviews=False)

    run_places(db, secrets_key, fake, NOW, go, keys=("google",))
    linked = dict(db.execute("SELECT id, google_place_id FROM places").fetchall())
    assert linked[apple] is None and linked[apple_coords] is None  # Apple's name or position: no query at all
    assert linked[osm] == MARIO_GOOGLE  # OpenStreetMap's name and position may be paired
    assert len(fake.routes("google.search")) == 1  # only the OpenStreetMap place was looked up


# --- 4. coordinates precedence ------------------------------------------------------------------------------


def test_googles_coordinates_are_kept_over_apples_or_none(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    place = seed_place(
        db, name=None, lat=45.5, lon=9.2, coords_source="apple", coords_at=NOW - timedelta(days=90),
        apple_id="I7C6F6E2B1A0F9D3E", google_place_id=MARIO_GOOGLE,
    )  # fmt: skip

    async def go(env: PlaceEnv) -> None:
        async with env.pool.connection() as conn:
            await env.places.upsert(
                conn,
                ProviderPlace("google", MARIO_GOOGLE, "Trattoria da Mario", 45.465, 9.094, None, None),
            )

    run_places(db, secrets_key, FakePlaces(), NOW, go, keys=("google",))
    row = "SELECT lat, lon, coords_source FROM places WHERE id = %s"
    assert db.execute(row, (place,)).fetchone() == (45.465, 9.094, "google")  # Google's, not Apple's

    async def later(env: PlaceEnv) -> None:
        async with env.pool.connection() as conn:
            await prune(conn, NOW + timedelta(days=31))

    run_places(db, secrets_key, FakePlaces(), NOW + timedelta(days=31), later, keys=("google",))
    assert db.execute(row, (place,)).fetchone() == (None, None, None)  # past 30 days: none, never Apple's


# --- 5. geocoding without Apple -----------------------------------------------------------------------------


def amsterdam_fake() -> FakePlaces:
    import httpx

    class Fake(FakePlaces):
        def _apple_reverse(self, request: httpx.Request) -> httpx.Response:
            return self._apple_auth(request) or httpx.Response(200, json={"results": [{
                "name": "Damrak 1", "coordinate": {"latitude": AMSTERDAM[0], "longitude": AMSTERDAM[1]},
                "formattedAddressLines": ["Damrak 1", "1012 LG Amsterdam", "Nederland"]}]})  # fmt: skip

        def _osm_reverse(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"type": "FeatureCollection", "features": [
                self.photon(5, "Amsterdam", 52.37, 4.89, city="Amsterdam", postcode="1012", country="NL")
            ]})  # fmt: skip

    return Fake()


def test_with_an_apple_key_and_osm_off_the_city_is_unknown_and_apple_is_never_called(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    fake = amsterdam_fake()

    async def go(env: PlaceEnv) -> tuple[str | None, list[str]]:
        asked: list[str] = []
        await env.providers.choose(
            "search", lambda a: asked.append(a.id) or asyncio.sleep(0, []),
            usage=lambda a: a.usage_for_search(),
            anywhere=True,
        )  # fmt: skip
        return await env.places.city_at(AMSTERDAM), asked

    city, asked = run_places(db, secrets_key, fake, NOW, go, keys=("apple", "google"))
    assert city is None and asked == ["google"]  # `anywhere` adds no Apple
    no_apple_call(fake)


def test_with_osm_on_osm_gives_the_city(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    fake = amsterdam_fake()

    async def go(env: PlaceEnv) -> str | None:
        return await env.places.city_at(AMSTERDAM, "en")

    assert run_places(db, secrets_key, fake, NOW, go, keys=("apple", "google"), osm_on=True) == "Amsterdam"
    assert fake.routes() == ["osm.reverse"]
    request = fake.last("osm.reverse")
    assert request.url.params["lat"] == "52.42" and request.url.params["lon"] == "4.87"  # ~1 km, no more


# --- 3. the OpenStreetMap disclosure (A1, 11 Dec) -----


@pytest.mark.parametrize("lang", ["en", "it"])
def test_the_osm_position_disclosure_is_in_setup_and_doctor_only_while_osm_is_on(  # type: ignore[no-untyped-def]
    db, app_settings, monkeypatch, capsys, lang: str
) -> None:
    import argparse
    import io

    from pisa import cli_setup
    from pisa.db.pool import open_pool

    note = guide.doctor_text("osm_position_sent", lang)
    assert "1 km" in note and "OpenStreetMap" in note

    async def setup_says(osm: bool) -> str:
        settings = app_settings.model_copy(
            update={"database_url": dsn(db), "language": lang, "osm_enabled": osm}
        )
        pool = await open_pool(dsn(db), max_size=2)
        await pool.wait()
        out = io.StringIO()
        try:
            await cli_setup.step_maps(
                cli_setup.Prompt(False, out=out), argparse.Namespace(places="skip"), settings, pool, lang
            )
        finally:
            await pool.close()
        return out.getvalue()

    assert note in asyncio.run(setup_says(True)) and note not in asyncio.run(setup_says(False))

    monkeypatch.setattr(cli, "configure_logging", lambda level, **_: None)
    for osm in (True, False):
        settings = app_settings.model_copy(
            update={"database_url": dsn(db), "language": lang, "osm_enabled": osm}
        )
        monkeypatch.setattr(cli, "get_settings", lambda s=settings: s)
        cli.main(["doctor"])
        assert (note in capsys.readouterr().out) is osm


def test_the_connections_list_shows_the_phone_s_maps_off(client, db) -> None:  # type: ignore[no-untyped-def]
    """The server no longer asks the phone's maps (Apple Map Data never reaches it): not shown as on."""
    from tests.conftest import pair
    from tests.test_connections import entry, view

    auth = {"Authorization": f"Bearer {pair(db)[1]}"}
    assert entry(view(client, auth), "maps.phone")["state"] == "off"
