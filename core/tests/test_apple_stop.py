"""No Apple Maps on the server (Apple Developer Program License Agreement, Attachment 6: Map Data may not be
stored, shown without Apple's map, kept in a derived database or compared with another service). 0.1.18
stopped the server's Apple paths; 0.1.19 removes them: no `apple` place provider, no `pisa secrets set-maps`,
no Apple column in `places`, no Apple price. A place found elsewhere is relinked to Google only from
OpenStreetMap's data, and the city at a point comes from OpenStreetMap or from nobody.

What is left of Apple's name here is the Apple Maps link the app opens (`map_links`). Synthetic data only."""

import asyncio
import importlib.util
import uuid
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
from psycopg import sql

from pisa import cli
from pisa.domain import guide
from pisa.domain import settings as rules
from pisa.domain.errors import PisaError
from pisa.domain.place_prices import PRICES
from pisa.services.place_providers import PROVIDERS
from tests.conftest import dsn, pair
from tests.places_env import PlaceEnv, run_places
from tests.places_fake import FakePlaces

NOW = datetime(2026, 10, 20, 11, 0, tzinfo=UTC)
AMSTERDAM = (52.420, 4.868)
MARIO_GOOGLE = "ChIJmarioTrattoria0001"


# --- 1. nothing of Apple's is left --------------------------------------------------------------------------


def test_no_apple_place_provider_price_or_setting_is_left() -> None:
    assert "apple" not in PROVIDERS
    assert importlib.util.find_spec("pisa.connectors.apple_maps") is None
    assert [sku for sku in PRICES if sku.startswith("apple.")] == []
    assert {p.provider for p in PRICES.values()} <= set(PROVIDERS)
    assert rules.PLACE_JOBS["search"][0] == ("google",) and rules.PLACE_JOBS["routes"][0] == ("google",)
    with pytest.raises(PisaError) as refused:  # a plain unknown value, like any other
        rules.apply_patch(rules.with_defaults(None, "en-US"), {"places": {"search": ["apple", "google"]}})
    assert refused.value.message == "places.search must be a non-empty list of google, each at most once."
    for texts in guide.DOCTOR_TEXT.values():
        assert not {"apple_stopped_setup", "apple_stopped_doctor"} & set(texts)


def test_there_is_no_set_maps_command(monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(cli, "configure_logging", lambda level, **_: None)
    with pytest.raises(SystemExit) as exited:
        cli.main(["secrets", "set-maps", "--key-id", "AB12CD34EF"])
    assert exited.value.code == 2 and "invalid choice: 'set-maps'" in capsys.readouterr().err


def test_places_has_no_apple_column_and_no_table_takes_apple(db) -> None:  # type: ignore[no-untyped-def]
    columns = db.execute(
        "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = 'public' "
        "AND column_name IN ('apple_id', 'apple_place_id')"
    ).fetchall()
    assert columns == []
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("INSERT INTO place_providers (provider, set_at) VALUES ('apple', now())")
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute(
            "INSERT INTO places (id, lat, lon, coords_source, created_at, updated_at) "
            "VALUES (%s, 45.4, 9.1, 'apple', now(), now())",
            (uuid.uuid4(),),
        )


def test_the_api_knows_no_apple_provider(client, db) -> None:  # type: ignore[no-untyped-def]
    auth = {"Authorization": f"Bearer {pair(db)[1]}"}
    providers = client.get("/v1/places/providers", headers=auth).json()["providers"]
    assert "apple" not in [p["id"] for p in providers]
    assert client.post("/v1/places/providers/apple/test", headers=auth).status_code == 404
    assert client.delete("/v1/places/providers/apple/key", headers=auth).status_code == 404


# --- 2. relinking: from OpenStreetMap's data only -----------------------------------------------------------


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


def test_only_a_place_named_by_openstreetmap_is_relinked_to_google(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    unknown = seed_place(db, category="restaurant")  # a name of no known source
    osm = seed_place(db, osm_id="node/101", coords_source="osm", coords_at=NOW)
    fake = FakePlaces()

    async def go(env: PlaceEnv) -> None:
        for place in (unknown, osm):
            await env.places.details(place, reviews=False)

    run_places(db, secrets_key, fake, NOW, go, keys=("google",))
    linked = dict(db.execute("SELECT id, google_place_id FROM places").fetchall())
    assert linked[unknown] is None  # a name pisa can't trace: no query at all
    assert linked[osm] == MARIO_GOOGLE  # OpenStreetMap's name and position may be paired
    assert len(fake.routes("google.search")) == 1  # only the OpenStreetMap place was looked up


# --- 3. the city at a point ---------------------------------------------------------------------------------


def amsterdam_fake() -> FakePlaces:
    import httpx

    class Fake(FakePlaces):
        def _osm_reverse(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"type": "FeatureCollection", "features": [
                self.photon(5, "Amsterdam", 52.37, 4.89, city="Amsterdam", postcode="1012", country="NL")
            ]})  # fmt: skip

    return Fake()


def test_with_osm_off_the_city_is_unknown(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    fake = amsterdam_fake()

    async def go(env: PlaceEnv) -> str | None:
        return await env.places.city_at(AMSTERDAM)

    assert run_places(db, secrets_key, fake, NOW, go, keys=("google",)) is None
    assert fake.routes() == []


def test_with_osm_on_osm_gives_the_city(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    fake = amsterdam_fake()

    async def go(env: PlaceEnv) -> str | None:
        return await env.places.city_at(AMSTERDAM, "en")

    assert run_places(db, secrets_key, fake, NOW, go, keys=("google",), osm_on=True) == "Amsterdam"
    assert fake.routes() == ["osm.reverse"]
    request = fake.last("osm.reverse")
    assert request.url.params["lat"] == "52.42" and request.url.params["lon"] == "4.87"  # ~1 km, no more


# --- 4. the OpenStreetMap disclosure (A1, 11 Dec) -----------------------------------------------------------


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
        said = capsys.readouterr()
        assert (note in said.out) is osm
        assert "Apple" not in said.out + said.err


# --- 5. no Apple field in what the service returns ----------------------------------------------------------


def test_the_card_and_the_sheet_carry_no_apple_field(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    place = seed_place(db, osm_id="node/101", coords_source="osm", coords_at=NOW)

    async def go(env: PlaceEnv) -> tuple[dict[str, Any], dict[str, Any]]:
        card = await env.places.card(place, reviews=False, travel=False)
        return card, await env.places.detail_sheet(place)

    card, sheet = run_places(db, secrets_key, FakePlaces(), NOW, go, keys=("google",))
    assert not [k for k in (*card, *sheet) if k.startswith("apple")]
