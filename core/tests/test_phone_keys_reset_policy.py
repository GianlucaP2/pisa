"""PK-1: `pisa phone-keys reset` never lowers the signing policy unless told to (`--lower-policy`), keeps the
policy it replaced, and offers the raise back to the kept iPhone once it holds a key of the kind that policy
needed. The raise is still the phone's signed change: the server never applies it alone."""

import json
from typing import Any

import psycopg
import pytest
from structlog.testing import capture_logs

import pisa.cli
from pisa.cli import main
from pisa.services import signing_policy
from tests.app_attest_fake import FakeApple
from tests.conftest import pair_v2_key
from tests.phone_signing import attested
from tests.test_signing_policy import auth, change, policy, set_policy


@pytest.fixture
def host(app_settings, monkeypatch):  # type: ignore[no-untyped-def]
    monkeypatch.setenv("PISA_DATABASE_URL", app_settings.database_url)
    monkeypatch.setattr("pisa.cli.configure_logging", lambda level, **_: None)


def state(db: psycopg.Connection) -> tuple[Any, ...]:
    return (
        db.execute("SELECT minimum, floors, version FROM signing_policy").fetchone(),
        db.execute("SELECT count(*) FROM phone_keys").fetchone(),
        db.execute("SELECT count(*) FROM devices WHERE revoked_at IS NULL").fetchone(),
    )


def restore(db: psycopg.Connection) -> Any:
    row = db.execute(
        "SELECT value FROM app_settings WHERE key = %s", (signing_policy.RESTORE_KEY,)
    ).fetchone()
    return None if row is None else row[0]


def raised_server(db: psycopg.Connection, minimum: str = "presence") -> str:
    """A server at `minimum` with a stored key on the iPhone and another device to be revoked."""
    phone, _, _ = pair_v2_key(db, "iPhone", "ios")
    pair_v2_key(db, "Laptop", "cli")
    db.execute(
        "INSERT INTO phone_keys (key_id, public_key, device_id, created_at, kind) "
        "VALUES ('old', '\\x00', %s, now(), 'biometric')",
        (phone,),
    )
    set_policy(db, minimum)
    return phone


def test_reset_refuses_to_lower_the_policy_without_the_flag(
    db: psycopg.Connection, host: None, capsys: pytest.CaptureFixture[str]
) -> None:
    phone = raised_server(db)
    before = state(db)
    assert main(["phone-keys", "reset", "--keep", phone]) == 1
    assert state(db) == before and restore(db) is None  # nothing changed
    out = capsys.readouterr()
    assert pisa.cli.RESET_REFUSED in out.err
    assert "minimum presence;" in out.err and "→ minimum device;" in out.err and "--lower-policy" in out.err


def test_reset_with_the_flag_lowers_and_keeps_the_policy_it_replaced(
    db: psycopg.Connection, host: None, capsys: pytest.CaptureFixture[str]
) -> None:
    phone = raised_server(db, "presence")
    version = db.execute("SELECT version FROM signing_policy").fetchone()[0]  # type: ignore[index]
    assert main(["phone-keys", "reset", "--keep", phone, "--lower-policy"]) == 0
    row = db.execute("SELECT minimum, version FROM signing_policy").fetchone()
    assert row == ("device", version + 1)
    assert restore(db) is not None and restore(db)["minimum"] == "presence"
    assert restore(db)["floors"]["send"] == "presence"
    out = capsys.readouterr().out
    assert "before → after: minimum presence;" in out
    assert "signing policy is back to device keys" in out  # the approved notice is unchanged


def test_reset_of_a_server_already_at_device_needs_no_flag_and_keeps_nothing(
    db: psycopg.Connection, host: None
) -> None:
    phone = raised_server(db, "device")
    assert main(["phone-keys", "reset", "--keep", phone]) == 0
    assert restore(db) is None


def fresh_phone(db: psycopg.Connection) -> tuple[str, str]:
    phone, token, _ = pair_v2_key(db, "iPhone", "ios")
    return phone, token


def lowered_from(client: Any, db: psycopg.Connection, kind: str) -> tuple[str, str]:
    """The kept iPhone of a server that had `kind` before a reset with the flag: (device id, token)."""
    phone, token = fresh_phone(db)
    set_policy(db, kind)
    assert main(["phone-keys", "reset", "--keep", phone, "--lower-policy"]) == 0
    return phone, token


def test_offer_absent_before_a_key_registers_and_for_a_weaker_kind(
    client: Any, db: psycopg.Connection, host: None
) -> None:
    _, token = lowered_from(client, db, "biometric")
    assert policy(client, token)["restore_to"] is None  # no key yet
    _, made = attested(client, auth(token), FakeApple(), "se1", "presence")
    assert made.status_code == 201, made.text
    got = policy(client, token)
    assert got["minimum"] == "device" and got["restore_to"] is None  # presence is weaker than biometric


def test_offer_is_prefilled_and_needs_the_phones_signature(
    client: Any, db: psycopg.Connection, host: None
) -> None:
    _, token = lowered_from(client, db, "presence")
    assert policy(client, token)["restore_to"] is None
    key, made = attested(client, auth(token), FakeApple(), "se1", "presence")
    assert made.status_code == 201, made.text
    got = policy(client, token)
    offer = got["restore_to"]
    assert got["minimum"] == "device"  # the server never raises it alone
    assert offer["needs"] == "presence" and offer["minimum"] == "presence"
    assert offer["floors"]["send"] == "presence" and offer["floors"]["keys"] == "presence"
    # unsigned: refused, and the policy stays
    bare = client.put("/v1/signing/policy", json={"minimum": "presence"}, headers=auth(token))
    assert bare.status_code in (400, 401, 403, 422)
    assert policy(client, token)["minimum"] == "device"
    # the phone signs exactly the prefilled change: it applies, and the offer is gone
    body = {"minimum": offer["minimum"], "floors": offer["floors"]}
    done = change(client, token, key, "se1", body)
    assert done.status_code == 200, done.text
    assert done.json()["minimum"] == "presence" and done.json()["restore_to"] is None
    assert restore(db) is None


def test_the_log_line_holds_versions_only(db: psycopg.Connection, host: None) -> None:
    phone = raised_server(db, "presence")
    version = db.execute("SELECT version FROM signing_policy").fetchone()[0]  # type: ignore[index]
    with capture_logs() as logs:
        assert main(["phone-keys", "reset", "--keep", phone, "--lower-policy"]) == 0
    lines = [log for log in logs if log["event"] == "phone_keys_reset"]
    assert len(lines) == 1
    assert {k: v for k, v in lines[0].items() if k not in ("event", "log_level")} == {
        "version_before": version,
        "version_after": version + 1,
    }
    assert "iPhone" not in json.dumps(lines[0], default=str) and phone not in json.dumps(
        lines[0], default=str
    )
