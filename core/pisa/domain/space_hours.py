"""A schedule item's hours at its place: `open`, `closed` or `unknown`, worked out by code from Google's
periods (Place Details) at the item's start. Pure rules, no I/O.

Only `Period`s are hours: anything else (a model's guess, a text) makes the answer `unknown`, never a made-up
open or closed. No periods (Google doesn't know them) is `unknown` too.
"""

from collections.abc import Iterable, Sequence
from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

from pisa.domain.places import Period, open_state

ItemHours = Literal["open", "closed", "unknown"]


def item_hours(
    periods: Sequence[Period], start: datetime, tz: str, closed_dates: Iterable[date] = ()
) -> ItemHours:
    """Whether the place is open at `start` (a time with no zone is the place's local time in `tz`).
    `closed_dates`: Google's special days with no opening (a holiday): closed whatever the week says."""
    if isinstance(periods, str) or not periods or not all(isinstance(p, Period) for p in periods):
        return "unknown"
    if start.tzinfo is None:
        start = start.replace(tzinfo=ZoneInfo(tz))
    state, _ = open_state(list(periods), start, tz, frozenset(closed_dates))
    if state is None:
        return "unknown"
    return "open" if state else "closed"
