"""`pisa doctor --live`: perception's store must be readable and writable as the role the server runs as.
A missing GRANT (a two-role deployment whose migration did not grant the application role) or a store that
was never migrated is an operator finding, `perception_store_unavailable`, said only where reading mail is
on. Synthetic data only."""

from typing import Any

import psycopg
import pytest

from pisa import cli
from pisa.domain import guide
from tests.test_perception_grants import _as, deployed, two_roles  # noqa: F401

KEY = "perception_store_unavailable"


def test_the_finding_is_in_both_languages_and_names_pisa_in_lower_case() -> None:
    en, it = guide.doctor_text(KEY, "en"), guide.doctor_text(KEY, "it")
    assert en and it and en != it
    for text in (en, it):
        assert "Pisa" not in text and "pisa" in text and "pisa migrate" in text


def test_one_missing_grant_makes_the_store_unavailable_to_the_application_role(deployed: str) -> None:  # noqa: F811
    from pisa.cli_doctor import perception_store_unavailable

    with _as(deployed, "pisa_app") as app:
        assert perception_store_unavailable(app) is False
    with _as(deployed, "pisa_migrate") as owner:
        owner.execute("REVOKE INSERT ON perception.intake FROM pisa_app")
    with _as(deployed, "pisa_app") as app:
        assert perception_store_unavailable(app) is True  # one missing GRANT


def test_a_store_that_was_never_migrated_is_unavailable(db: psycopg.Connection) -> None:
    from pisa.cli_doctor import perception_store_unavailable

    assert perception_store_unavailable(db) is True


def _doctor(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], settings: Any, **update: Any
) -> tuple[int, str]:
    monkeypatch.setattr(cli, "configure_logging", lambda level, **_: None)
    monkeypatch.setattr(cli, "get_settings", lambda: settings.model_copy(update=update))
    code = cli.main(["doctor", "--live"])
    return code, capsys.readouterr().err


def test_doctor_live_says_it_only_where_reading_mail_is_on(
    app_settings: Any, db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    from tests.test_doctor_app_id import dsn

    base = {"database_url": dsn(db), "language": "en", "apns_team_id": "A1B2C3D4E5", "apns_topic": "pisa"}
    _, err = _doctor(monkeypatch, capsys, app_settings, **base, experimental="")
    assert guide.doctor_text(KEY, "en") not in err  # off: nothing to say
    code, err = _doctor(monkeypatch, capsys, app_settings, **base, experimental="perception")
    assert code == 1 and f"warning: {guide.doctor_text(KEY, 'en')}" in err  # on, no store
