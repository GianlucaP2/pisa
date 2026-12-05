"""The Gmail watchdog (over Google's MCP server): thread ids Gmail lists and pisa does not hold, at two checks
in a row, while no mail was stored for 6 hours, set `gmail_stalled` (counts and times only). It clears on the
next stored mail; the doctor's finding `gmail_sync_stalled` and `/readyz`'s `gmail: stalled` read it live.
Synthetic data only; against `tests/mcp_fake.py`, no network."""

from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import structlog
from fastapi.testclient import TestClient

from pisa.api.app import create_app
from pisa.services.gmail_watchdog import CHECK_KEY, STATE_KEY, stalled_now, watch
from pisa.services.worker_steps import BY_NAME
from tests.conftest import dsn
from tests.gateway_env import run
from tests.mcp_fake import GMAIL_HOST, FakeMcp
from tests.test_doctor_app_id import doctor, said
from tests.test_google_mcp import mcp_env, message
from tests.test_privacy_v2 import app_settings, tls  # noqa: F401 (fixtures)

NOW = datetime(2026, 10, 20, 11, 0, tzinfo=UTC)  # the fake's `now`: `newer_than:` counts from here
HOUR = timedelta(hours=1)


def mailbox(*threads: str) -> FakeMcp:
    """Gmail lists these threads (each one mail, within the last day)."""
    fake = FakeMcp()
    fake.threads.clear()
    for n, thread in enumerate(threads):
        fake.add_message(
            thread, message(f"m-{thread}", thread, epoch=(NOW - timedelta(hours=2 + n)).timestamp())
        )
    return fake


def hold(db: psycopg.Connection, thread: str, fetched: datetime) -> None:
    db.execute(
        "INSERT INTO email_messages (id, thread_id, sent_at, body, fetched_at) VALUES (%s, %s, %s, 'x', %s)",
        (f"held-{thread}", thread, fetched, fetched),
    )


def checks(
    db: psycopg.Connection, secrets_key: str, clock: Any, fake: FakeMcp, *moments: datetime, **kw: Any
) -> None:
    async def go() -> None:
        async with mcp_env(db, secrets_key, fake, clock, **kw) as (google, pool):
            for at in moments:
                await watch(pool, google, now=at)

    run(go)


def state(db: psycopg.Connection) -> dict[str, Any] | None:
    row = db.execute("SELECT value FROM app_settings WHERE key = %s", (STATE_KEY,)).fetchone()
    return row[0] if row else None


