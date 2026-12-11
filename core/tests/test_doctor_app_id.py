"""`pisa doctor` and the iPhone app's App ID (`<PISA_APNS_TEAM_ID>.<PISA_APNS_TOPIC>`, what App Attest proves
a phone's key against): one finding for each way the two settings are wrong, a note when both are unset, and
under `--live` a finding when an iPhone is paired with no App ID. Every text in English and Italian."""

# ruff: noqa: F811  (the fixtures imported below are redefined as arguments, as pytest wants)

import asyncio
from typing import Any

import psycopg
import pytest

from pisa import cli
from pisa.domain import guide
from tests.conftest import dsn, pair_v2
from tests.test_privacy_v2 import app_settings, tls  # noqa: F401 (fixtures: the client pairs over TLS)

TEAM = "A1B2C3D4E5"  # synthetic
FINDINGS = ("app_id_half", "app_id_team", "app_id_topic", "app_attest_env")
NEW_KEYS = (*FINDINGS, "app_id_unset", "app_id_unset_phone")


def doctor(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], client: Any, **update: Any
) -> tuple[int, str, str]:
    monkeypatch.setattr(cli, "configure_logging", lambda level, **_: None)
    settings = client.app.state.runtime.settings
    monkeypatch.setattr(cli, "get_settings", lambda: settings.model_copy(update={"language": "en"} | update))
    code = cli.main(["doctor"])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def said(key: str, lang: str = "en") -> str:
    return guide.doctor_text(key, lang)


