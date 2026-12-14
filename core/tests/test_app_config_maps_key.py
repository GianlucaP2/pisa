"""`GET /v1/app/config`: the Maps key the iOS app draws its map with (D-183). Only a paired device gets it; it
comes from the operator's configuration (PISA_GOOGLE_MAPS_IOS_KEY) and is never logged. The key in these
tests is
a placeholder."""

import io
import logging

import pytest
import structlog

from pisa.settings import Settings
from tests.conftest import pair

PLACEHOLDER = "test-ios-key"


@pytest.fixture
def app_settings(test_database_url: str, secrets_key: str):  # type: ignore[no-untyped-def]
    from pydantic import SecretStr

    return Settings(
        env="test",
        timezone="Europe/Rome",
        language="it",
        country="IT",
        database_url=test_database_url,
        secrets_key=SecretStr(secrets_key),
        apns_team_id="A1B2C3D4E5",
        apns_topic="com.example.pisa",
        osm_enabled=False,
        google_maps_ios_key=SecretStr(PLACEHOLDER),
    )


def test_an_unpaired_request_is_refused_and_gets_no_key(client) -> None:  # type: ignore[no-untyped-def]
    for headers in ({}, {"Authorization": "Bearer not-a-session"}):
        response = client.get("/v1/app/config", headers=headers)
        assert response.status_code == 401
        assert PLACEHOLDER not in response.text


def test_a_paired_device_gets_the_key_from_the_configuration(client, db) -> None:  # type: ignore[no-untyped-def]
    headers = {"Authorization": f"Bearer {pair(db)[1]}"}
    response = client.get("/v1/app/config", headers=headers)
    assert response.status_code == 200
    assert response.json() == {"maps": {"provider": "google", "ios_key": PLACEHOLDER}}


def test_the_key_is_null_when_the_operator_set_none(client, db, app_settings) -> None:  # type: ignore[no-untyped-def]
    client.app.state.runtime.settings.google_maps_ios_key = None
    headers = {"Authorization": f"Bearer {pair(db)[1]}"}
    assert client.get("/v1/app/config", headers=headers).json() == {
        "maps": {"provider": "google", "ios_key": None}
    }


def test_the_key_is_never_logged(client, db) -> None:  # type: ignore[no-untyped-def]
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root = logging.getLogger()
    root.addHandler(handler)
    previous = root.level
    root.setLevel(logging.DEBUG)
    with structlog.testing.capture_logs() as captured:
        headers = {"Authorization": f"Bearer {pair(db)[1]}"}
        client.get("/v1/app/config", headers=headers)
        client.get("/v1/app/config")  # the unpaired one too
    root.removeHandler(handler)
    root.setLevel(previous)
    assert PLACEHOLDER not in stream.getvalue() and PLACEHOLDER not in repr(captured)


def test_the_setting_is_secret_and_empty_by_default() -> None:
    assert Settings.model_fields["google_maps_ios_key"].default is None
    assert Settings.model_fields["google_maps_server_key"].default is None
    shown = repr(Settings(env="test", timezone="Europe/Rome", google_maps_ios_key=PLACEHOLDER))  # type: ignore[arg-type]
    assert PLACEHOLDER not in shown  # a SecretStr: its repr is masked


def test_the_fixtures_match_the_models(client, db) -> None:  # type: ignore[no-untyped-def]
    import json

    from pisa.api import schemas
    from tests.conftest import PROTOCOL_DIR

    rest = PROTOCOL_DIR / "fixtures" / "rest"
    config = json.loads((rest / "app_config.json").read_text())
    assert schemas.AppConfig.model_validate(config).maps.ios_key == PLACEHOLDER
    headers = {"Authorization": f"Bearer {pair(db)[1]}"}
    assert client.get("/v1/app/config", headers=headers).json() == config
    sheet = schemas.PlaceDetails.model_validate_json((rest / "place_sheet_google.json").read_text())
    assert sheet.attribution == "Google Maps" and sheet.place_id and sheet.google_maps_uri
    results = schemas.PlaceSearchResponse.model_validate_json((rest / "place_search_google.json").read_text())
    assert results.results[0].attribution == "Google Maps" and results.results[0].provider == "google"
