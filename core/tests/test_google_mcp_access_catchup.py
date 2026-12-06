"""The one-time catch-up once Gmail's access works again: after the first whole listing with nothing omitted
and no Google question waiting, the poll reaches back to the first withheld listing (at most 14 days), in
day windows (`newer_than:Nd older_than:Md`), each its own whole listing; a window that hits `THREADS_MAX`
is recorded (counts). It runs once. Against `tests/mcp_fake.py` (`withhold`: every thread held back under
DATA_PROTECTION_POLICY, as the owner's server did); synthetic data only, no network."""

import uuid
from datetime import timedelta
from typing import Any

import pytest
from psycopg.types.json import Jsonb

from pisa.connectors.google import gmail_mcp
from pisa.domain import when
from pisa.services import google_sync
from tests.test_google_mcp import T0, message, stored
from tests.test_google_mcp_poll import Mailbox

DAY = timedelta(days=1)


@pytest.fixture(autouse=True, scope="module")
def _date_tables() -> None:
    when.build_tables()


def record(db: Any) -> dict[str, Any] | None:
    row = db.execute(
        "SELECT value FROM app_settings WHERE key = %s", (google_sync.ACCESS_CATCHUP_KEY,)
    ).fetchone()
    return row[0] if row else None


def windows(box: Mailbox) -> list[str]:
    """The catch-up's own day windows in the polls since the calls were cleared (`older_than:`)."""
    return [
        a["query"] for _, t, a in box.fake.calls
        if t == "search_threads" and not a.get("pageToken") and "older_than:" in a["query"]
    ]  # fmt: skip


def stall(box: Mailbox, days: int, per_day: int = 1) -> set[str]:
    """Gmail withholds every thread for `days` days from T0 + 1 h (the poll keeps polling, every 3 days),
    while `per_day` mails a day arrive; returns their ids."""
    box.fake.withhold = True
    box.at(T0 + timedelta(hours=1))
    assert box.sync().error is None  # the first withheld listing
    ids = set()
    for day in range(days):
        for n in range(per_day):
            mid = f"m-s{day}-{n}"
            epoch = (T0 + day * DAY + timedelta(hours=3, minutes=n)).timestamp()
            box.fake.add_message(f"t-s{day}-{n}", message(mid, f"t-s{day}-{n}", epoch=epoch))
            ids.add(mid)
    moment = T0 + timedelta(hours=1)
    while moment + 3 * DAY < T0 + days * DAY:
        moment += 3 * DAY
        box.at(moment)
        assert box.sync().error is None
    assert not ids & set(stored(box.db))  # nothing came through
    box.at(T0 + days * DAY + timedelta(hours=2))
    box.fake.withhold = False
    return ids


def test_an_8_day_stall_is_read_whole_once_access_works(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    box = Mailbox(db, secrets_key, clock)
    assert box.sync().error is None  # the first sync
    lost = stall(box, 8)
    box.fake.calls.clear()
    assert box.sync().error is None
    assert lost <= set(stored(db))
    assert windows(box)  # in day windows
    done = record(db) or {}
    assert done.get("done") is True and done.get("capped") == 0 and done.get("days") == 10


def test_a_20_day_stall_stops_at_14_days(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    box = Mailbox(db, secrets_key, clock)
    box.sync()
    lost = stall(box, 20)
    box.fake.calls.clear()
    assert box.sync().error is None
    held = set(stored(db))
    within = {f"m-s{d}-0" for d in range(7, 20)}  # sent within the 14 days before now
    beyond = {f"m-s{d}-0" for d in range(5)}
    assert within <= held and not beyond & held and lost
    assert (record(db) or {}).get("days") == 14
    assert not any("newer_than:15d" in q or "newer_than:16d" in q for q in windows(box))


def test_a_window_that_hits_the_thread_cap_is_recorded_in_counts(db, secrets_key, clock, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(gmail_mcp, "THREADS_MAX", 3)
    box = Mailbox(db, secrets_key, clock)
    box.sync()
    stall(box, 4, per_day=4)  # 8 threads in a 2-day window: more than 3
    assert box.sync().error is None
    done = record(db) or {}
    assert done.get("done") is True and done.get("capped", 0) >= 1 and done.get("windows", 0) >= 2


def test_the_catch_up_never_runs_twice(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    box = Mailbox(db, secrets_key, clock)
    box.sync()
    stall(box, 4)
    box.sync()
    assert (record(db) or {}).get("done") is True
    box.fake.withhold = True  # a later withheld period does not re-arm it
    box.poll()
    box.fake.withhold = False
    box.poll()
    assert windows(box) == []


def test_it_does_not_start_while_a_question_waits_or_listings_still_omit(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    box = Mailbox(db, secrets_key, clock)
    box.sync()
    lost = stall(box, 4)
    box.fake.withhold = True  # still omitting
    box.fake.calls.clear()
    box.sync()
    assert windows(box) == [] and not (record(db) or {}).get("done")
    box.fake.withhold = False
    db.execute(
        "INSERT INTO google_prompts (id, product, prompt, created_at) VALUES (%s, 'gmail', %s, %s)",
        (uuid.uuid4(), Jsonb({"recheck": True}), box.clock.now),
    )  # a question waits (pisa's re-check: the reads still work)
    box.poll()
    assert windows(box) == [] and not (record(db) or {}).get("done")
    db.execute("UPDATE google_prompts SET answered_at = now(), answer = 'saved'")
    box.poll()
    assert (record(db) or {}).get("done") is True and lost <= set(stored(db))
