"""`pisa perception on | off | status` (contract 2.9, E1): the host's command over the same façade as `POST
/v1/perception`. `on` is class `egress` and `off` class `account`: the host acts as a `device` key, so a
policy that asks more for the class refuses it with 403 `signature_kind_required`. "Turn off and delete" is
the app's."""

import re
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

from pisa import cli
from pisa.domain import signing
from pisa.domain.errors import PisaError
from pisa.perception.live import state as optin
from pisa.services import signing_policy
from pisa.settings import get_perception_settings, get_settings
from tests.conftest import pair, set_key
from tests.test_perception_live import both, url_of

NO_FEATURE = "There is no such feature on this server."


@pytest.fixture
def host(
    test_database_url: str, secrets_key: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[psycopg.Connection]:
    """A database of its own (core and perception), the feature on, a folder for the copies, a model in the
    slot with a device's consent: everything `on` needs. A test takes one away."""
    with both(test_database_url, "_pcli") as conn:
        monkeypatch.setenv("PISA_DATABASE_URL", url_of(conn))
        monkeypatch.setenv("PISA_SECRETS_KEY", secrets_key)
        monkeypatch.setenv("PISA_EXPERIMENTAL", "perception")
        monkeypatch.setenv("PISA_PERCEPTION_BLOBS", str(tmp_path / "blobs"))
        get_settings.cache_clear()
        get_perception_settings.cache_clear()
        set_key(conn, secrets_key)
        set_model(conn, "openai:gpt-test")
        pair(conn)  # a device whose consent covers the disclosure as it now is
        yield conn
        get_settings.cache_clear()
        get_perception_settings.cache_clear()


def set_model(conn: psycopg.Connection, ref: str | None) -> None:
    conn.execute(
        "INSERT INTO model_slots (id, model_ref) VALUES ('perception.extract', %s) "
        "ON CONFLICT (id) DO UPDATE SET model_ref = EXCLUDED.model_ref",
        (ref,),
    )


def enabled(conn: psycopg.Connection) -> bool:
    return optin.enabled(conn)


def set_policy(conn: psycopg.Connection, minimum: str, **floors: str) -> None:
    values = {c: floors.get(c, minimum) for c in signing.FLOORED}
    conn.execute(
        "UPDATE signing_policy SET minimum = %s, floors = %s, version = version + 1 WHERE id = 1",
        (minimum, Jsonb(values)),
    )


def run(*words: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = cli.main(["perception", *words])
    out = capsys.readouterr()
    shown = "".join(  # what the command prints, not the test process's own log lines
        line + "\n" for line in out.out.splitlines() if re.fullmatch(r"[a-z. ]+: .+", line)
    )
    return code, shown, out.err


def test_on_works_where_the_policy_lets_the_host_act_for_egress(
    host: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run("on", capsys=capsys)
    assert code == 0 and enabled(host)
    assert "enabled: yes" in out.splitlines()


def test_on_is_refused_when_the_policy_asks_a_stronger_key_for_egress(
    host: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    set_policy(host, "device", egress="presence")  # as a server that asked for more than a device key
    code, out, err = run("on", capsys=capsys)
    assert code == 1 and not enabled(host) and out == ""
    assert signing_policy.kind_required("presence").message in err
    assert "Sign it on a device that holds such a key" in err


def test_the_refusal_is_the_existing_code() -> None:
    from pisa import cli_perception

    policy = signing.Policy("device", {**dict.fromkeys(signing.FLOORED, "device"), "egress": "biometric"}, 1)
    with pytest.raises(PisaError) as refused:
        cli_perception.allow(policy, "egress")
    assert refused.value.code == "signature_kind_required"
    cli_perception.allow(policy, "account")  # the minimum is a device key: the host acts for it


def test_off_is_class_account_and_keeps_what_pisa_worked_out(
    host: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run("on", capsys=capsys)[0] == 0
    set_policy(host, "device", egress="presence")  # off is `account`: the minimum, a device key
    code, out, _ = run("off", capsys=capsys)
    assert code == 0 and not enabled(host) and "enabled: no" in out.splitlines()


def test_off_is_refused_when_the_minimum_asks_a_stronger_key(
    host: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run("on", capsys=capsys)[0] == 0
    set_policy(host, "presence")
    code, _, err = run("off", capsys=capsys)
    assert code == 1 and enabled(host) and signing_policy.kind_required("presence").message in err


def test_there_is_no_off_and_delete_here(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["perception", "off", "--delete"])  # the signed erase of the app only
    capsys.readouterr()


@pytest.mark.parametrize(
    ("take_away", "words"),
    [
        ("model", "Choose a model for the second reading in Settings → AI models."),
        ("consent", "Allow the second reading in the AI consent first."),
        ("storage", "The server has no folder for pisa's copies of attachments."),
    ],
)
def test_on_says_what_is_missing_with_the_route_s_words_and_is_not_half_on(
    host: psycopg.Connection, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    take_away: str, words: str,
) -> None:  # fmt: skip
    if take_away == "model":
        set_model(host, None)
    elif take_away == "consent":
        host.execute("UPDATE devices SET ai_consent_revision = NULL")
    else:
        monkeypatch.delenv("PISA_PERCEPTION_BLOBS")
        get_perception_settings.cache_clear()
    code, out, err = run("on", capsys=capsys)
    assert code == 1 and out == "" and words in err and not enabled(host)


def test_status_prints_codes_only(host: psycopg.Connection, capsys: pytest.CaptureFixture[str]) -> None:
    host.execute(
        "INSERT INTO email_messages (id, thread_id, from_name, from_address, to_addresses, subject, sent_at, "
        "labels, snippet, body, fetched_at, intake_status) VALUES ('m1', 't1', 'Lumen Oak', "
        "'shop@lumen-oak.example', ARRAY['me@example.invalid'], 'Your lumen order has shipped', now(), "
        "ARRAY['INBOX'], '', 'Your order 12345 has shipped.', now(), 'done')"
    )
    code, out, _ = run("status", capsys=capsys)
    assert code == 0
    assert out.splitlines() == [
        "enabled: no", "since: -", "ready.model: yes", "ready.consent: yes", "ready.storage: yes",
        "paused.code: -",
    ]  # fmt: skip
    assert "lumen" not in out.lower() and "12345" not in out
    run("on", capsys=capsys)
    with host.transaction():
        host.execute(
            "UPDATE perception.live SET paused = %s",
            (Jsonb({"code": "budget_exceeded", "since": "2026-12-01T08:00:00+00:00"}),),
        )
    lines = run("status", capsys=capsys)[1].splitlines()
    assert (
        lines[0] == "enabled: yes"
        and lines[1].startswith("since: 20")
        and lines[-1] == "paused.code: budget_exceeded"
    )


def test_status_prints_the_past_days_progress_as_counts(
    host: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    run("on", capsys=capsys)
    assert run("status", capsys=capsys)[1].splitlines()[-1] == "paused.code: -"  # no read asked: no line
    host.execute(
        "UPDATE perception.live SET backfill_days = 14, backfill_at = now(), backfill_mails = 4, "
        "backfill_cap_eur = 0.04, backfill_stopped = 'cap'"
    )
    host.execute(
        "INSERT INTO perception.intake (sense, source_ref, sent_at, enqueued_at, state, done_at, backfill) "
        "VALUES ('mail', 'f1', now(), now(), 'done', now(), true), "
        "('mail', 'f2', now(), now(), 'done', now(), true)"
    )
    lines = run("status", capsys=capsys)[1].splitlines()
    assert lines[-1] == "past days: stopped at its cap, 2 of 4 mails read"
    host.execute(
        "UPDATE perception.live SET backfill_mails = NULL, backfill_cap_eur = NULL, backfill_stopped = NULL"
    )
    assert run("status", capsys=capsys)[1].splitlines()[-1] == "past days: reading, 2 mails read so far"
    host.execute("UPDATE perception.live SET backfill_stopped = 'fetch_failed'")
    assert run("status", capsys=capsys)[1].splitlines()[-1] == (
        "past days: failed: the mail could not be fetched; turn reading off and on to try again, "
        "2 mails read so far"
    )
    host.execute("UPDATE perception.live SET backfill_stopped = NULL, enabled = false")
    assert run("status", capsys=capsys)[1].splitlines()[-1] == (
        "past days: stopped before it was through, 2 mails read so far"
    )


def test_status_says_what_turning_it_on_still_needs(
    host: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    set_model(host, None)
    lines = run("status", capsys=capsys)[1].splitlines()
    assert "ready.model: no" in lines and "ready.storage: yes" in lines


@pytest.mark.parametrize("words", [("on",), ("off",), ("status",)])
def test_with_the_feature_off_the_command_says_so(
    host: psycopg.Connection, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    words: tuple[str, ...],
) -> None:  # fmt: skip
    monkeypatch.setenv("PISA_EXPERIMENTAL", "")
    get_settings.cache_clear()
    code, out, err = run(*words, capsys=capsys)
    assert code == 1 and out == "" and f"{NO_FEATURE} Check PISA_EXPERIMENTAL." in err
    assert not enabled(host)
