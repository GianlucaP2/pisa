"""The Gmail poll over Google's MCP server never loses mail to the server's search.

Google's reference gives `after:` a date (`after:YYYY/MM/DD`), not epoch seconds, and an index may list a
message late. The poll lists the last days with `newer_than:` (the query the first sync relies on), reads a
thread when its listing changed, and never moves its cursor past a listing it could not check whole.
"""

from datetime import timedelta
from typing import Any

import pytest

from pisa.connectors.google import gmail_mcp
from pisa.connectors.google.gmail_mcp import cursor_at
from pisa.connectors.google.mcp_budget import COSTS, DAILY_REQUESTS, READ_SHARE
from pisa.domain import when
from pisa.domain.mail import MailChanges
from pisa.services import google_sync
from pisa.services.google_sync import reconcile_gmail, sync_gmail
from tests.conftest import Clock
from tests.gateway_env import run
from tests.mcp_fake import GMAIL_HOST, FakeMcp
from tests.test_google_mcp import T0, mcp_env, message, stored

POLLS_A_DAY = 24 * 6  # every 10 minutes


@pytest.fixture(autouse=True, scope="module")
def _date_tables() -> None:
    when.build_tables()


class Mailbox:
    """A synced mailbox and its fake server: `poll(minutes)` moves the clock on and runs one sync."""

    def __init__(self, db: Any, secrets_key: str, clock: Clock, fake: FakeMcp | None = None) -> None:
        self.db, self.secrets_key, self.clock = db, secrets_key, clock
        self.fake = fake or FakeMcp()
        self.at(T0)

    def at(self, moment: Any) -> None:
        self.clock.now = moment
        self.fake.now = moment

    def sync(self) -> Any:
        async def go() -> Any:
            async with mcp_env(self.db, self.secrets_key, self.fake, self.clock) as (google, pool):
                return await sync_gmail(pool, google, now=self.clock.now)

        return run(go)

    def reconcile(self) -> Any:
        async def go() -> Any:
            async with mcp_env(self.db, self.secrets_key, self.fake, self.clock) as (google, pool):
                return await reconcile_gmail(pool, google, now=self.clock.now)

        return run(go)

    def poll(self, minutes: int = 10) -> Any:
        self.at(self.clock.now + timedelta(minutes=minutes))
        self.fake.calls.clear()
        return self.sync()

    def cursor(self) -> str | None:
        row = self.db.execute("SELECT gmail_history_id FROM connector_accounts").fetchone()
        return row[0] if row else None

    def calls(self, tool: str) -> int:
        return self.fake.count(GMAIL_HOST, tool)


def new_mail(box: Mailbox, after_minutes: int) -> None:
    """A reply in a thread pisa holds and a thread pisa has never seen, `after_minutes` past T0."""
    epoch = T0.timestamp() + after_minutes * 60
    box.fake.add_message("t-1", message("m-reply", "t-1", epoch=epoch, text="Grazie, ricevuto."))
    box.fake.add_message("t-9", message("m-fresh", "t-9", epoch=epoch + 1, text="Brand new."))


