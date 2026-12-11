"""Why google was skipped, and the fix: a provider counts as configured when it has a key, from the operator's
configuration (PISA_GOOGLE_MAPS_SERVER_KEY) or from the DB (set in the app). A provider with none is said not
set up, never skipped quietly. Google's paid OK (`paid_acks`) still stands before any call."""

import asyncio
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from pisa.db.pool import open_pool
from pisa.domain.errors import PisaError
from pisa.infra.keys import KeyStore
from pisa.ports.places import Usage
from pisa.services.place_providers import PlaceProviderService
from pisa.settings import Settings
from tests.assistant_env import set_settings
from tests.conftest import dsn
from tests.owner import owner_at
from tests.places_fake import FakePlaces

NOW = datetime(2026, 10, 20, 11, 0, tzinfo=UTC)
SERVER_KEY = "test-server-key-0000"  # a placeholder


async def service(db: Any, secrets_key: str, fake: FakePlaces, server_key: str | None) -> Any:
    pool = await open_pool(dsn(db), max_size=3)
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    providers = PlaceProviderService(
        pool, KeyStore(SecretStr(secrets_key)), http, team_id=None, owner=owner_at("Europe/Rome"),
        clock=lambda: NOW, google_server_key=server_key,
    )  # fmt: skip
    return pool, http, providers


def test_the_setting_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PISA_GOOGLE_MAPS_SERVER_KEY", SERVER_KEY)
    monkeypatch.setenv("PISA_GOOGLE_MAPS_IOS_KEY", "test-ios-key")
    settings = Settings(env="test", timezone="Europe/Rome")
    assert settings.google_maps_server_key is not None
    assert settings.google_maps_server_key.get_secret_value() == SERVER_KEY
    assert SERVER_KEY not in repr(settings)


def test_with_no_key_anywhere_google_is_not_set_up_and_says_so(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    async def go() -> None:
        pool, http, providers = await service(db, secrets_key, FakePlaces(), None)
        try:
            assert await providers.adapter("google") is None
            [google] = [s for s in await providers.statuses() if s["id"] == "google"]
            assert google["configured"] is False
            assert "place search" in await providers.unset()
            with pytest.raises(PisaError) as err:
                await providers.choose(
                    "search", lambda a: a.search("x"), usage=lambda a: Usage("google.text_search_pro"),
                    only="google",
                )  # fmt: skip
            assert err.value.code == "place_provider_not_configured"
            assert "google: not configured" in err.value.message
        finally:
            await http.aclose()
            await pool.close()

    asyncio.run(go())


def test_the_operators_key_makes_google_configured_with_no_row_in_the_db(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    async def go() -> None:
        pool, http, providers = await service(db, secrets_key, FakePlaces(), SERVER_KEY)
        try:
            adapter = await providers.adapter("google")  # the suite's user has given the paid OK
            assert adapter is not None and adapter.id == "google"
            [google] = [s for s in await providers.statuses() if s["id"] == "google"]
            assert google["configured"] is True and google["key_last4"] is None  # never any of the key
            assert "place search" not in await providers.unset()
            assert db.execute("SELECT count(*) FROM place_providers").fetchone() == (0,)
        finally:
            await http.aclose()
            await pool.close()

    asyncio.run(go())


def test_the_operators_key_does_not_skip_the_paid_ok(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    db.execute("DELETE FROM paid_acks WHERE provider = 'google'")
    set_settings(db, {"places": {"monthly_cap_eur": 20}})

    async def go() -> None:
        pool, http, providers = await service(db, secrets_key, FakePlaces(), SERVER_KEY)
        try:
            with pytest.raises(PisaError) as err:
                await providers.adapter("google")
            assert err.value.detail == "paid_ack_required"
            assert "Google Maps" in err.value.message and "€20.00" in err.value.message  # the owner's cap
            with pytest.raises(PisaError) as job:
                await providers.choose(
                    "search", lambda a: a.search("x"), usage=lambda a: Usage("google.text_search_pro")
                )
            assert "Google Maps" in job.value.message and "€20.00" in job.value.message
        finally:
            await http.aclose()
            await pool.close()

    asyncio.run(go())


def test_a_key_set_in_the_app_wins_over_none_and_the_operators_over_nothing(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    async def go() -> None:
        pool, http, providers = await service(db, secrets_key, FakePlaces(), None)
        try:
            await providers.set_key("google", "test-app-key-0000")
            adapter = await providers.adapter("google")
            assert adapter is not None
        finally:
            await http.aclose()
            await pool.close()

    asyncio.run(go())
