"""A schedule item's hours: `open | closed | unknown` from Google's periods at the item's time, by code. No
periods give `unknown`; a model's hours are never taken. The periods come from Place Details (Enterprise)
for the place chosen: a search brings none. A fake transport: no network."""

import asyncio
from datetime import UTC, date, datetime

import httpx

from pisa.connectors.google_maps import GoogleMaps
from pisa.domain.places import Period
from pisa.domain.space_hours import item_hours
from pisa.ports.places import Usage
from tests.places_fake import FakePlaces

TZ = "Europe/Rome"
# Monday to Friday 12:00-15:00 and 19:00-23:30; Saturday 19:00-01:00; closed on Sunday.
WEEK = [
    *(Period(d, "12:00", "15:00") for d in range(1, 6)),
    *(Period(d, "19:00", "23:30") for d in range(1, 6)),
    Period(6, "19:00", "01:00"),
]
MONDAY_LUNCH = datetime(2026, 10, 19, 11, 0, tzinfo=UTC)  # 13:00 in Rome
MONDAY_MORNING = datetime(2026, 10, 19, 8, 0, tzinfo=UTC)  # 10:00 in Rome
SUNDAY_NIGHT = datetime(2026, 10, 25, 23, 30, tzinfo=UTC)  # Saturday's 01:00 close is long gone: Monday 00:30


def test_google_periods_at_the_items_time_give_open_or_closed() -> None:
    assert item_hours(WEEK, MONDAY_LUNCH, TZ) == "open"
    assert item_hours(WEEK, MONDAY_MORNING, TZ) == "closed"
    assert item_hours(WEEK, SUNDAY_NIGHT, TZ) == "closed"
    saturday_late = datetime(2026, 10, 24, 22, 30, tzinfo=UTC)  # Sunday 00:30 in Rome: Saturday's evening
    assert item_hours(WEEK, saturday_late, TZ) == "open"


def test_a_time_with_no_zone_is_the_places_own_local_time() -> None:
    assert item_hours(WEEK, datetime(2026, 10, 19, 13, 0), TZ) == "open"
    assert item_hours(WEEK, datetime(2026, 10, 19, 10, 0), TZ) == "closed"


def test_a_dated_period_wins_over_the_week() -> None:
    special = [*WEEK, Period(1, "18:00", "20:00", date(2026, 10, 19))]  # that Monday: only the evening
    assert item_hours(special, MONDAY_LUNCH, TZ) == "closed"


def test_a_closed_date_is_closed() -> None:
    assert item_hours(WEEK, MONDAY_LUNCH, TZ, closed_dates=(date(2026, 10, 19),)) == "closed"
    assert item_hours(WEEK, MONDAY_LUNCH, TZ, closed_dates=(date(2026, 10, 20),)) == "open"  # another day


def test_no_hours_are_unknown() -> None:
    assert item_hours([], MONDAY_LUNCH, TZ) == "unknown"


def test_a_model_that_proposes_hours_never_fills_an_item() -> None:
    proposed = [{"day": 1, "open": "00:00", "close": "23:59"}]  # what a model might write
    assert item_hours(proposed, MONDAY_LUNCH, TZ) == "unknown"  # type: ignore[arg-type]
    assert item_hours("open all day", MONDAY_LUNCH, TZ) == "unknown"  # type: ignore[arg-type]
    assert item_hours([*WEEK, "Monday 9-23"], MONDAY_MORNING, TZ) == "unknown"  # type: ignore[list-item]


async def _no_meter(usage: Usage, ok: bool) -> None:
    del usage, ok


def test_the_periods_come_from_details_and_never_from_search() -> None:
    fake = FakePlaces()
    google = GoogleMaps(httpx.AsyncClient(transport=httpx.MockTransport(fake)), "test-server-key", _no_meter)

    async def both() -> tuple[list[Period], list[Period]]:
        [found] = await google.search("Trattoria da Mario", near=None, open_now=False, limit=1, lang="it")
        details = await google.details(found.provider_id, reviews=False, lang="it")
        return [*found.weekly, *found.current], [*details.weekly, *details.current]

    from_search, from_details = asyncio.run(both())
    assert from_search == []  # the Pro search mask asks no hours
    assert item_hours(from_search, MONDAY_LUNCH, TZ) == "unknown"
    assert from_details and item_hours(from_details, MONDAY_LUNCH, TZ) in ("open", "closed")
    search_mask, details_mask = (r.headers["x-goog-fieldmask"] for _, r in fake.requests)
    assert "OpeningHours" not in search_mask and "regularOpeningHours" in details_mask
