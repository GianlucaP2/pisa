"""Google's saved approvals are per tool (0055): each of the two Gmail reads has its own row, expiry, 90-day
re-check and pause, so one tool's ask or end never touches another's. And a pass that meets Google's question
keeps its progress: with "allow once" answers the sync still moves forward, one thread an answer. The card and
the doctor name the read that waits. Against `tests/mcp_fake.py`: no network."""

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from pisa.connectors.google import oauth
from pisa.connectors.google.gmail_mcp import McpGmailSource
from pisa.db import migrate as runner
from pisa.db.migrate import load_migrations, migrate
from pisa.domain import erase as erase_rules
from pisa.domain.errors import PisaError
from pisa.infra import locks
from pisa.services import erase, google_sync
from pisa.services import google_prompts as gp
from pisa.services.google_sync import sync_gmail
from tests.gateway_env import run
from tests.mcp_fake import FakeMcp
from tests.test_google_mcp import T0, mcp_env, message

BOTH = {"search_threads", "get_thread"}
THREADS = {"t-1", "t-2", "t-3", "t-4"}


async def _signer(target: str) -> None:
    return None


def at(db: psycopg.Connection, secrets_key: str, fake: FakeMcp, clock: Any, now: datetime, step: Any) -> Any:
    async def go() -> Any:
        clock.now = now
        async with mcp_env(db, secrets_key, fake, clock) as (google, pool):
            return await step(google, pool)

    return run(go)


async def _answer(google: Any, choice: str) -> dict[str, Any]:
    (prompt,) = await google.prompts.pending()
    return await google.prompts.answer(prompt["id"], choice, signed=_signer)


def notice_count(db: psycopg.Connection) -> int:
    return db.execute("SELECT count(*) FROM notifications").fetchone()[0]  # type: ignore[index]


def rows(db: psycopg.Connection) -> dict[str, tuple[Any, ...]]:
    """tool → (granted_at, expires_at, paused_at) of the Gmail rows."""
    found = db.execute(
        "SELECT tool, granted_at, expires_at, paused_at FROM google_saved_approvals WHERE product = 'gmail'"
    ).fetchall()
    return {r[0]: r[1:] for r in found}


def saved(db: psycopg.Connection, tool: str, granted: datetime) -> None:
    db.execute(
        "INSERT INTO google_saved_approvals (product, tool, granted_at, expires_at) "
        "VALUES ('gmail', %s, %s, %s)",
        (tool, granted, granted + timedelta(days=90)),
    )