def test_a_server_whose_search_takes_no_epoch_after_still_brings_new_mail(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    box = Mailbox(db, secrets_key, clock)
    box.fake.search_after = "nothing"  # `after:<epoch>` is not Google's documented form: it matches nothing
    assert box.sync().changed == 4  # the first sync (`newer_than:7d`)
    new_mail(box, 5)
    result = box.poll()
    assert result.error is None and result.changed == 2
    assert {"m-reply", "m-fresh"} <= set(stored(db))


def test_a_server_whose_search_ignores_after_brings_new_mail_once(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    box = Mailbox(db, secrets_key, clock)
    box.fake.search_after = "ignored"
    box.sync()
    new_mail(box, 5)
    assert box.poll().changed == 2
    again = box.poll()
    assert again.changed == 0 and box.calls("get_thread") == 0  # read once, not on every poll


def test_a_search_index_that_lags_half_an_hour_loses_no_mail(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    box = Mailbox(db, secrets_key, clock)
    box.sync()
    box.fake.search_lag = 30 * 60  # a message is listed 30 minutes after its time
    new_mail(box, 5)
    assert [box.poll().changed for _ in range(3)] == [0, 0, 0]  # T0+10, +20, +30: not listed yet
    assert box.poll().changed == 2  # T0+40: listed, and read
    assert {"m-reply", "m-fresh"} <= set(stored(db))


def test_the_cursor_waits_when_the_listing_could_not_be_checked_whole(  # type: ignore[no-untyped-def]
    db, secrets_key, clock, monkeypatch
) -> None:
    box = Mailbox(db, secrets_key, clock)
    box.sync()
    start = box.cursor()
    assert start == cursor_at(T0)
    # a listing longer than the poll pages through: the threads past it are unchecked
    monkeypatch.setattr(gmail_mcp, "PAGE_BUDGET", 1)
    box.fake.page_size["search_threads"] = 2
    new_mail(box, 5)
    box.poll()
    assert box.cursor() == start
    monkeypatch.undo()
    box.fake.page_size["search_threads"] = 50
    box.poll()
    checked = box.cursor()
    assert checked == cursor_at(clock.now) and {"m-reply", "m-fresh"} <= set(stored(db))
    # a read that fails: the sync's error, and nothing moves; the next poll reads it
    box.fake.add_message("t-10", message("m-late", "t-10", epoch=clock.now.timestamp() + 60))
    box.fake.lost_answer = {"get_thread"}
    failed = box.poll()
    assert failed.error is not None and box.cursor() == checked and "m-late" not in stored(db)
    done = box.poll()
    assert done.error is None and done.changed == 1 and "m-late" in stored(db)
    assert box.cursor() == cursor_at(clock.now)


def test_a_thread_whose_listing_did_not_change_is_not_read_again(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    box = Mailbox(db, secrets_key, clock)
    # a draft is listed in its thread and never stored: its id alone must not make every poll read the thread
    box.fake.add_message("t-4", message("m-draft", "t-4", epoch=T0.timestamp() - 60, labelIds=["DRAFT"]))
    box.sync()
    box.poll()
    assert box.poll().changed == 0 and box.calls("get_thread") == 0
    box.fake.add_message("t-4", message("m-later", "t-4", epoch=clock.now.timestamp() + 60))
    assert box.poll().changed == 1  # the thread's listing changed: it is read
    assert box.calls("get_thread") == 2  # the poll's read, and the thread's completion (`sync_threads`)


def test_a_listing_of_ids_only_still_brings_a_new_thread(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    box = Mailbox(db, secrets_key, clock)
    box.fake.listing_view = "THREAD_VIEW_IDS_ONLY"
    box.sync()
    box.poll()  # the first poll with no fingerprints reads the listed threads once
    new_mail(box, 25)
    assert box.poll().changed >= 1 and "m-fresh" in stored(db)
    assert box.poll().changed == 0 and box.calls("get_thread") == 0


def test_a_cursor_days_old_lists_back_to_it(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    box = Mailbox(db, secrets_key, clock)
    box.sync()
    box.at(T0 + timedelta(days=3, hours=1))
    box.fake.calls.clear()
    box.sync()
    query = next(a["query"] for _, t, a in box.fake.calls if t == "search_threads")
    assert query == "newer_than:5d -in:trash -in:drafts -in:chats"  # the 3 days since, and a day each side


def test_a_steady_poll_is_one_search_page_and_no_read_and_the_day_fits(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    box = Mailbox(db, secrets_key, clock)
    for n in range(40):  # a busy box: 40 threads in the last two days
        box.fake.add_message(f"t-b{n}", message(f"m-b{n}", f"t-b{n}", epoch=T0.timestamp() - n * 3600))
    for _ in range(4):
        box.sync()  # the first sync, over its rounds
    box.poll()  # the first poll records what it listed
    assert box.poll().changed == 0
    query = next(a["query"] for _, t, a in box.fake.calls if t == "search_threads")
    assert query == "newer_than:2d -in:trash -in:drafts -in:chats"
    assert box.calls("search_threads") == 1 and box.calls("get_thread") == 0
    poll_cost = sum(COSTS.get(t, 1) for _, t, _ in box.fake.calls)
    # the day: 144 polls of up to two listing pages (100 threads in two days), the daily reconcile (its
    # listing of the week and its label reads), and room left for the reads of new mail
    box.fake.calls.clear()
    box.reconcile()
    reconcile_cost = sum(COSTS.get(t, 1) for _, t, _ in box.fake.calls)
    day = POLLS_A_DAY * 2 * poll_cost + gmail_mcp.PAGE_BUDGET * COSTS["search_threads"] + reconcile_cost
    assert poll_cost == COSTS["search_threads"]
    assert day + 500 <= DAILY_REQUESTS * READ_SHARE  # 500 thread reads of new mail a day still fit


# --- the one catch-up after the upgrade ----------------------------------------------------------------


def settings(db: Any) -> dict[str, Any]:
    return {k: v for k, v in db.execute("SELECT key, value FROM app_settings").fetchall()}


def queries(box: Mailbox) -> list[str]:
    return [a["query"] for _, t, a in box.fake.calls if t == "search_threads"]


def test_the_first_poll_after_the_upgrade_brings_back_the_week_the_old_poll_lost(  # type: ignore[no-untyped-def]
    db, secrets_key, clock
) -> None:
    box = Mailbox(db, secrets_key, clock)
    box.sync()  # the first sync, under the old poll
    assert settings(db).get(google_sync.CATCHUP_KEY) is not None  # a first sync covers the week itself
    # the old poll ran for six days and stored nothing: 70 threads, a few a day, never seen
    for n in range(70):
        epoch = T0.timestamp() + 3600 + n * 6 * 3600
        box.fake.add_message(f"t-lost{n}", message(f"m-lost{n}", f"t-lost{n}", epoch=epoch))
    box.fake.add_message("t-1", message("m-lost-reply", "t-1", epoch=T0.timestamp() + 7200))
    now = T0 + timedelta(days=6, hours=12)
    box.at(now - timedelta(minutes=10))
    db.execute("UPDATE connector_accounts SET gmail_history_id = %s", (cursor_at(clock.now),))
    db.execute("DELETE FROM app_settings WHERE key = ANY(%s)", ([google_sync.CATCHUP_KEY],))
    held = set(stored(db))
    first = box.poll()
    assert queries(box)[0] == "newer_than:7d -in:trash -in:drafts -in:chats"
    assert first.error is None and google_sync.CATCHUP_KEY not in settings(db)  # 71 threads: 60 this poll
    box.poll()
    lost = {f"m-lost{n}" for n in range(70)} | {"m-lost-reply"}
    assert set(stored(db)) == held | lost
    assert settings(db)[google_sync.CATCHUP_KEY] is not None
    box.poll()
    assert queries(box)[0] == "newer_than:2d -in:trash -in:drafts -in:chats"  # done: never again
    assert box.calls("get_thread") == 0


class RestLike:
    """A MailSource that is not the MCP one (as REST's GmailSource): its own history, no listing."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    async def changes_since(self, history_point: str, known: frozenset[str] = frozenset()) -> MailChanges:
        self.asked.append(history_point)
        return MailChanges(history_id="900200")


def test_over_rest_there_is_no_catch_up_and_no_listing_state(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    source = RestLike()

    async def go() -> Any:
        async with mcp_env(db, secrets_key, FakeMcp(), clock) as (_, pool):
            return await google_sync._gmail_round(pool, source, "900150", "owner@example.org")  # type: ignore[arg-type]

    assert run(go) == 0
    assert source.asked == ["900150"]
    assert {google_sync.CATCHUP_KEY, google_sync.LISTING_KEY}.isdisjoint(settings(db))


# --- the reconcile never takes a cut listing for the week ------------------------------------------------


def held_elsewhere(db: Any) -> None:
    db.execute(
        "INSERT INTO email_messages (id, thread_id, sent_at, body) VALUES ('m-held', 't-elsewhere', %s, 'x')",
        (T0,),
    )


def test_a_reconcile_whose_listing_fills_300_threads_with_more_left_deletes_nothing(  # type: ignore[no-untyped-def]
    db, secrets_key, clock
) -> None:
    box = Mailbox(db, secrets_key, clock)
    for n in range(297):  # with the 4 recorded threads: 301
        box.fake.add_message(f"t-r{n}", message(f"m-r{n}", f"t-r{n}", epoch=T0.timestamp() - 60 - n))
    held_elsewhere(db)
    result = box.reconcile()
    assert result.error is not None
    assert "m-held" in stored(db)


def test_a_reconcile_whose_listing_is_exactly_300_threads_is_whole(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    box = Mailbox(db, secrets_key, clock)
    for n in range(296):  # with the 4 recorded threads: 300, and no page left
        box.fake.add_message(f"t-r{n}", message(f"m-r{n}", f"t-r{n}", epoch=T0.timestamp() - 60 - n))
    held_elsewhere(db)
    result = box.reconcile()
    assert result.error is None
    assert "m-held" not in stored(db)  # its thread is not in the whole listing: deleted, as before


def test_listing_the_ids_beyond_the_store_fetches_no_thread_and_stores_nothing(
    db, secrets_key, clock
) -> None:  # type: ignore[no-untyped-def]
    """The preview before the user's yes (GDPR Art. 5(1)(c), 7): the provider's list call alone names the
    mail past the 7-day store; no thread is read and no row is written."""
    box = Mailbox(db, secrets_key, clock)
    box.fake.threads.clear()
    day = 86400.0
    box.fake.add_message("t-old1", message("m-old1", "t-old1", epoch=T0.timestamp() - 10 * day))
    box.fake.add_message("t-old2", message("m-old2", "t-old2", epoch=T0.timestamp() - 12 * day))
    box.fake.add_message("t-near", message("m-near", "t-near", epoch=T0.timestamp() - 2 * day))
    box.fake.add_message("t-far", message("m-far", "t-far", epoch=T0.timestamp() - 20 * day))
    before = db.execute("SELECT count(*) FROM email_messages").fetchone()

    async def go() -> list[str]:
        async with mcp_env(db, secrets_key, box.fake, clock) as (google, pool):
            return await google_sync.list_window_ids(pool, google, 14)

    assert sorted(run(go)) == ["t-old1", "t-old2"]  # past the store, inside 14 days
    assert box.calls("get_thread") == 0 and box.calls("search_threads") >= 1
    assert db.execute("SELECT count(*) FROM email_messages").fetchone() == before