def test_a_good_app_id_is_fine_and_says_nothing(
    client: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = doctor(monkeypatch, capsys, client, apns_team_id=TEAM, apns_topic="com.example.pisa")
    assert (code, err) == (0, "") and said("ok") in out
    assert not any(said(key) in out for key in ("app_id_unset", *FINDINGS))


@pytest.mark.parametrize(
    ("update", "key"),
    [
        ({"apns_team_id": TEAM, "apns_topic": None}, "app_id_half"),
        ({"apns_team_id": None, "apns_topic": "com.example.pisa"}, "app_id_half"),
        ({"apns_team_id": "EXAMPLETEAM", "apns_topic": "com.example.pisa"}, "app_id_team"),  # 11 characters
        ({"apns_team_id": "a1b2c3d4e5", "apns_topic": "com.example.pisa"}, "app_id_team"),  # not capitals
        ({"apns_team_id": TEAM, "apns_topic": f"{TEAM}.com.example.pisa"}, "app_id_topic"),  # team in front
        ({"apns_team_id": TEAM, "apns_topic": "pisa"}, "app_id_topic"),  # not a bundle id
        ({"apns_team_id": TEAM, "apns_topic": "com.example.pi sa"}, "app_id_topic"),
        (
            {"apns_team_id": TEAM, "apns_topic": "com.example.pisa", "app_attest_env": "development",
             "env": "prod"},
            "app_attest_env",
        ),
    ],
)  # fmt: skip
def test_each_wrong_app_id_is_a_finding_with_what_to_do(
    client: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    update: dict[str, Any], key: str,
) -> None:  # fmt: skip
    code, out, err = doctor(monkeypatch, capsys, client, **update)
    assert code == 1 and f"warning: {said(key)}" in err
    assert said("ok") not in out
    assert [k for k in FINDINGS if said(k) in err] == [key]  # and no other


def test_development_attestation_is_fine_off_a_production_server(
    client: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = doctor(
        monkeypatch, capsys, client, apns_team_id=TEAM, apns_topic="com.example.pisa",
        app_attest_env="development", env="dev",
    )  # fmt: skip
    assert (code, err) == (0, "")


@pytest.mark.parametrize("empty", [None, ""])
def test_no_app_id_is_a_note_not_a_finding(
    client: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], empty: Any
) -> None:
    """A headless server is fine without it: exit 0, like the executor's note."""
    code, out, err = doctor(monkeypatch, capsys, client, apns_team_id=empty, apns_topic=empty)
    assert (code, err) == (0, "")
    assert said("app_id_unset") in out and said("ok") in out


def test_the_notes_name_the_two_settings_and_no_longer_the_maps_key() -> None:
    for lang in ("en", "it"):
        note = said("app_id_unset", lang)
        assert "PISA_APNS_TEAM_ID" in note and "PISA_APNS_TOPIC" in note
        assert "Apple Maps" not in note and ("pisa app" in note or "app pisa" in note), note
    assert "same team" not in said("app_id_unset") and "stesso team" not in said("app_id_unset", "it")


def test_every_new_text_is_in_both_languages_and_names_pisa_in_lower_case() -> None:
    for key in NEW_KEYS:
        en, it = said(key), said(key, "it")
        assert en and it and en != it, key
        for text in (en, it):
            assert "Pisa" not in text, key
        assert "PISA_" in en and "PISA_" in it, key
    assert "PISA_APP_ATTEST_ENV" in said("app_attest_env") and "PISA_APP_ATTEST_ENV" in said(
        "app_attest_env", "it"
    )


def test_the_findings_come_out_in_italian_for_an_italian_server(
    client: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = doctor(monkeypatch, capsys, client, language="it", apns_team_id=TEAM, apns_topic="pisa")
    assert code == 1 and said("app_id_topic", "it") in err


# --- --live: an iPhone is paired and no App ID is set -------------------------------------------------------
def live(app_settings: Any, db: psycopg.Connection, **update: Any) -> tuple[bool, str, str | None]:
    from pisa.cli_doctor import live_lines

    settings = app_settings.model_copy(update={"database_url": dsn(db)} | update)
    return asyncio.run(live_lines(settings, "en"))  # type: ignore[return-value]


def test_live_says_a_paired_iphone_without_an_app_id_cannot_prove_its_key(
    app_settings: Any, db: psycopg.Connection
) -> None:
    unset = {"apns_team_id": None, "apns_topic": None}
    assert live(app_settings, db, **unset)[2] is None  # no phone yet: nothing to say
    pair_v2(db, "Watch", "watchos")
    pair_v2(db, "Laptop", "cli")
    assert live(app_settings, db, **unset)[2] is None  # only an iPhone counts
    device_id, _ = pair_v2(db, "iPhone", "ios")
    fine, _, phone = live(app_settings, db, **unset)
    assert phone == said("app_id_unset_phone") and fine is True  # the talker is another matter
    fine, _, phone = live(app_settings, db, apns_team_id=TEAM, apns_topic=None)  # half: still no attestation
    assert phone == said("app_id_unset_phone")
    fine, _, phone = live(app_settings, db, apns_team_id=TEAM, apns_topic="com.example.pisa")
    assert phone is None and fine is True
    db.execute("UPDATE devices SET revoked_at = now() WHERE id = %s", (device_id,))
    assert live(app_settings, db, **unset)[2] is None  # a revoked phone is not paired


def test_doctor_live_prints_that_finding_to_stderr_and_exits_1(
    app_settings: Any, db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    pair_v2(db, "iPhone", "ios")
    monkeypatch.setattr(cli, "configure_logging", lambda level, **_: None)
    unset = {"database_url": dsn(db), "language": "en", "apns_team_id": None, "apns_topic": None}
    monkeypatch.setattr(cli, "get_settings", lambda: app_settings.model_copy(update=unset))
    assert cli.main(["doctor", "--live"]) == 1
    captured = capsys.readouterr()
    assert f"warning: {said('app_id_unset_phone')}" in captured.err
    assert said("ok") not in captured.out


def test_the_phone_finding_names_what_a_key_that_cannot_be_proven_loses() -> None:
    for lang in ("en", "it"):
        text = said("app_id_unset_phone", lang)
        assert "PISA_APNS_TEAM_ID" in text and "PISA_APNS_TOPIC" in text
