"""The Gmail watchdog (over Google's MCP server): thread ids Gmail lists and pisa does not hold, at two checks
in a row, while no mail was stored for 6 hours, set `gmail_stalled` (counts and times only). It clears on the
next stored mail; the doctor's finding `gmail_sync_stalled` reads it live (`/readyz` no longer carries it,
contract 2.10).
Synthetic data only; against `tests/mcp_fake.py`, no network."""

from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import psycopg.types.json
import pytest
import structlog
from fastapi.testclient import TestClient

from pisa.api.app import create_app
from pisa.domain import guide, locale
from pisa.services.gmail_watchdog import CHECK_KEY, STATE_KEY, stalled_now, watch
from pisa.services.google_prompts import TOOL_WAITS
from pisa.services.google_sync import OMITTED_KEY, SHORT_KEY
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


def test_readyz_no_longer_carries_gmail_and_the_doctor_still_does(  # type: ignore[no-untyped-def]
    db, secrets_key, clock, test_database_url, client, monkeypatch, capsys
) -> None:
    from pisa.settings import Settings

    plain = Settings(_env_file=None, timezone="UTC", database_url=test_database_url, google_transport="mcp")  # type: ignore[call-arg]
    stalled(db, secrets_key, clock)
    response = TestClient(create_app(plain)).get("/readyz")  # unauthenticated: no word of their mail
    assert response.status_code == 200 and "gmail" not in response.json()
    assert {"status", "checks", "push", "relay", "signing"} <= set(response.json())
    code, _, err = doctor(monkeypatch, capsys, client, database_url=dsn(db), google_transport="mcp")
    assert code == 1 and "gmail_sync_stalled" in err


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


# --- H2: a listing short at 3 polls in a row, and a week far below the month before -----------------------


def short_streak(db: psycopg.Connection) -> int:
    row = db.execute("SELECT value->>'streak' FROM app_settings WHERE key = %s", (SHORT_KEY,)).fetchone()
    return int(row[0]) if row else 0


def test_three_short_listings_in_a_row_say_stalled_until_a_whole_one_and_stored_mail(  # type: ignore[no-untyped-def]
    db, secrets_key, clock
) -> None:
    from tests.test_google_mcp_poll import Mailbox

    box = Mailbox(db, secrets_key, clock)
    box.sync()
    box.fake.ignores_paging = 2  # the server answers its first page again: every listing is short
    for _ in range(2):
        box.poll()
    assert short_streak(db) == 2
    checks(db, secrets_key, clock, box.fake, clock.now)
    assert state(db) is None  # two: not yet
    box.poll()
    assert short_streak(db) == 3
    box.fake.add_message("t-new", message("m-new", "t-new", epoch=clock.now.timestamp() + 30))
    box.poll()  # still short, though it stored the newest mail (the first page holds it)
    checks(db, secrets_key, clock, box.fake, clock.now + timedelta(minutes=1))
    assert (state(db) or {}).get("cause") == "short"
    assert stalled_now(db) == state(db)  # mail stored since does not clear it: the listing is still short
    box.fake.ignores_paging = 0
    box.fake.add_message("t-new2", message("m-new2", "t-new2", epoch=clock.now.timestamp() + 90))
    box.poll()  # whole, and mail stored
    assert short_streak(db) == 0
    assert stalled_now(db) is None
    checks(db, secrets_key, clock, box.fake, clock.now + timedelta(minutes=1))
    assert state(db) is None


def fetched(db: psycopg.Connection, prefix: str, count: int, start: datetime, days: int) -> None:
    """`count` stored mails, spread over the `days` days from `start`."""
    db.execute(
        "INSERT INTO email_messages (id, thread_id, sent_at, body, fetched_at) "
        "SELECT %s || n, 't-' || %s || n, t, 'x', t FROM ("
        "SELECT n, %s::timestamptz + (n * %s::interval) AS t FROM generate_series(0, %s - 1) n) s",
        (prefix, prefix, start, timedelta(days=days) / count, count),
    )


