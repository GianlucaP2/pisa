"""The Gmail poll over Google's MCP server lists to the end of the server's paging, however sparse its pages.

The owner's server (diagnostics D1-D8): paging is honoured, but a page holds a few threads or none beside a
`nextPageToken` (it filters after paging). `FakeMcp.sparse` serves that; `FakeMcp.ignores_paging` a server
that loops on one token. A listing ends on a page with no token (whole), on a token seen before (short,
`gmail_listing_repeat`) or at `PAGE_BUDGET` pages (short, `gmail_listing_budget`). Against the sparse and the
documented server every mail of the window is stored, the catch-up completes and the cursor moves; a short
listing holds the cursor, the catch-up marker and the reconcile's deletions. Synthetic data only, no network.
"""

from datetime import timedelta
from typing import Any

import pytest
import structlog

from pisa.connectors.google import gmail_mcp
from pisa.connectors.google.gmail_mcp import cursor_at
from pisa.domain import when
from pisa.services import google_sync
from tests.test_google_mcp import T0, message, stored
from tests.test_google_mcp_poll import Mailbox, settings

SERVERS = [
    False,
    pytest.param(True, id="sparse"),
]


@pytest.fixture(autouse=True, scope="module")
def _date_tables() -> None:
    when.build_tables()


@pytest.mark.parametrize("sparse", SERVERS)
def test_every_mail_of_the_poll_window_is_stored_and_the_cursor_moves(db, secrets_key, clock, sparse) -> None:  # type: ignore[no-untyped-def]
    box = Mailbox(db, secrets_key, clock)
    assert box.sync().error is None  # the first sync, against the documented server
    box.fake.sparse = sparse
    # 13 threads in two days: 9 sparse pages, 3 of them empty
    for n in range(3):  # just now (the day of the 4 recorded threads)
        box.fake.add_message(f"t-now{n}", message(f"m-now{n}", f"t-now{n}", epoch=T0.timestamp() + 60 + n))
    for n in range(6):  # yesterday evening, listed late
        epoch = (T0 - timedelta(hours=5 + n)).timestamp()
        box.fake.add_message(f"t-eve{n}", message(f"m-eve{n}", f"t-eve{n}", epoch=epoch))
    wanted = {f"m-now{n}" for n in range(3)} | {f"m-eve{n}" for n in range(6)}
    for _ in range(3):
        assert box.poll().error is None
    assert wanted <= set(stored(db))
    assert box.cursor() == cursor_at(clock.now)


@pytest.mark.parametrize("sparse", SERVERS)
def test_the_catch_up_completes_and_brings_back_the_week(db, secrets_key, clock, sparse) -> None:  # type: ignore[no-untyped-def]
    box = Mailbox(db, secrets_key, clock)
    box.sync()
    box.fake.sparse = sparse
    now = T0 + timedelta(days=6, hours=12)
    # the week the old poll lost: 10 threads, one or two a day (the sparse pages hold it within PAGE_BUDGET,
    # as the owner's week fit in 7 pages)
    for n in range(10):
        epoch = (now - timedelta(hours=15 * (n + 1))).timestamp()
        box.fake.add_message(f"t-lost{n}", message(f"m-lost{n}", f"t-lost{n}", epoch=epoch))
    box.at(now - timedelta(minutes=10))
    db.execute("UPDATE connector_accounts SET gmail_history_id = %s", (cursor_at(clock.now),))
    db.execute("DELETE FROM app_settings WHERE key = ANY(%s)", ([google_sync.CATCHUP_KEY],))
    for _ in range(3):
        assert box.poll().error is None
    assert {f"m-lost{n}" for n in range(10)} <= set(stored(db))
    assert settings(db).get(google_sync.CATCHUP_KEY) is not None
    assert box.cursor() == cursor_at(clock.now)


# --- a token seen before ends the listing, short; so does the page budget --------------------------------


