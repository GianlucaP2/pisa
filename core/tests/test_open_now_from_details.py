"""Google's own `currentOpeningHours.openNow` wins over the hours worked out from `regularOpeningHours`.

Text Search (Pro mask) carries no open now, so the state comes from Details. Google knows about the special
closures of today (a holiday, a private event) that the regular week does not show: Details saying closed
while the regular hours say open is closed."""

from datetime import UTC, datetime, time

from pisa.connectors.google_maps import _place
from pisa.domain.places import Period, open_state_of

NOON = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)  # a Tuesday; Rome is UTC+2: 14:00
TUESDAY_ALL_DAY = [Period(day=2, open="08:00", close="19:00")]


def details(open_now: bool | None) -> dict:
    data = {
        "id": "g1",
        "displayName": {"text": "Forno Esempio"},
        "regularOpeningHours": {
            "periods": [
                {"open": {"day": d % 7, "hour": 8, "minute": 0}, "close": {"day": d % 7, "hour": 19}}
                for d in range(1, 8)
            ]
        },
    }
    if open_now is not None:
        data["currentOpeningHours"] = {"openNow": open_now}
    return data


def test_details_closed_wins_over_regular_hours_that_say_open() -> None:
    place = _place(details(False))
    assert place.open_now is False
    assert open_state_of(place.weekly, NOON, "Europe/Rome", frozenset(), place.open_now) == (False, None)


def test_details_open_wins_over_regular_hours_that_say_closed() -> None:
    late = datetime(2026, 10, 20, 22, 0, tzinfo=UTC)
    assert open_state_of(TUESDAY_ALL_DAY, late, "Europe/Rome", frozenset(), True) == (True, None)


def test_without_google_saying_the_hours_decide_with_their_next_change() -> None:
    place = _place(details(None))
    assert place.open_now is None
    is_open, change = open_state_of(place.weekly, NOON, "Europe/Rome", frozenset(), None)
    assert is_open is True and change is not None and change.time() == time(19, 0)


def test_agreeing_keeps_the_next_change() -> None:
    is_open, change = open_state_of(TUESDAY_ALL_DAY, NOON, "Europe/Rome", frozenset(), True)
    assert is_open is True and change is not None