def test_a_week_below_a_quarter_of_the_month_before_says_stalled(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fetched(db, "old", 6 * 28, NOW - timedelta(days=35), 28)  # 6 a day the 28 days before
    fetched(db, "week", 8, NOW - timedelta(days=7), 7)  # 8 this week: under 42 / 4
    hold(db, "t-a", NOW - timedelta(hours=1))
    with structlog.testing.capture_logs() as logs:
        checks(db, secrets_key, clock, mailbox("t-a"), NOW)
    assert state(db) == {
        "since": NOW.isoformat(),
        "unheld_threads": 0,
        "hours": 1,
        "cause": "baseline",
        "week": 9,
        "expected": 42,
    }
    assert stalled_now(db) == state(db)
    line = next(e for e in logs if e["event"] == "gmail_watchdog")
    assert (line["week"], line["weekly_before"]) == (9, 42)
    # mail stored after it does not clear it: the week, still low, is under a quarter of the 42 it keeps
    hold(db, "t-b", NOW + HOUR)
    assert stalled_now(db) == state(db)
    checks(db, secrets_key, clock, mailbox("t-a", "t-b"), NOW + 2 * HOUR, NOW + 3 * HOUR)
    assert (state(db) or {}).get("cause") == "baseline" and (state(db) or {}).get("expected") == 42


WEEKS = timedelta(days=7)


def collapsed(db: psycopg.Connection, secrets_key: str, clock: Any) -> None:
    """38 a day for 28 days, then 2 a day for a week: the check at NOW says `baseline` against 266 a week."""
    fetched(db, "old", 38 * 28, NOW - timedelta(days=35), 28)
    fetched(db, "w0", 14, NOW - WEEKS, 7)
    hold(db, "t-a", NOW - timedelta(hours=1))
    checks(db, secrets_key, clock, mailbox("t-a"), NOW)
    assert (state(db) or {}).get("cause") == "baseline" and (state(db) or {}).get("expected") == 266


def test_a_collapse_that_stays_low_keeps_the_baseline_stall_against_its_stored_rate(  # type: ignore[no-untyped-def]
    db, secrets_key, clock
) -> None:
    collapsed(db, secrets_key, clock)
    for k in range(1, 7):  # six more weeks at 2 a day: the 28 days before fill with low days
        fetched(db, f"w{k}", 14, NOW + (k - 1) * WEEKS, 7)
        checks(db, secrets_key, clock, mailbox("t-a"), NOW + k * WEEKS)
        assert (state(db) or {}).get("cause") == "baseline", k
    assert state(db) == {
        "since": NOW.isoformat(),
        "unheld_threads": 0,
        "hours": 12,  # 2 a day: the last one 12 hours before
        "cause": "baseline",
        "week": 14,
        "expected": 266,
    }
    assert stalled_now(db) == state(db)


def test_a_week_back_at_a_quarter_of_the_stored_rate_clears_it(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    collapsed(db, secrets_key, clock)
    fetched(db, "w1", 66, NOW, 7)  # 66 of 266: still under a quarter (66.5)
    checks(db, secrets_key, clock, mailbox("t-a"), NOW + WEEKS)
    assert (state(db) or {}).get("cause") == "baseline"
    fetched(db, "w1b", 1, NOW + WEEKS - HOUR, 1)  # 67: a quarter
    checks(db, secrets_key, clock, mailbox("t-a"), NOW + WEEKS)
    assert state(db) is None and stalled_now(db) is None


def test_after_a_recovery_it_is_not_said_again_for_seven_days(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    collapsed(db, secrets_key, clock)
    fetched(db, "w1", 70, NOW, 7)
    checks(db, secrets_key, clock, mailbox("t-a"), NOW + WEEKS)
    assert state(db) is None
    # nothing stored after: by day 13 the week holds 10 of the 70, far under a quarter of the month before
    checks(db, secrets_key, clock, mailbox("t-a"), NOW + WEEKS + timedelta(days=6))
    assert state(db) is None  # still quiet
    checks(db, secrets_key, clock, mailbox("t-a"), NOW + 2 * WEEKS + HOUR)
    assert (state(db) or {}).get("cause") == "baseline"


def test_a_quiet_month_or_a_steady_week_is_no_baseline_stall(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fetched(db, "old", 4 * 28, NOW - timedelta(days=35), 28)  # 4 a day: under the 5 a day it needs
    hold(db, "t-a", NOW - timedelta(hours=1))
    checks(db, secrets_key, clock, mailbox("t-a"), NOW)
    assert state(db) is None
    fetched(db, "more", 2 * 28, NOW - timedelta(days=35), 28)  # 6 a day now
    fetched(db, "week", 11, NOW - timedelta(days=7), 7)  # with t-a, 12 of 42: above a quarter
    checks(db, secrets_key, clock, mailbox("t-a"), NOW + HOUR)
    assert state(db) is None


# --- each cause in its own approved words ------------------------------------------------------------------

HINT = {
    "en": "Nothing is lost in Gmail: pisa reads it once sync works again. Report the code "
    "gmail_sync_stalled.",
    "it": "In Gmail non si perde nulla: pisa la legge quando la sincronizzazione torna a funzionare. "
    "Segnala il codice gmail_sync_stalled.",
}
SAID = {
    (
        "short",
        "en",
    ): "Gmail is connected, but its listing came back cut short in the last 3 checks, so pisa may "
    "be missing new mail.",
    (
        "short",
        "it",
    ): "Gmail è collegato, ma il suo elenco è arrivato incompleto negli ultimi 3 controlli, quindi "
    "pisa potrebbe perdere posta nuova.",
    (
        "baseline",
        "en",
    ): "Gmail is connected, but pisa stored 9 mails in the last 7 days, against about 42 a week "
    "before, so it may be missing new mail.",
    (
        "baseline",
        "it",
    ): "Gmail è collegato, ma pisa ha salvato 9 mail negli ultimi 7 giorni, contro circa 42 a "
    "settimana prima, quindi potrebbe perdere posta nuova.",
}


@pytest.mark.parametrize("lang", ["en", "it"])
@pytest.mark.parametrize("cause", ["short", "baseline"])
def test_the_doctor_says_each_cause_in_its_own_words(  # type: ignore[no-untyped-def]
    db, secrets_key, clock, client, monkeypatch, capsys, cause, lang
) -> None:
    hold(db, "t-a", NOW - timedelta(hours=1))
    if cause == "short":
        db.execute(
            "INSERT INTO app_settings (key, value) VALUES (%s, %s)",
            (SHORT_KEY, psycopg.types.json.Jsonb({"streak": 3})),
        )
    else:
        fetched(db, "old", 6 * 28, NOW - timedelta(days=35), 28)
        fetched(db, "week", 8, NOW - timedelta(days=7), 7)
    checks(db, secrets_key, clock, mailbox("t-a"), NOW)
    assert (state(db) or {}).get("cause") == cause
    code, _, err = doctor(
        monkeypatch, capsys, client, database_url=dsn(db), google_transport="mcp", language=lang
    )
    assert code == 1
    assert f"{SAID[cause, lang]} {HINT[lang]}" in err


# --- threads Gmail omits from its listing (security or DLP filters): reason codes and counts --------------


def omitted_were(db: psycopg.Connection, counts: dict[str, int]) -> None:
    """The last whole listing's omitted threads, as the poll stores them (`google_sync.OMITTED_KEY`)."""
    db.execute(
        "INSERT INTO app_settings (key, value) VALUES (%s, %s)",
        (OMITTED_KEY, psycopg.types.json.Jsonb({"omitted": counts, "at": NOW.isoformat()})),
    )


def withheld_lines(counts: dict[str, int], lang: str = "en") -> list[str]:
    words = locale.pick(guide.OMITTED_WORDS, lang)
    return [f"warning: {words[code]} ({code}: {n})" for code, n in sorted(counts.items())]


@pytest.mark.parametrize("lang", ["en", "it"])
def test_threads_gmail_withholds_are_a_stall_the_doctor_fails_on_in_the_approved_words(  # type: ignore[no-untyped-def]
    db, secrets_key, clock, client, monkeypatch, capsys, lang
) -> None:
    hold(db, "t-a", NOW - timedelta(hours=1))  # mail is fresh: withheld threads alone are the stall
    omitted_were(db, {"PROMPT_INJECTION_SUSPECTED": 140, "SPAM": 0, "OTHER": 2})
    checks(db, secrets_key, clock, mailbox("t-a"), NOW)
    assert state(db) == {
        "since": NOW.isoformat(), "unheld_threads": 0, "hours": 1, "cause": "withheld",
        "withheld": {"OTHER": 2, "PROMPT_INJECTION_SUSPECTED": 140},
    }  # fmt: skip
    assert (stalled_now(db) or {}).get("cause") == "withheld"
    code, out, err = doctor(
        monkeypatch, capsys, client, database_url=dsn(db), google_transport="mcp", language=lang
    )
    assert code == 1 and said("ok", lang) not in out
    assert err.splitlines() == withheld_lines({"OTHER": 2, "PROMPT_INJECTION_SUSPECTED": 140}, lang)
    assert "SPAM" not in out + err
    hold(db, "t-b", NOW + HOUR)  # stored mail does not clear it…
    assert (stalled_now(db) or {}).get("cause") == "withheld"
    db.execute("DELETE FROM app_settings WHERE key = %s", (OMITTED_KEY,))
    omitted_were(db, {"SPAM": 0})  # …a whole listing with none withheld does, live
    assert stalled_now(db) is None
    code, out, err = doctor(
        monkeypatch, capsys, client, database_url=dsn(db), google_transport="mcp", language=lang
    )
    assert (code, err) == (0, "") and said("ok", lang) in out
    checks(db, secrets_key, clock, mailbox("t-a"), NOW + 2 * HOUR)
    assert state(db) is None


def test_withheld_is_a_stall_and_readyz_carries_no_word_of_it(
    db, secrets_key, clock, test_database_url
) -> None:  # type: ignore[no-untyped-def]
    from pisa.settings import Settings

    plain = Settings(_env_file=None, timezone="UTC", database_url=test_database_url, google_transport="mcp")  # type: ignore[call-arg]
    hold(db, "t-a", NOW - timedelta(hours=1))
    omitted_were(db, {"DATA_PROTECTION_POLICY": 3})
    checks(db, secrets_key, clock, mailbox("t-a"), NOW)
    assert (stalled_now(db) or {}).get("cause") == "withheld"
    response = TestClient(create_app(plain)).get("/readyz")  # contract 2.10: unauthenticated, no word of mail
    assert response.status_code == 200 and "gmail" not in response.json()


def test_withheld_wins_over_baseline_and_short(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    hold(db, "t-a", NOW - timedelta(hours=1))
    fetched(db, "old", 6 * 28, NOW - timedelta(days=35), 28)
    fetched(db, "week", 8, NOW - timedelta(days=7), 7)
    checks(db, secrets_key, clock, mailbox("t-a"), NOW)
    assert (state(db) or {}).get("cause") == "baseline"
    omitted_were(db, {"SPAM": 4})
    db.execute(
        "INSERT INTO app_settings (key, value) VALUES (%s, %s)",
        (SHORT_KEY, psycopg.types.json.Jsonb({"streak": 3})),
    )
    checks(db, secrets_key, clock, mailbox("t-a"), NOW + HOUR)
    assert (state(db) or {}).get("cause") == "withheld" and (state(db) or {})["withheld"] == {"SPAM": 4}
    assert (stalled_now(db) or {}).get("cause") == "withheld"


def test_unheld_threads_keep_their_own_finding_and_the_withheld_lines_follow(  # type: ignore[no-untyped-def]
    db, secrets_key, clock, client, monkeypatch, capsys
) -> None:
    stalled(db, secrets_key, clock)
    omitted_were(db, {"SPAM": 4})
    code, _, err = doctor(monkeypatch, capsys, client, database_url=dsn(db), google_transport="mcp")
    assert code == 1
    assert "Gmail lists 2 newer conversations." in err and withheld_lines({"SPAM": 4})[0] in err


def test_a_day_without_mail_and_withheld_threads_is_not_healthy(  # type: ignore[no-untyped-def]
    db, secrets_key, clock, client, monkeypatch, capsys
) -> None:
    hold(db, "t-a", NOW - timedelta(hours=25))
    omitted_were(db, {"SUSPICIOUS_SENDER": 1})
    checks(db, secrets_key, clock, mailbox("t-a"), NOW)
    assert (stalled_now(db) or {}).get("cause") == "withheld"
    code, _, _ = doctor(monkeypatch, capsys, client, database_url=dsn(db), google_transport="mcp")
    assert code == 1


def test_a_day_without_mail_and_none_withheld_says_nothing_new(  # type: ignore[no-untyped-def]
    db, secrets_key, clock, client, monkeypatch, capsys
) -> None:
    hold(db, "t-a", NOW - timedelta(hours=30))
    omitted_were(db, {"SPAM": 0})
    checks(db, secrets_key, clock, mailbox("t-a"), NOW, NOW + HOUR, NOW + 2 * HOUR)
    assert state(db) is None and stalled_now(db) is None
    code, out, err = doctor(monkeypatch, capsys, client, database_url=dsn(db), google_transport="mcp")
    assert (code, err) == (0, "") and said("ok") in out


def test_the_owners_server_two_then_none_and_every_thread_withheld_fails_the_doctor(  # type: ignore[no-untyped-def]
    db, secrets_key, clock, client, monkeypatch, capsys
) -> None:
    """G6: fetched per day 2, 0, 0; the newest mail 40 h old; the listing all withheld (50)."""
    hold(db, "t-x", NOW - timedelta(hours=40))  # the 2 of the day 3 to 2 days back
    hold(db, "t-y", NOW - timedelta(hours=60))
    omitted_were(db, {"DATA_PROTECTION_POLICY": 50})
    checks(db, secrets_key, clock, mailbox(), NOW)
    code, _, err = doctor(monkeypatch, capsys, client, database_url=dsn(db), google_transport="mcp")
    assert code == 1 and withheld_lines({"DATA_PROTECTION_POLICY": 50}) == err.splitlines()


def test_the_stalled_state_carries_the_omitted_counts_above_zero(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    stalled(db, secrets_key, clock)
    assert stalled_now(db) == state(db)  # none omitted: the state as it is
    omitted_were(db, {"PROMPT_INJECTION_SUSPECTED": 140, "SPAM": 0})
    assert stalled_now(db) == (state(db) or {}) | {"omitted": {"PROMPT_INJECTION_SUSPECTED": 140}}
    assert "omitted" not in (state(db) or {})  # read live, never stored with the state
    hold(db, "t-a", NOW + 2 * HOUR)
    assert stalled_now(db) is None


def test_every_omitted_reason_has_its_approved_words_in_both_languages() -> None:
    """No placeholder ships: each reason code the doctor can name has approved EN and IT words."""
    from pisa.domain.guide import OMITTED_WORDS

    assert set(OMITTED_WORDS) == {"en", "it"}
    assert set(OMITTED_WORDS["en"]) == set(OMITTED_WORDS["it"])
    assert all(words and "TODO" not in words for lang in OMITTED_WORDS.values() for words in lang.values())


# --- a Google question waiting in the app (`approval_waiting`) ---------------------------------------------


def asks(db: psycopg.Connection, *, recheck: bool = False, at: datetime = NOW) -> None:
    """A prompt for Gmail waits unanswered in the app: Google's, or pisa's own 90-day re-check."""
    import uuid

    data = {"recheck": True} if recheck else {
        "tool": "search_threads", "arguments": {"query": "x"}, "key": "approval_choice",
        "request_state": "s-1", "title": "Allow?", "message": "", "choices": [["ALLOW_ONCE", "ALLOW_ONCE"]],
    }  # fmt: skip
    db.execute(
        "INSERT INTO google_prompts (id, product, prompt, created_at) VALUES (%s, 'gmail', %s, %s)",
        (uuid.uuid4(), psycopg.types.json.Jsonb(data), at),
    )


def answered(db: psycopg.Connection) -> None:
    db.execute("UPDATE google_prompts SET answered_at = now(), answer = 'allowed'")


def listed_at(db: psycopg.Connection, counts: dict[str, int], at: datetime) -> None:
    """A whole listing the poll stored (`google_sync.OMITTED_KEY`) at `at`."""
    db.execute(
        "INSERT INTO app_settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = "
        "EXCLUDED.value",
        (OMITTED_KEY, psycopg.types.json.Jsonb({"omitted": counts, "at": at.isoformat()})),
    )


def waiting_lines(
    lang: str = "en", omitted: dict[str, int] | None = None, tool: str | None = "search_threads"
) -> list[str]:
    said = locale.pick(guide.APPROVAL_WAITING_WORDS, lang)
    if tool:  # the doctor names the read that waits
        said = f"{said} {locale.pick(TOOL_WAITS[tool], lang)}"
    return [
        f"warning: {said}",
        *withheld_lines(omitted or {}, lang),
    ]


@pytest.mark.parametrize("lang", ["en", "it"])
@pytest.mark.parametrize("recheck", [False, True])
def test_a_google_question_waiting_is_a_stall_said_in_its_own_words(  # type: ignore[no-untyped-def]
    db, secrets_key, clock, client, monkeypatch, capsys, lang, recheck
) -> None:
    hold(db, "t-a", NOW - timedelta(hours=1))  # mail is fresh: the waiting question alone is the stall
    asks(db, recheck=recheck)
    fake = mailbox("t-a")
    checks(db, secrets_key, clock, fake, NOW)
    assert (state(db) or {}).get("cause") == "approval_waiting"
    assert fake.count(GMAIL_HOST, "search_threads") == 0  # no listing while a question waits
    assert (stalled_now(db) or {}).get("cause") == "approval_waiting"
    code, _, err = doctor(
        monkeypatch, capsys, client, database_url=dsn(db), google_transport="mcp", language=lang
    )
    assert code == 1 and err.splitlines() == waiting_lines(lang, tool=None if recheck else "search_threads")


def test_the_approved_words_for_a_waiting_question() -> None:
    assert guide.APPROVAL_WAITING_WORDS == {
        "en": "A Google question is waiting in the app: open Settings → Connections → Health and other "
        "sources → Google and answer it. Until then pisa can't read new mail.",
        "it": "Nell'app ti aspetta una domanda di Google: apri Impostazioni → Collegamenti → Salute e altre "
        "fonti → Google e rispondi. Fino ad allora pisa non può leggere la posta nuova.",
    }
    assert guide.OMITTED_WORDS["en"]["DATA_PROTECTION_POLICY"] == (
        "Gmail held these conversations back from pisa under a data-protection or access rule. If a Google "
        "question is waiting in the app, answering it lets pisa read them."
    )
    assert guide.OMITTED_WORDS["it"]["DATA_PROTECTION_POLICY"] == (
        "Gmail ha trattenuto queste conversazioni per una regola di protezione o di accesso ai dati. Se "
        "nell'app ti aspetta una domanda di Google, rispondendo pisa potrà leggerle."
    )


def test_a_waiting_question_wins_over_withheld_and_the_withheld_lines_follow(  # type: ignore[no-untyped-def]
    db, secrets_key, clock, client, monkeypatch, capsys
) -> None:
    hold(db, "t-a", NOW - timedelta(hours=1))
    omitted_were(db, {"DATA_PROTECTION_POLICY": 50})
    checks(db, secrets_key, clock, mailbox("t-a"), NOW)
    assert (state(db) or {}).get("cause") == "withheld"
    asks(db)
    assert (stalled_now(db) or {}).get("cause") == "approval_waiting"  # live, before the next check
    checks(db, secrets_key, clock, mailbox("t-a"), NOW + HOUR)
    assert (state(db) or {}).get("cause") == "approval_waiting"
    code, _, err = doctor(monkeypatch, capsys, client, database_url=dsn(db), google_transport="mcp")
    assert code == 1 and err.splitlines() == waiting_lines("en", {"DATA_PROTECTION_POLICY": 50})


def test_unheld_threads_win_over_a_waiting_question(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    stalled(db, secrets_key, clock)
    asks(db)
    assert "cause" not in (stalled_now(db) or {"cause": "none"})
    checks(db, secrets_key, clock, mailbox("t-a", "t-b"), NOW + 2 * HOUR)
    assert "cause" not in (state(db) or {"cause": "none"})


def test_a_question_waiting_reads_live_with_no_check_and_readyz_carries_no_word_of_it(  # type: ignore[no-untyped-def]
    db, test_database_url
) -> None:
    from pisa.settings import Settings

    asks(db)
    assert (stalled_now(db) or {}).get("cause") == "approval_waiting"
    plain = Settings(_env_file=None, timezone="UTC", database_url=test_database_url, google_transport="mcp")  # type: ignore[call-arg]
    response = TestClient(create_app(plain)).get("/readyz")  # contract 2.10: unauthenticated, no word of mail
    assert response.status_code == 200 and "gmail" not in response.json()


def test_a_whole_listing_with_none_omitted_and_no_question_waiting_clears_it(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    hold(db, "t-a", NOW - timedelta(hours=1))
    asks(db)
    checks(db, secrets_key, clock, mailbox("t-a"), NOW)
    answered(db)
    hold(db, "t-b", NOW + HOUR)  # stored mail alone does not clear it…
    assert (stalled_now(db) or {}).get("cause") == "approval_waiting"
    listed_at(db, {"DATA_PROTECTION_POLICY": 3}, NOW + HOUR)  # …a listing that still omits: withheld
    assert (stalled_now(db) or {}).get("cause") == "withheld"
    listed_at(db, {"DATA_PROTECTION_POLICY": 0}, NOW + 2 * HOUR)  # …a whole one with none omitted does
    assert stalled_now(db) is None
    checks(db, secrets_key, clock, mailbox("t-a", "t-b"), NOW + 3 * HOUR)
    assert state(db) is None


def test_no_listing_once_the_person_said_no_to_the_recheck(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    from pisa.services.google_prompts import STOPPED_KEY

    db.execute(
        "INSERT INTO app_settings (key, value) VALUES (%s, %s)",
        (STOPPED_KEY, psycopg.types.json.Jsonb({"gmail": NOW.isoformat()})),
    )
    fake = mailbox("t-a")
    checks(db, secrets_key, clock, fake, NOW)
    assert fake.count(GMAIL_HOST, "search_threads") == 0


@pytest.mark.parametrize(("ran_ago", "shown"), [(timedelta(days=1), True), (timedelta(days=15), False)])
def test_a_capped_catch_up_is_an_information_line_for_14_days_and_the_doctor_passes(  # type: ignore[no-untyped-def]
    db, client, monkeypatch, capsys, ran_ago: timedelta, shown: bool
) -> None:
    """It says what already happened: shown for 14 days after the catch-up, never a finding."""
    from pisa.connectors.google.gmail_mcp import THREADS_MAX
    from pisa.services.google_sync import ACCESS_CATCHUP_KEY

    done = {"from": "2026-11-30T00:00:00+00:00", "done": True, "days": 9, "windows": 5, "listed": 812,
            "short": 0, "capped": 2, "added": 600}  # fmt: skip
    done["at"] = (datetime.now(UTC) - ran_ago).isoformat()
    db.execute(
        "INSERT INTO app_settings (key, value) VALUES (%s, %s)",
        (ACCESS_CATCHUP_KEY, psycopg.types.json.Jsonb(done)),
    )
    code, out, _ = doctor(monkeypatch, capsys, client, database_url=dsn(db), google_transport="mcp")
    line = guide.CATCHUP_CAPPED_WORDS["en"].format(days=9, capped=2, windows=5, max=THREADS_MAX)
    assert code == 0
    assert (line in out.splitlines()) is shown