def test_two_saved_tools_side_by_side_each_with_its_own_dates(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    fake.reads_ask = set(BOTH)

    async def first(google: Any, pool: Any) -> None:
        await sync_gmail(pool, google, now=T0)
        await _answer(google, "saved")

    async def second(google: Any, pool: Any) -> Any:
        await sync_gmail(pool, google, now=T0 + timedelta(days=1))
        await _answer(google, "saved")
        return await sync_gmail(pool, google, now=T0 + timedelta(days=1, minutes=5))

    at(db, secrets_key, fake, clock, T0, first)
    result = at(db, secrets_key, fake, clock, T0 + timedelta(days=1), second)
    assert result.error is None
    found = rows(db)
    assert set(found) == BOTH
    assert found["search_threads"] == (T0, T0 + timedelta(days=90), None)
    later = T0 + timedelta(days=1)
    assert found["get_thread"] == (later, later + timedelta(days=90), None)


def test_one_tool_s_ask_pauses_it_alone_while_the_other_runs(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    fake.reads_ask = {"get_thread"}
    saved(db, "search_threads", T0)

    async def go(google: Any, pool: Any) -> Any:
        return await sync_gmail(pool, google, now=T0)

    assert at(db, secrets_key, fake, clock, T0, go).error
    assert fake.count("gmailmcp.googleapis.com", "search_threads") == 1  # the saved search still ran
    found = rows(db)
    assert found["search_threads"] == (T0, T0 + timedelta(days=90), None)  # untouched
    assert found["get_thread"] == (None, None, T0)


def test_a_tool_s_end_ends_it_alone_and_each_is_rechecked_on_its_own_date(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    old, new = T0 - timedelta(days=84), T0 - timedelta(days=30)
    saved(db, "search_threads", old)
    saved(db, "get_thread", new)

    async def tick(google: Any, _: Any) -> Any:
        sent = await google.prompts.tick()
        return sent, await google.prompts.pending(), await google.prompts.reads_stopped("gmail")

    sent, (card,), stopped = at(db, secrets_key, fake, clock, T0, tick)
    assert sent == 1 and not stopped  # only the search's day 90 is near
    assert gp.TOOL_WAITS["search_threads"]["it"] in card["message"]
    ended = old + timedelta(days=91)
    sent, _, stopped = at(db, secrets_key, fake, clock, ended, tick)
    assert not stopped and sent == 0  # get_thread is still honoured: nothing paused, nothing told
    assert notice_count(db) == 0
    assert db.execute("SELECT status, message FROM connector_accounts").fetchone() == ("connected", None)
    found = rows(db)
    assert found["search_threads"] == (None, None, None)
    assert found["get_thread"] == (new, new + timedelta(days=90), None)


def test_the_recheck_renews_only_its_own_tool(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    old, new = T0 - timedelta(days=84), T0 - timedelta(days=30)
    saved(db, "get_thread", old)
    saved(db, "search_threads", new)

    async def go(google: Any, _: Any) -> None:
        await google.prompts.tick()
        await _answer(google, "saved")

    at(db, secrets_key, fake, clock, T0, go)
    found = rows(db)
    assert found["get_thread"] == (T0, T0 + timedelta(days=90), None)
    assert found["search_threads"] == (new, new + timedelta(days=90), None)


def test_no_to_one_recheck_stops_the_reads_and_drops_the_other_s(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    saved(db, "search_threads", T0 - timedelta(days=85))
    saved(db, "get_thread", T0 - timedelta(days=84))

    async def go(google: Any, _: Any) -> Any:
        assert await google.prompts.tick() == 2
        first = (await google.prompts.pending())[0]
        await google.prompts.answer(first["id"], "no")
        return await google.prompts.pending(), await google.prompts.reads_stopped("gmail")

    waiting, stopped = at(db, secrets_key, fake, clock, T0, go)
    assert waiting == [] and stopped
    assert all(r[0] is None and r[1] is None for r in rows(db).values())


# --- a pass that asked keeps its progress ----------------------------------------------------------------


def _once_until_through(db, secrets_key, clock, fake: FakeMcp) -> tuple[list[str], int]:  # type: ignore[no-untyped-def]
    """Sync, and answer "once" to each of Google's questions, until a round goes through: the threads asked
    for, in order, and the rounds it took."""

    async def go(google: Any, pool: Any) -> tuple[list[str], int]:
        asked: list[str] = []
        for round_ in range(1, 12):
            result = await sync_gmail(pool, google, now=T0 + timedelta(minutes=round_))
            if result.error is None:
                return asked, round_
            async with pool.connection() as conn:
                row = await (
                    await conn.execute(
                        "SELECT prompt -> 'arguments' ->> 'threadId' FROM google_prompts "
                        "WHERE answered_at IS NULL"
                    )
                ).fetchone()
            asked.append(row[0])
            await _answer(google, "once")
        raise AssertionError(f"never through: asked {asked}")

    return at(db, secrets_key, fake, clock, T0, go)


def stored_threads(db: psycopg.Connection) -> set[str]:
    return {r[0] for r in db.execute("SELECT DISTINCT thread_id FROM email_messages").fetchall()}


def test_once_answers_move_the_first_sync_forward_thread_by_thread(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    fake.reads_ask = {"get_thread"}
    asked, _ = _once_until_through(db, secrets_key, clock, fake)
    assert sorted(asked) == sorted(THREADS)  # each thread asked once, never the same again
    assert stored_threads(db) == THREADS


@pytest.mark.parametrize("view", [None, "THREAD_VIEW_IDS_ONLY"])
def test_once_answers_move_the_poll_forward_thread_by_thread(db, secrets_key, clock, view) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()

    async def first(google: Any, pool: Any) -> None:
        assert (await sync_gmail(pool, google, now=T0)).error is None

    at(db, secrets_key, fake, clock, T0, first)
    db.execute("DELETE FROM email_messages")
    db.execute("DELETE FROM app_settings WHERE key = 'gmail_mcp_listing'")
    fake.listing_view = view
    fake.reads_ask = {"get_thread"}
    asked, rounds = _once_until_through(db, secrets_key, clock, fake)
    assert asked == ["t-4", "t-3", "t-2", "t-1"] and rounds == 5  # each once, newest first, then through
    assert stored_threads(db) == THREADS


def test_threads_read_before_one_that_asked_are_kept(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    class OneAsks(FakeMcp):
        def _asks(self, name: str, arguments: dict[str, Any]) -> Any:
            if name == "get_thread" and arguments.get("threadId") != "t-1":
                return None
            return super()._asks(name, arguments)

    fake = OneAsks()
    fake.reads_ask = {"get_thread"}
    asked, rounds = _once_until_through(db, secrets_key, clock, fake)
    assert asked == ["t-1"] and rounds == 2
    reads = [a["threadId"] for _, tool, a in fake.calls if tool == "get_thread"]
    assert all(reads.count(t) == 1 for t in THREADS - {"t-1"})  # kept: not read again
    assert stored_threads(db) == THREADS


def test_an_answer_of_no_keeps_the_thread_waiting(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    fake.reads_ask = {"get_thread"}

    async def go(google: Any, pool: Any) -> Any:
        await sync_gmail(pool, google, now=T0)
        await _answer(google, "no")
        await sync_gmail(pool, google, now=T0 + timedelta(minutes=2))
        return await google.prompts.pending()

    assert len(at(db, secrets_key, fake, clock, T0, go)) == 1
    assert stored_threads(db) == set()


def test_after_a_disconnect_the_first_sync_reads_every_thread_again(
    db, secrets_key, clock, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    async def revoked(*_: Any) -> bool:
        return True

    monkeypatch.setattr(oauth, "revoke", revoked)
    fake = AsksOnTheSecondRead()
    fake.reads_ask = {"get_thread"}

    async def go(google: Any, pool: Any) -> None:
        for minute in (0, 2, 4):  # the first sync, then polls that mark the listing seen
            await sync_gmail(pool, google, now=T0 + timedelta(minutes=minute))
        fake.add_message("t-a", message("t-a-new", "t-a", epoch=T0.timestamp()))
        fake.armed, fake.calls = True, []
        await sync_gmail(pool, google, now=T0 + timedelta(minutes=6))  # asks at the touched read
        assert setting_keys(db) == PASS_KEYS
        await google.disconnect()
        assert setting_keys(db) == set()
        fake.armed = False

    at(db, secrets_key, fake, clock, T0, go)
    assert stored_threads(db) == set()

    async def again(google: Any, pool: Any) -> None:  # `mcp_env` connects the account anew
        await sync_gmail(pool, google, now=T0 + timedelta(minutes=10))

    at(db, secrets_key, fake, clock, T0 + timedelta(minutes=10), again)
    assert stored_threads(db) == THREADS | {"t-a"}


class AsksOnTheSecondRead(FakeMcp):
    """Google lets a thread's first `get_thread` through and asks at its next one: the pass's read of the
    threads its new mail touched (`sync_threads`)."""

    armed = False

    def _asks(self, name: str, arguments: dict[str, Any]) -> Any:
        if not self.armed or name != "get_thread":
            return None
        read = [a for _, tool, a in self.calls if tool == name and a == arguments]
        return super()._asks(name, arguments) if len(read) > 1 else None


def test_a_question_at_the_touched_threads_read_shows_its_card_and_once_moves_on(
    db, secrets_key, clock
) -> None:  # type: ignore[no-untyped-def]
    fake = AsksOnTheSecondRead()
    fake.reads_ask = {"get_thread"}

    async def first(google: Any, pool: Any) -> None:
        assert (await sync_gmail(pool, google, now=T0)).error is None

    at(db, secrets_key, fake, clock, T0, first)
    old = datetime(2026, 9, 1, 9, tzinfo=T0.tzinfo).timestamp()  # before any poll's window
    for thread in ("t-a", "t-b"):
        fake.add_message(thread, message(f"{thread}-old", thread, epoch=old))
        fake.add_message(thread, message(f"{thread}-new", thread, epoch=T0.timestamp()))
    fake.armed, fake.calls = True, []
    asked, rounds = _once_until_through(db, secrets_key, clock, fake)
    assert sorted(asked) == ["t-a", "t-b"] and rounds == 3  # each asked once, then through
    held = dict(db.execute("SELECT id, intake_status FROM email_messages").fetchall())
    assert {held["t-a-old"], held["t-b-old"]} == {"skipped"}  # the rest of each thread, as context


def test_the_touched_threads_question_is_a_card_naming_the_read(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = AsksOnTheSecondRead()
    fake.reads_ask = {"get_thread"}

    async def go(google: Any, pool: Any) -> Any:
        await sync_gmail(pool, google, now=T0)
        fake.add_message("t-a", message("t-a-new", "t-a", epoch=T0.timestamp()))
        fake.armed, fake.calls = True, []
        result = await sync_gmail(pool, google, now=T0 + timedelta(minutes=2))
        return result.error, await google.prompts.pending()

    error, cards = at(db, secrets_key, fake, clock, T0, go)
    assert error and len(cards) == 1
    assert cards[0]["message"].startswith(gp.TOOL_WAITS["get_thread"]["it"])


# --- the answered read against a disconnect, a running pass and a "no" --------------------------------------

PASS_KEYS = {"gmail_mcp_listing", "gmail_mcp_asked", "gmail_threads_due"}


def setting_keys(db: psycopg.Connection) -> set[str]:
    found = db.execute("SELECT key FROM app_settings WHERE key = ANY(%s)", (list(PASS_KEYS),)).fetchall()
    return {r[0] for r in found}


def setting(db: psycopg.Connection, key: str) -> Any:
    row = db.execute("SELECT value FROM app_settings WHERE key = %s", (key,)).fetchone()
    return row[0] if row else None


def kept_mail(db: psycopg.Connection) -> tuple[int, int]:
    return (
        db.execute("SELECT count(*) FROM email_messages").fetchone()[0],  # type: ignore[index]
        db.execute("SELECT count(*) FROM source_item WHERE source = 'mail'").fetchone()[0],  # type: ignore[index]
    )


def _while_parsing(monkeypatch: pytest.MonkeyPatch, meanwhile: Callable[[], Awaitable[None]]) -> None:
    parse = McpGmailSource.answered_thread

    async def parsed(self: McpGmailSource, thread_id: str, body: dict[str, Any]) -> Any:
        found = await parse(self, thread_id, body)
        await meanwhile()
        return found

    monkeypatch.setattr(McpGmailSource, "answered_thread", parsed)


def test_a_disconnect_while_the_answered_thread_is_parsed_leaves_nothing(
    db, secrets_key, clock, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    async def revoked(*_: Any) -> bool:
        return True

    monkeypatch.setattr(oauth, "revoke", revoked)
    fake = FakeMcp()
    fake.reads_ask = {"get_thread"}

    async def go(google: Any, pool: Any) -> None:
        await sync_gmail(pool, google, now=T0)
        running: list[asyncio.Task[None]] = []

        async def disconnect() -> None:
            running.append(asyncio.create_task(google.disconnect()))
            await asyncio.wait(running, timeout=1)  # done unless the keep holds it off

        _while_parsing(monkeypatch, disconnect)
        await _answer(google, "once")
        await running[0]

    at(db, secrets_key, fake, clock, T0, go)
    assert kept_mail(db) == (0, 0)
    assert setting_keys(db) == set()


def test_gmail_switched_off_while_the_answered_thread_is_parsed_keeps_nothing(
    db, secrets_key, clock, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    fake.reads_ask = {"get_thread"}

    async def switch_off() -> None:
        db.execute(
            "INSERT INTO connectors (id, family, provider, enabled) "
            "VALUES ('google', 'mail', 'google', false) ON CONFLICT (id) DO UPDATE SET enabled = false"
        )

    async def go(google: Any, pool: Any) -> None:
        await sync_gmail(pool, google, now=T0)
        _while_parsing(monkeypatch, switch_off)
        await _answer(google, "once")

    at(db, secrets_key, fake, clock, T0, go)
    assert kept_mail(db) == (0, 0)


def test_an_answer_during_a_running_pass_loses_no_update(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    fake.reads_ask = {"get_thread"}
    account = "owner@example.org"

    def put(key: str, value: dict[str, Any]) -> None:
        db.execute(
            "INSERT INTO app_settings (key, value) VALUES (%s, %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (key, Jsonb({"account": account} | value)),
        )

    async def go(google: Any, pool: Any) -> None:
        await sync_gmail(pool, google, now=T0)  # asks for t-4
        async with locks.held(pool, locks.GMAIL_SYNC, wait=True):  # a pass is running
            listing = setting(db, "gmail_mcp_listing") or {"threads": {}}
            asked = setting(db, "gmail_mcp_asked")
            answering = asyncio.create_task(_answer(google, "once"))
            await asyncio.wait([answering], timeout=1)
            # the pass writes what it made of its own, older, reads
            put("gmail_mcp_listing", {"threads": listing["threads"] | {"t-9": "mark-9"}})
            put("gmail_threads_due", {"threads": ["t-4", "t-9"]})
            note = {"mark": None, "cut": None, "context": True}
            put("gmail_mcp_asked", {"threads": asked["threads"] | {"t-9": note}})
        await answering

    at(db, secrets_key, fake, clock, T0, go)
    assert stored_threads(db) == {"t-4"}
    assert {"t-4", "t-9"} <= set(setting(db, "gmail_mcp_listing")["threads"])
    assert setting(db, "gmail_threads_due")["threads"] == ["t-9"]
    assert set(setting(db, "gmail_mcp_asked")["threads"]) == {"t-9"}


def _no_to_the_recheck(db, secrets_key, clock, choice: str) -> tuple[FakeMcp, Any]:  # type: ignore[no-untyped-def]
    """A Google card for a read waits; the person then says no to pisa's re-check, and answers the card."""
    fake = FakeMcp()
    fake.reads_ask = {"get_thread"}
    saved(db, "search_threads", T0 - timedelta(days=84))

    async def go(google: Any, pool: Any) -> Any:
        await sync_gmail(pool, google, now=T0)
        (card,) = await google.prompts.pending()
        await google.prompts.tick()
        recheck = next(p for p in await google.prompts.pending() if p["id"] != card["id"])
        await google.prompts.answer(recheck["id"], "no")
        assert await google.prompts.pending() == []
        fake.calls = []
        try:
            return await google.prompts.answer(card["id"], choice, signed=_signer)  # type: ignore[arg-type]
        except PisaError as exc:
            return exc.code

    return fake, at(db, secrets_key, fake, clock, T0, go)


@pytest.mark.parametrize("choice", ["once", "saved"])
def test_after_no_an_older_google_card_reads_and_saves_nothing(db, secrets_key, clock, choice) -> None:  # type: ignore[no-untyped-def]
    fake, outcome = _no_to_the_recheck(db, secrets_key, clock, choice)
    assert outcome == "approval_decided"
    assert not fake.answers and not fake.calls
    assert kept_mail(db) == (0, 0)
    assert all(granted is None for granted, _, _ in rows(db).values())


@pytest.mark.parametrize("choice", ["once", "saved"])
def test_a_card_left_waiting_while_reads_are_stopped_is_not_relayed(db, secrets_key, clock, choice) -> None:  # type: ignore[no-untyped-def]
    """A pass under way at the "no" can still leave a card: it relays nothing either."""
    fake = FakeMcp()
    fake.reads_ask = {"get_thread"}

    async def go(google: Any, pool: Any) -> Any:
        await sync_gmail(pool, google, now=T0)
        db.execute(
            "INSERT INTO app_settings (key, value) VALUES ('google_reads_stopped', %s)",
            (Jsonb({"gmail": T0.isoformat()}),),
        )
        fake.calls = []
        return await _answer(google, choice)

    outcome = at(db, secrets_key, fake, clock, T0, go)
    assert outcome["status"] == "declined"
    assert not fake.answers and not fake.calls
    assert kept_mail(db) == (0, 0) and "get_thread" not in {t for t in rows(db) if rows(db)[t][0]}


# --- a tool's end, and the notice -------------------------------------------------------------------------


def _ticks(db, secrets_key, clock, *times: datetime) -> tuple[int, str]:  # type: ignore[no-untyped-def]
    """The pause notices sent and the connector's state after a tick at each time."""
    fake = FakeMcp()

    async def go(google: Any, _: Any) -> None:
        for now in times:
            clock.now = now
            await google.prompts.tick()

    at(db, secrets_key, fake, clock, times[0], go)
    told = db.execute(
        "SELECT count(*) FROM notifications WHERE text = %s",
        (gp.NOTICE_PAUSED["it-IT"].format(name="Gmail"),),
    ).fetchone()
    status = db.execute("SELECT status FROM connector_accounts").fetchone()
    return told[0], status[0]  # type: ignore[index]


def test_one_tool_s_end_while_the_other_is_good_pauses_nothing(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    saved(db, "search_threads", T0 - timedelta(days=91))
    saved(db, "get_thread", T0 - timedelta(days=30))
    assert _ticks(db, secrets_key, clock, T0) == (0, "connected")
    assert rows(db)["search_threads"] == (None, None, None)


@pytest.mark.parametrize("apart", [0, 5])
def test_two_tools_ending_tell_one_notice(db, secrets_key, clock, apart) -> None:  # type: ignore[no-untyped-def]
    saved(db, "search_threads", T0 - timedelta(days=91 + apart))
    saved(db, "get_thread", T0 - timedelta(days=91))
    times = [T0 - timedelta(days=apart)] if apart else []
    assert _ticks(db, secrets_key, clock, *times, T0) == (1, "error")


def test_an_end_after_a_question_s_pause_tells_no_second_notice(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    fake.reads_ask = {"get_thread"}
    saved(db, "search_threads", T0 - timedelta(days=89))

    async def go(google: Any, pool: Any) -> None:
        await sync_gmail(pool, google, now=T0)
        clock.now = T0 + timedelta(days=2)
        await google.prompts.tick()

    at(db, secrets_key, fake, clock, T0, go)
    told = db.execute(
        "SELECT count(*) FROM notifications WHERE text = %s",
        (gp.NOTICE_PAUSED["it-IT"].format(name="Gmail"),),
    ).fetchone()
    assert told == (1,)


# --- the touched threads left unread ----------------------------------------------------------------------


def test_threads_past_the_cap_are_read_by_the_next_passes(db, secrets_key, clock, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()

    async def first(google: Any, pool: Any) -> None:
        await sync_gmail(pool, google, now=T0)

    at(db, secrets_key, fake, clock, T0, first)
    old = datetime(2026, 9, 1, 9, tzinfo=T0.tzinfo).timestamp()
    new = {f"t-{c}" for c in "abcde"}
    for thread in sorted(new):
        fake.add_message(thread, message(f"{thread}-old", thread, epoch=old))
        fake.add_message(thread, message(f"{thread}-new", thread, epoch=T0.timestamp()))
    monkeypatch.setattr(google_sync, "THREADS_PER_SYNC", 2)

    async def go(google: Any, pool: Any) -> list[int]:
        left = []
        for minute in (2, 4, 6):
            assert (await sync_gmail(pool, google, now=T0 + timedelta(minutes=minute))).error is None
            left.append(len((setting(db, "gmail_threads_due") or {}).get("threads", [])))
        return left

    assert at(db, secrets_key, fake, clock, T0, go) == [3, 1, 0]
    assert {f"{t}-old" for t in new} <= {r[0] for r in db.execute("SELECT id FROM email_messages")}


def test_a_thread_that_failed_to_read_stays_due(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    class FailsOnce(AsksOnTheSecondRead):
        """The second read of a thread fails once."""

        failed = False

        def _asks(self, name: str, arguments: dict[str, Any]) -> Any:
            read = [a for _, tool, a in self.calls if tool == name and a == arguments]
            if self.armed and name == "get_thread" and len(read) > 1 and not self.failed:
                self.failed = True
                return {"error": {"code": -32603, "message": "Internal error"}}
            return None

    fake = FailsOnce()

    async def go(google: Any, pool: Any) -> list[list[str]]:
        await sync_gmail(pool, google, now=T0)
        fake.add_message("t-a", message("t-a-new", "t-a", epoch=T0.timestamp()))
        fake.armed, fake.calls = True, []
        left = []
        for minute in (2, 4):
            await sync_gmail(pool, google, now=T0 + timedelta(minutes=minute))
            left.append((setting(db, "gmail_threads_due") or {}).get("threads", []))
        return left

    assert at(db, secrets_key, fake, clock, T0, go) == [["t-a"], []]


def test_threads_that_keep_failing_do_not_starve_a_fresh_one(db, secrets_key, clock, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    class TwoAlwaysFail(FakeMcp):
        """`t-x` and `t-y` are listed and read once; every later read of them fails."""

        def _asks(self, name: str, arguments: dict[str, Any]) -> Any:
            read = [a for _, tool, a in self.calls if tool == name and a == arguments]
            if name == "get_thread" and arguments.get("threadId") in ("t-x", "t-y") and len(read) > 1:
                return {"error": {"code": -32603, "message": "Internal error"}}
            return None

    fake = TwoAlwaysFail()
    old = datetime(2026, 9, 1, 9, tzinfo=T0.tzinfo).timestamp()  # before any poll's window

    def add(thread: str, sent: float) -> None:
        fake.add_message(thread, message(f"{thread}-old", thread, epoch=old))
        fake.add_message(thread, message(f"{thread}-new", thread, epoch=sent))

    async def first(google: Any, pool: Any) -> None:
        await sync_gmail(pool, google, now=T0)

    at(db, secrets_key, fake, clock, T0, first)
    monkeypatch.setattr(google_sync, "THREADS_PER_SYNC", 2)

    async def go(google: Any, pool: Any) -> None:
        add("t-x", T0.timestamp())
        add("t-y", T0.timestamp())
        await sync_gmail(pool, google, now=T0 + timedelta(minutes=2))  # both fail: they stay due
        add("t-f", T0.timestamp() - 3600)  # older than the two that fail
        await sync_gmail(pool, google, now=T0 + timedelta(minutes=4))

    at(db, secrets_key, fake, clock, T0, go)
    held = {r[0] for r in db.execute("SELECT id FROM email_messages").fetchall()}
    assert "t-f-old" in held  # the fresh thread was read at the next pass
    assert sorted(setting(db, "gmail_threads_due")["threads"]) == ["t-x", "t-y"]


# --- erase ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("before", [date(2026, 1, 1), date(2026, 10, 21)])
def test_a_mail_erase_takes_the_asked_and_due_keys_and_keeps_the_listing(db, app_settings, before) -> None:  # type: ignore[no-untyped-def]
    for key in PASS_KEYS:
        db.execute(
            "INSERT INTO app_settings (key, value) VALUES (%s, %s)",
            (key, Jsonb({"account": "owner@example.org", "threads": {}})),
        )
    db.execute("INSERT INTO app_settings (key, value) VALUES ('keep_me', '1')")

    async def go() -> Any:
        async with await psycopg.AsyncConnection.connect(app_settings.database_url, autocommit=True) as conn:
            seen, _ = await erase.count(conn, "mail", before, app_settings.timezone, T0)
            gone, _ = await erase.delete(conn, "mail", before, app_settings.timezone, T0)
            return seen["app_settings"], gone["app_settings"]

    assert run(go) == (2, 2)
    assert setting_keys(db) == {"gmail_mcp_listing"}
    assert setting(db, "keep_me") == 1


def test_mail_erased_with_google_connected_stays_erased_at_the_next_poll(
    db, secrets_key, clock, app_settings
) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    fake.threads = {}
    for name in ("a", "b", "c"):
        fake.add_message(f"t-{name}", message(f"m-{name}", f"t-{name}", epoch=T0.timestamp() - 3600))

    async def sync(google: Any, pool: Any) -> None:
        for minute in (0, 2):  # the first sync, then a poll: the listing is marked seen
            await sync_gmail(pool, google, now=T0 + timedelta(minutes=minute))

    at(db, secrets_key, fake, clock, T0, sync)
    erased = {r[0] for r in db.execute("SELECT id FROM email_messages").fetchall()}
    assert erased == {"m-a", "m-b", "m-c"}

    async def wipe() -> None:
        async with await psycopg.AsyncConnection.connect(app_settings.database_url, autocommit=True) as conn:
            now = T0 + timedelta(minutes=3)
            await erase.delete(conn, "mail", date(2026, 10, 21), app_settings.timezone, now)

    run(wipe)
    assert kept_mail(db)[0] == 0  # (`source_item` is stamped with the real clock, past this test's dates)

    async def poll(google: Any, pool: Any) -> None:
        assert (await sync_gmail(pool, google, now=T0 + timedelta(minutes=10))).error is None

    at(db, secrets_key, fake, clock, T0 + timedelta(minutes=10), poll)
    back = erased & {r[0] for r in db.execute("SELECT id FROM email_messages").fetchall()}
    assert back == set()


# --- the erase floor: mail older than a finished mail erase is never copied back ---------------------------

ERASED_BEFORE = date(2026, 10, 10)
CUTOFF = datetime(2026, 10, 9, 22, tzinfo=T0.tzinfo)  # its first instant in Rome
OLD_EPOCH = datetime(2026, 9, 1, 9, tzinfo=T0.tzinfo).timestamp()


def _erase_mail(app_settings: Any, before: date, at_: datetime) -> None:
    async def wipe() -> None:
        async with await psycopg.AsyncConnection.connect(app_settings.database_url, autocommit=True) as conn:
            await erase.delete(conn, "mail", before, app_settings.timezone, at_)

    run(wipe)


def stored_ids(db: psycopg.Connection) -> set[str]:
    return {r[0] for r in db.execute("SELECT id FROM email_messages").fetchall()}


def _old_threads(db, secrets_key, clock, app_settings, fake: FakeMcp, *names: str) -> None:  # type: ignore[no-untyped-def]
    """Each thread synced whole (an old message and a recent one), then the mail before the date erased."""
    fake.threads = {}
    for name in names:
        fake.add_message(name, message(f"{name}-old", name, epoch=OLD_EPOCH))
        fake.add_message(name, message(f"{name}-mid", name, epoch=T0.timestamp() - 3600))

    async def first(google: Any, pool: Any) -> None:
        for minute in (0, 2):
            assert (await sync_gmail(pool, google, now=T0 + timedelta(minutes=minute))).error is None

    at(db, secrets_key, fake, clock, T0, first)
    assert stored_ids(db) == {f"{n}-{age}" for n in names for age in ("old", "mid")}
    _erase_mail(app_settings, ERASED_BEFORE, T0 + timedelta(minutes=3))
    assert stored_ids(db) == {f"{n}-mid" for n in names}


def test_a_reply_in_an_old_thread_brings_back_nothing_erased(db, secrets_key, clock, app_settings) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    _old_threads(db, secrets_key, clock, app_settings, fake, "t-a")
    # never erased (pisa never held it): sent at the cutoff itself
    fake.add_message("t-a", message("t-a-edge", "t-a", epoch=CUTOFF.timestamp()))
    fake.add_message("t-a", message("t-a-new", "t-a", epoch=T0.timestamp() + 300))

    async def poll(google: Any, pool: Any) -> None:
        assert (await sync_gmail(pool, google, now=T0 + timedelta(minutes=10))).error is None

    at(db, secrets_key, fake, clock, T0 + timedelta(minutes=10), poll)
    assert stored_ids(db) == {"t-a-mid", "t-a-edge", "t-a-new"}


class AsksForB(FakeMcp):
    """Google asks before each `get_thread` of t-b, and lets the others through."""

    armed = False

    def _asks(self, name: str, arguments: dict[str, Any]) -> Any:
        if not self.armed or name != "get_thread" or arguments.get("threadId") != "t-b":
            return None
        return super()._asks(name, arguments)


def _stopped_at_b(db, secrets_key, clock, app_settings) -> AsksForB:  # type: ignore[no-untyped-def]
    """A poll after the erase that read t-a, then stopped at Google's question for t-b."""
    fake = AsksForB()
    fake.reads_ask = {"get_thread"}
    _old_threads(db, secrets_key, clock, app_settings, fake, "t-a", "t-b")
    fake.add_message("t-b", message("t-b-new", "t-b", epoch=T0.timestamp() + 240))
    fake.add_message("t-a", message("t-a-new", "t-a", epoch=T0.timestamp() + 300))
    fake.armed = True

    async def poll(google: Any, pool: Any) -> None:
        assert (await sync_gmail(pool, google, now=T0 + timedelta(minutes=10))).error

    at(db, secrets_key, fake, clock, T0 + timedelta(minutes=10), poll)
    return fake


def test_a_pass_stopped_at_a_question_keeps_nothing_erased(db, secrets_key, clock, app_settings) -> None:  # type: ignore[no-untyped-def]
    _stopped_at_b(db, secrets_key, clock, app_settings)
    assert stored_ids(db) == {"t-a-mid", "t-a-new", "t-b-mid"}


def test_an_answered_thread_brings_back_nothing_erased(db, secrets_key, clock, app_settings) -> None:  # type: ignore[no-untyped-def]
    fake = _stopped_at_b(db, secrets_key, clock, app_settings)

    async def once(google: Any, _: Any) -> None:
        await _answer(google, "once")

    at(db, secrets_key, fake, clock, T0 + timedelta(minutes=12), once)
    assert "t-b-new" in stored_ids(db) and "t-b-old" not in stored_ids(db)


def test_after_erase_all_the_first_sync_brings_back_nothing_and_ends(
    db, secrets_key, clock, app_settings
) -> None:  # type: ignore[no-untyped-def]
    """Connected, erased up to now before the first poll: the window's mail stays out, and the first sync
    (more erased mail than one round reads) still reaches its end."""
    fake = FakeMcp()
    fake.threads = {}
    count = google_sync.FIRST_SYNC_BATCH + 5
    for i in range(count):
        fake.add_message(f"t-{i}", message(f"m-{i}", f"t-{i}", epoch=T0.timestamp() - 3600 - i * 60))

    async def nothing(google: Any, _: Any) -> None:  # connects the account
        return None

    at(db, secrets_key, fake, clock, T0, nothing)
    _erase_mail(app_settings, date(2026, 10, 21), T0 + timedelta(minutes=1))
    fake.add_message("t-new", message("m-new", "t-new", epoch=T0.timestamp() + 120))

    async def rounds(google: Any, pool: Any) -> None:
        for minute in (10, 12, 14):
            assert (await sync_gmail(pool, google, now=T0 + timedelta(minutes=minute))).error is None

    at(db, secrets_key, fake, clock, T0 + timedelta(minutes=10), rounds)
    assert stored_ids(db) == {"m-new"}
    row = db.execute("SELECT gmail_history_id FROM connector_accounts").fetchone()
    assert row is not None and row[0] is not None
    assert "gmail_first_sync" not in setting_keys(db)


# --- the floor's own day: a message with a date and no time -------------------------------------------------

TOMORROW = date(2026, 10, 21)  # from T0: "erase everything"


class DateOnly(FakeMcp):
    """A message marked `_date_only` comes with its date alone: no time and no `internalDate`."""

    def documented_message(self, message: dict[str, Any], form: str) -> dict[str, Any]:
        found = super().documented_message(message, form)
        if message.get("_date_only"):
            found["date"] = message["date"]
            found.pop("internalDate", None)
        return found


def _dated(mid: str, thread: str, day: str = "2026-10-20") -> dict[str, Any]:
    return message(mid, thread, day=day, epoch=T0.timestamp() - 3600, _date_only=True)


def _sync_at(db, secrets_key, clock, fake: FakeMcp, minute: int) -> None:  # type: ignore[no-untyped-def]
    async def go(google: Any, pool: Any) -> None:
        assert (await sync_gmail(pool, google, now=T0 + timedelta(minutes=minute))).error is None

    at(db, secrets_key, fake, clock, T0 + timedelta(minutes=minute), go)


def _dated_thread_erased(db, secrets_key, clock, app_settings) -> DateOnly:  # type: ignore[no-untyped-def]
    """A thread of one date-only message of today, synced, then everything erased, this afternoon."""
    fake = DateOnly()
    fake.threads = {}
    fake.add_message("t-a", _dated("t-a-gone", "t-a"))
    _sync_at(db, secrets_key, clock, fake, 0)
    assert stored_ids(db) == {"t-a-gone"}
    _erase_mail(app_settings, TOMORROW, T0 + timedelta(minutes=1))
    assert stored_ids(db) == set()
    return fake


def test_after_erase_all_a_date_only_reply_of_that_day_syncs(db, secrets_key, clock, app_settings) -> None:  # type: ignore[no-untyped-def]
    fake = _dated_thread_erased(db, secrets_key, clock, app_settings)
    fake.add_message("t-a", _dated("t-a-new", "t-a"))
    _sync_at(db, secrets_key, clock, fake, 10)
    assert "t-a-new" in stored_ids(db)


def test_after_erase_all_an_erased_date_only_message_of_that_day_stays_out(
    db, secrets_key, clock, app_settings
) -> None:  # type: ignore[no-untyped-def]
    fake = _dated_thread_erased(db, secrets_key, clock, app_settings)
    fake.add_message("t-a", _dated("t-a-new", "t-a"))
    _sync_at(db, secrets_key, clock, fake, 10)
    assert "t-a-gone" not in stored_ids(db)


def test_after_erase_all_a_timed_message_before_the_instant_stays_out(
    db, secrets_key, clock, app_settings
) -> None:  # type: ignore[no-untyped-def]
    fake = _dated_thread_erased(db, secrets_key, clock, app_settings)
    fake.add_message("t-a", message("t-a-early", "t-a", epoch=T0.timestamp() - 7200))
    fake.add_message("t-a", message("t-a-late", "t-a", epoch=T0.timestamp() + 300))
    _sync_at(db, secrets_key, clock, fake, 10)
    assert stored_ids(db) == {"t-a-late"}


def test_the_floor_s_day_ids_grow_within_a_day_and_go_with_it(db, secrets_key, clock, app_settings) -> None:  # type: ignore[no-untyped-def]
    fake = _dated_thread_erased(db, secrets_key, clock, app_settings)
    fake.add_message("t-b", _dated("t-b-gone", "t-b"))
    _sync_at(db, secrets_key, clock, fake, 10)
    assert stored_ids(db) == {"t-b-gone"}
    _erase_mail(app_settings, TOMORROW, T0 + timedelta(minutes=11))  # the same day again
    floor = setting(db, "mail_erase_floor")
    assert floor["day"] == "2026-10-20" and floor["day_ids"] == ["t-a-gone", "t-b-gone"]
    _erase_mail(app_settings, date(2026, 10, 22), T0 + timedelta(days=1))  # everything, the next day
    floor = setting(db, "mail_erase_floor")
    assert floor["day"] == "2026-10-21" and floor["day_ids"] == []
    assert "mail_erase_floor_day" not in setting_keys(db)


def test_a_floor_with_no_day_ids_keeps_its_day_s_date_only_mail_out_after_another_erase(
    db, secrets_key, clock, app_settings
) -> None:  # type: ignore[no-untyped-def]
    """A backfilled floor inside today, then everything erased again today: what the first erase took isn't
    known, so no date-only message of today comes back."""
    fake = _dated_thread_erased(db, secrets_key, clock, app_settings)
    db.execute("UPDATE app_settings SET value = value - 'day' - 'day_ids' WHERE key = 'mail_erase_floor'")
    _erase_mail(app_settings, TOMORROW, T0 + timedelta(minutes=2))
    fake.add_message("t-a", message("t-a-late", "t-a", epoch=T0.timestamp() + 300))
    _sync_at(db, secrets_key, clock, fake, 10)
    assert stored_ids(db) == {"t-a-late"}


# --- the card names the read that waits ------------------------------------------------------------------


@pytest.mark.parametrize("tool", sorted(BOTH))
def test_the_card_names_the_read_that_waits(db, secrets_key, clock, tool) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    fake.reads_ask = {tool}

    async def go(google: Any, pool: Any) -> Any:
        await sync_gmail(pool, google, now=T0)
        return await google.prompts.pending()

    (card,) = at(db, secrets_key, fake, clock, T0, go)
    assert card["message"].startswith(gp.TOOL_WAITS[tool]["it"] + "\n\n")
    assert card["message"].endswith("your Gmail.")  # Google's words follow


# --- 0055 on the one-row shape ---------------------------------------------------------------------------


@pytest.fixture
def own_url(test_database_url: str) -> Iterator[str]:
    parsed = urlparse(test_database_url)
    name = parsed.path.lstrip("/") + "_savedtools"
    admin = urlunparse(parsed._replace(path="/postgres"))
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = urlunparse(parsed._replace(path=f"/{name}"))
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
    yield url
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def test_0055_keeps_each_row_s_tool_and_dates_and_names_the_waiting_recheck(
    own_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    every = load_migrations()
    with monkeypatch.context() as m:
        m.setattr(runner, "load_migrations", lambda: [f for f in every if f.version <= 54])
        migrate(own_url)
    expires = T0 + timedelta(days=90)
    with psycopg.connect(own_url, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO google_saved_approvals (product, granted_at, expires_at, reminded_at, tool) "
            "VALUES ('gmail', %s, %s, %s, 'search_threads')",
            (T0, expires, T0),
        )
        conn.execute("INSERT INTO google_saved_approvals (product, paused_at) VALUES ('calendar', %s)", (T0,))
        conn.execute(
            "INSERT INTO google_prompts (id, product, prompt, created_at) "
            "VALUES (gen_random_uuid(), 'gmail', '{\"recheck\": true}', %s)",
            (T0,),
        )
    assert migrate(own_url)[0] == "0055_saved_approvals_per_tool.sql"
    with psycopg.connect(own_url, autocommit=True) as conn:
        kept = conn.execute(
            "SELECT product, tool, granted_at, expires_at, reminded_at, paused_at "
            "FROM google_saved_approvals ORDER BY product"
        ).fetchall()
        assert kept == [
            ("calendar", "", None, None, None, T0),
            ("gmail", "search_threads", T0, expires, T0, None),
        ]
        assert conn.execute("SELECT prompt ->> 'tool' FROM google_prompts").fetchone() == ("search_threads",)
        conn.execute("INSERT INTO google_saved_approvals (product, tool) VALUES ('gmail', 'get_thread')")
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute("INSERT INTO google_saved_approvals (product, tool) VALUES ('gmail', 'get_thread')")


# --- 0056: mail erases finished before the floor existed set it -------------------------------------------


def test_0056_sets_the_floor_from_the_finished_mail_erases(
    own_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    every = load_migrations()
    with monkeypatch.context() as m:
        m.setattr(runner, "load_migrations", lambda: [f for f in every if f.version <= 55])
        migrate(own_url)
    zone = "Europe/Rome"
    mail_jobs = [(date(2026, 8, 1), T0 - timedelta(days=30)), (date(2026, 10, 21), T0)]  # a day, everything
    others = [("mail", "failed", date(2026, 12, 1), T0 + timedelta(days=40)),
              ("messages", "done", date(2026, 12, 1), T0 + timedelta(days=40))]  # fmt: skip
    add = (
        "INSERT INTO erase_jobs (id, family, before, tz, state, created_at) "
        "VALUES (gen_random_uuid(), %s, %s, %s, %s, %s)"
    )
    with psycopg.connect(own_url, autocommit=True) as conn:
        for before, asked in mail_jobs:
            conn.execute(add, ("mail", before, zone, "done", asked))
        for family, state, before, asked in others:
            conn.execute(add, (family, before, zone, state, asked))
    assert migrate(own_url)[0] == "0056_mail_erase_floor.sql"

    part = next(p for p in erase_rules.FAMILIES["mail"] if p.table == "email_messages")
    newest = max(erase_rules.at(part, before, zone, asked) for before, asked in mail_jobs)  # type: ignore[type-var]

    def floor(conn: psycopg.Connection) -> datetime:
        row = conn.execute("SELECT value FROM app_settings WHERE key = 'mail_erase_floor'").fetchone()
        assert row is not None
        return datetime.fromisoformat(row[0]["at"])

    script = next(f for f in load_migrations() if f.version == 56).sql
    with psycopg.connect(own_url, autocommit=True) as conn:
        assert floor(conn) == newest
        later = (newest + timedelta(days=1)).isoformat()  # type: ignore[operator]
        keep = "UPDATE app_settings SET value = %s WHERE key = 'mail_erase_floor'"
        conn.execute(keep, (Jsonb({"at": later}),))
        conn.execute(script)  # type: ignore[arg-type]
        assert floor(conn) == datetime.fromisoformat(later)  # a newer floor is kept