def test_two_checks_with_unheld_threads_and_six_silent_hours_say_stalled(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    hold(db, "t-old", NOW - timedelta(hours=7))
    fake = mailbox("t-a", "t-b", "t-old")  # t-old is held
    checks(db, secrets_key, clock, fake, NOW)
    assert state(db) is None  # one check: not yet
    checks(db, secrets_key, clock, fake, NOW + HOUR)
    assert state(db) == {"since": (NOW + HOUR).isoformat(), "unheld_threads": 2, "hours": 8}
    assert "t-a" not in str(db.execute("SELECT key, value FROM app_settings").fetchall())  # no ids kept
    assert fake.count(GMAIL_HOST, "search_threads") == 2
    call = next(a for _, t, a in fake.calls if t == "search_threads")
    assert call["query"] == "newer_than:1d -in:trash -in:drafts -in:chats" and call["pageSize"] == 50


def test_a_quiet_inbox_never_raises_it(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    hold(db, "t-a", NOW - timedelta(hours=30))  # nothing stored for a day, but nothing new to store
    checks(db, secrets_key, clock, mailbox("t-a"), NOW, NOW + HOUR, NOW + 2 * HOUR)
    assert state(db) is None
    checks(db, secrets_key, clock, mailbox(), NOW + 3 * HOUR, NOW + 4 * HOUR)  # an empty listing too
    assert state(db) is None


def test_other_unheld_threads_at_the_second_check_start_over(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    hold(db, "t-old", NOW - timedelta(hours=9))
    checks(db, secrets_key, clock, mailbox("t-a"), NOW)
    checks(db, secrets_key, clock, mailbox("t-b"), NOW + HOUR)  # t-a went by itself: not persisting
    assert state(db) is None
    checks(db, secrets_key, clock, mailbox("t-b"), NOW + 2 * HOUR)
    assert state(db) is not None


def test_mail_stored_recently_is_no_stall(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    hold(db, "t-old", NOW - timedelta(hours=2))
    checks(db, secrets_key, clock, mailbox("t-a"), NOW, NOW + HOUR)  # 3 h since the last stored mail
    assert state(db) is None
    checks(db, secrets_key, clock, mailbox("t-a"), NOW + 2 * HOUR, NOW + 3 * HOUR)  # 5 h
    assert state(db) is None
    checks(db, secrets_key, clock, mailbox("t-a"), NOW + 4 * HOUR)  # 6 h
    assert state(db) is not None


def test_it_clears_on_the_next_stored_mail_and_the_reading_is_live(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    hold(db, "t-old", NOW - timedelta(hours=7))
    fake = mailbox("t-a")
    checks(db, secrets_key, clock, fake, NOW, NOW + HOUR)
    assert state(db) is not None and stalled_now(db) == state(db)
    hold(db, "t-a", NOW + HOUR + timedelta(minutes=5))  # pisa stored mail
    assert state(db) is not None  # the check has not run yet…
    assert stalled_now(db) is None  # …and the live reading is already clear
    checks(db, secrets_key, clock, fake, NOW + 2 * HOUR)
    assert state(db) is None
    assert db.execute(
        "SELECT value->>'streak' FROM app_settings WHERE key = %s", (CHECK_KEY,)
    ).fetchone() == ("0",)


def test_over_rest_the_watchdog_does_nothing(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    hold(db, "t-old", NOW - timedelta(hours=9))
    fake = mailbox("t-a")
    checks(db, secrets_key, clock, fake, NOW, NOW + HOUR, NOW + 2 * HOUR, transport="rest")
    assert fake.hosts == [] and state(db) is None
    assert db.execute("SELECT 1 FROM app_settings WHERE key = %s", (CHECK_KEY,)).fetchone() is None


def test_it_is_an_hourly_step_of_the_sync_group() -> None:
    assert BY_NAME["gmail_watchdog"].group == "sync"


def stalled(db: psycopg.Connection, secrets_key: str, clock: Any) -> None:
    hold(db, "t-old", NOW - timedelta(hours=7))
    fake = mailbox("t-a", "t-b")
    checks(db, secrets_key, clock, fake, NOW, NOW + HOUR)


def test_the_doctor_says_it_in_the_approved_words_and_stops_when_mail_comes(
    db, secrets_key, clock, client, monkeypatch, capsys
) -> None:  # type: ignore[no-untyped-def]
    stalled(db, secrets_key, clock)
    code, out, err = doctor(monkeypatch, capsys, client, database_url=dsn(db), google_transport="mcp")
    assert code == 1 and said("ok") not in out
    assert (
        "Gmail is connected, but pisa has stored no new mail for 8 hours while Gmail lists 2 newer "
        "conversations. Nothing is lost in Gmail: pisa reads it once sync works again. Report the code "
        "gmail_sync_stalled."
    ) in err
    hold(db, "t-a", NOW + 2 * HOUR)
    code, out, err = doctor(monkeypatch, capsys, client, database_url=dsn(db), google_transport="mcp")
    assert (code, err) == (0, "") and said("ok") in out


def test_readyz_detail_says_stalled_and_stays_ready(db, secrets_key, clock, test_database_url) -> None:  # type: ignore[no-untyped-def]
    from pisa.settings import Settings

    plain = Settings(_env_file=None, timezone="UTC", database_url=test_database_url, google_transport="mcp")  # type: ignore[call-arg]
    assert TestClient(create_app(plain)).get("/readyz").json()["gmail"] == "ok"
    stalled(db, secrets_key, clock)
    response = TestClient(create_app(plain)).get("/readyz")
    assert response.status_code == 200 and response.json()["gmail"] == "stalled"  # a warning, not not-ready
    hold(db, "t-b", NOW + 2 * HOUR)
    assert TestClient(create_app(plain)).get("/readyz").json()["gmail"] == "ok"


def test_the_log_holds_counts_only(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    hold(db, "t-old", NOW - timedelta(hours=7))
    with structlog.testing.capture_logs() as logs:
        checks(db, secrets_key, clock, mailbox("t-secret-a", "t-secret-b"), NOW, NOW + HOUR)
    lines = [e for e in logs if e["event"].startswith("gmail_watchdog")]
    assert lines and all(
        isinstance(v, int) for e in lines for k, v in e.items() if k not in ("event", "log_level", "logger")
    )
    assert "t-secret" not in str(logs) and "m-t-" not in str(logs)
    assert lines[-1]["unheld"] == 2 and lines[-1]["stalled"] == 1