def test_a_repeated_token_ends_the_listing_short(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    box = Mailbox(db, secrets_key, clock)
    box.sync()
    start = box.cursor()
    box.fake.ignores_paging = 8
    for n in range(10):
        box.fake.add_message(f"t-n{n}", message(f"m-n{n}", f"t-n{n}", epoch=T0.timestamp() + 60 + n))
    with structlog.testing.capture_logs() as logs:
        assert box.poll().error is None
    assert box.calls("search_threads") == 2  # the first page, and the same page again: no more
    assert box.cursor() == start  # short: the cursor waits
    repeat = [e for e in logs if e["event"] == "gmail_listing_repeat"]
    assert repeat == [{"event": "gmail_listing_repeat", "pages": 2, "listed": 8, "log_level": "info"}]
    assert "t-n" not in str(logs)  # counts only


def test_a_short_listing_never_completes_the_catch_up(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    box = Mailbox(db, secrets_key, clock)
    box.sync()
    box.fake.ignores_paging = 8
    for n in range(10):
        box.fake.add_message(f"t-n{n}", message(f"m-n{n}", f"t-n{n}", epoch=T0.timestamp() - 3600 * (n + 1)))
    db.execute("DELETE FROM app_settings WHERE key = ANY(%s)", ([google_sync.CATCHUP_KEY],))
    for _ in range(2):
        with structlog.testing.capture_logs() as logs:
            box.poll()
        assert box.calls("search_threads") == 2
        catchup = next(e for e in logs if e["event"] == "gmail_catchup")
        assert (catchup["short"], catchup["done"]) == (1, False)
    assert google_sync.CATCHUP_KEY not in settings(db)


# --- the reconcile and the first sync against a server that ignores the paging ---------------------------


def test_a_reconcile_against_a_server_that_ignores_paging_deletes_nothing(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    box = Mailbox(db, secrets_key, clock)
    box.sync()
    for n in range(10):  # held: the server's first page (2 threads) never lists them
        box.fake.add_message(f"t-h{n}", message(f"m-h{n}", f"t-h{n}", epoch=T0.timestamp() - 600 * (n + 1)))
    box.poll()
    box.poll()
    held = set(stored(db))
    box.fake.ignores_paging = 2
    box.fake.calls.clear()
    with structlog.testing.capture_logs() as logs:
        result = box.reconcile()
    assert result.error is not None  # a short listing is never the week
    assert set(stored(db)) == held  # nothing deleted
    assert box.calls("search_threads") == 2 and box.calls("get_thread") == 0
    failed = next(e for e in logs if e["event"] == "gmail_reconcile_failed")
    assert failed["cause"] == "ConnectorError" and "t-h" not in str(logs)
    failures = db.execute("SELECT gmail_failures FROM connector_accounts").fetchone()
    assert failures == (1,)  # the failure is recorded (a count)


def test_a_first_sync_against_a_server_that_ignores_paging_ends_and_the_poll_goes_on(  # type: ignore[no-untyped-def]
    db, secrets_key, clock
) -> None:
    box = Mailbox(db, secrets_key, clock)
    box.fake.ignores_paging = 8
    for n in range(12):
        box.fake.add_message(f"t-w{n}", message(f"m-w{n}", f"t-w{n}", epoch=T0.timestamp() - 3600 * (n + 1)))
    first = box.sync()
    assert first.error is None and box.calls("search_threads") == 2  # it ends: the repeated page stops it
    assert box.cursor() == cursor_at(T0)  # the point it took before listing
    assert google_sync.CATCHUP_KEY not in settings(db)  # its listing was short: the week is not in
    box.fake.add_message("t-new", message("m-new", "t-new", epoch=T0.timestamp() + 60))
    later = box.poll()
    assert later.error is None and "m-new" in stored(db)
    assert box.cursor() == cursor_at(T0)  # still short: the cursor waits


def test_the_page_budget_ends_the_listing_short_and_the_cursor_holds(
    db, secrets_key, clock, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    box = Mailbox(db, secrets_key, clock)
    box.sync()
    start = box.cursor()
    box.fake.sparse = True
    for n in range(10):  # 14 threads in two days: 10 sparse pages, more than a budget of 4
        box.fake.add_message(f"t-n{n}", message(f"m-n{n}", f"t-n{n}", epoch=T0.timestamp() + 60 + n))
    monkeypatch.setattr(gmail_mcp, "PAGE_BUDGET", 4)
    with structlog.testing.capture_logs() as logs:
        assert box.poll().error is None
    assert box.calls("search_threads") == 4 and box.cursor() == start
    budget = [e for e in logs if e["event"] == "gmail_listing_budget"]
    assert budget == [{"event": "gmail_listing_budget", "pages": 4, "listed": 6, "log_level": "info"}]
    monkeypatch.undo()
    assert box.poll().error is None and box.cursor() == cursor_at(clock.now)  # within the budget: whole
    assert {f"m-n{n}" for n in range(10)} <= set(stored(db))


def test_the_page_budget_is_twelve_pages(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    # the owner's diagnostic: a week's listing ended in 7 pages; twelve leave room, no more
    box = Mailbox(db, secrets_key, clock)
    box.sync()
    box.fake.sparse = True
    for n in range(30):  # far more sparse pages than the budget
        box.fake.add_message(f"t-b{n}", message(f"m-b{n}", f"t-b{n}", epoch=T0.timestamp() + 60 + n))
    with structlog.testing.capture_logs() as logs:
        assert box.poll().error is None
    assert box.calls("search_threads") == 12
    assert [e["pages"] for e in logs if e["event"] == "gmail_listing_budget"] == [12]


def test_a_first_sync_and_a_reconcile_against_the_sparse_server_list_to_the_end(
    db, secrets_key, clock
) -> None:  # type: ignore[no-untyped-def]
    box = Mailbox(db, secrets_key, clock)
    box.fake.sparse = True
    for n in range(12):
        box.fake.add_message(f"t-w{n}", message(f"m-w{n}", f"t-w{n}", epoch=T0.timestamp() - 3600 * (n + 1)))
    for _ in range(2):
        assert box.sync().error is None
    assert {f"m-w{n}" for n in range(12)} <= set(stored(db))
    assert box.cursor() == cursor_at(T0) and google_sync.CATCHUP_KEY in settings(db)
    box.fake.delete_thread("t-w11")
    assert box.reconcile().error is None  # the listing ended on its last page: whole
    assert "m-w11" not in stored(db) and "m-w10" in stored(db)


# --- threads the server omits from a page (security or DLP filters): counted per reason, codes only --------


def omitted(*pairs: tuple[Any, Any]) -> dict[str, Any]:
    """One page's `omittedContent` (Google's OmittedContentSummary)."""
    return {"omittedReasonCounts": [{"reason": r, "omittedCount": n} for r, n in pairs]}


def paged(db: Any, secrets_key: str, clock: Any) -> Mailbox:
    """A synced mailbox whose listing pages hold two threads each: the poll lists 3 pages."""
    box = Mailbox(db, secrets_key, clock)
    box.sync()
    for n in range(2):
        box.fake.add_message(f"t-o{n}", message(f"m-o{n}", f"t-o{n}", epoch=T0.timestamp() + 60 + n))
    box.fake.page_size["search_threads"] = 2
    return box


def test_omitted_threads_are_summed_across_the_pages_per_reason(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    box = paged(db, secrets_key, clock)
    box.fake.omitted_content = [
        omitted(("PROMPT_INJECTION_SUSPECTED", 3), ("SPAM", 1)),
        None,
        omitted(("PROMPT_INJECTION_SUSPECTED", 2), ("DATA_PROTECTION_POLICY", 4)),
    ]
    with structlog.testing.capture_logs() as logs:
        assert box.poll().error is None
    assert box.calls("search_threads") == 3 and box.cursor() == cursor_at(clock.now)  # the listing as before
    assert settings(db)[google_sync.OMITTED_KEY] == {
        "omitted": {"PROMPT_INJECTION_SUSPECTED": 5, "SPAM": 1, "DATA_PROTECTION_POLICY": 4},
        "at": clock.now.isoformat(),
    }
    said = [e for e in logs if e["event"] == "gmail_listing_omitted"]
    assert said == [{"event": "gmail_listing_omitted", "prompt_injection_suspected": 5, "spam": 1,
                     "data_protection_policy": 4, "log_level": "info"}]  # fmt: skip


def test_an_unknown_reason_counts_as_other_and_a_malformed_one_is_ignored(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    box = paged(db, secrets_key, clock)
    box.fake.omitted_content = [
        omitted(("A_REASON_GOOGLE_ADDS_LATER", 2), ("SPAM", "7"), ("SPAM", True), ("SPAM", -1), (5, 3)),
        {"omittedReasonCounts": ["SPAM", None, {"reason": "ENCRYPTED"}, {"omittedCount": 9}]},
        "omitted",
    ]
    assert box.poll().error is None
    assert box.calls("search_threads") == 3 and box.cursor() == cursor_at(clock.now)
    assert settings(db)[google_sync.OMITTED_KEY]["omitted"] == {"OTHER": 2}
    assert "A_REASON_GOOGLE_ADDS_LATER" not in str(settings(db))  # codes pisa knows, and OTHER


def test_each_whole_listing_replaces_the_omitted_counts_and_a_short_one_keeps_them(
    db, secrets_key, clock
) -> None:  # type: ignore[no-untyped-def]
    box = paged(db, secrets_key, clock)
    box.fake.omitted_content = [omitted(("SPAM", 4)), omitted(("SUSPICIOUS_SENDER", 1))]
    assert box.poll().error is None
    assert settings(db)[google_sync.OMITTED_KEY]["omitted"] == {"SPAM": 4, "SUSPICIOUS_SENDER": 1}
    box.fake.omitted_content = [omitted(("CONFIDENTIAL", 2))]
    assert box.poll().error is None
    assert settings(db)[google_sync.OMITTED_KEY] == {
        "omitted": {"CONFIDENTIAL": 2},
        "at": clock.now.isoformat(),
    }
    before = settings(db)[google_sync.OMITTED_KEY]
    box.fake.ignores_paging = 2  # short: the counts of a listing that did not end are not the listing's
    box.fake.omitted_content = [omitted(("SPAM", 9))] * 3
    assert box.poll().error is None
    assert box.cursor() != cursor_at(clock.now) and settings(db)[google_sync.OMITTED_KEY] == before
    box.fake.ignores_paging = 0
    box.fake.omitted_content = []
    assert box.poll().error is None
    assert settings(db)[google_sync.OMITTED_KEY] == {"omitted": {}, "at": clock.now.isoformat()}
