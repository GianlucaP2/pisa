"""The re-fetch seam: how evidence whose stored copy has expired comes back from its source.

A `Refetcher` fetches one item's bytes again from where it came (a mail by its thread or message id, a record
by its id). No real source is built here. `RefetchBudget` is what a caller goes through: it applies the
profile's policy (`open_matter`: only while a matter the item supports is open; `on_request`: only for an item
the owner asked about) and a daily quota (one unit per attempt, as one `get_thread` costs one of the
provider's daily requests; the day is the user's, cut at midnight in their zone by `overdue.day_end` like
every other daily job), and never runs on a timer: it acts only when called. Outcome codes, in the order
they are tried: `policy_forbids`, `quota_exhausted`, `source_gone`, `refetched`.
"""

from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from typing import Protocol

from pisa.perception.retention import Profile, RefetchPolicy
from pisa.perception.store.overdue import day_end

OUTCOMES = ("policy_forbids", "quota_exhausted", "source_gone", "refetched")


@dataclass(frozen=True)
class ObservationRef:
    """Where an observation's item can be fetched again: its id and the source's own names for it."""

    observation_id: str
    channel: str
    source: str
    subject: str
    thread: str | None = None


class Refetcher(Protocol):
    def fetch(self, observation_ref: ObservationRef) -> bytes | None:
        """The item's bytes as the source has them now, or None when the source no longer has the item or
        the fetch failed. Never raises for either."""
        ...


def may_refetch(policy: RefetchPolicy | None, *, matter_open: bool, owner_asked: bool) -> bool:
    """Whether the policy permits a re-fetch now. None (a profile that never re-fetches): never."""
    if policy == "open_matter":
        return matter_open
    if policy == "on_request":
        return owner_asked
    return False


@dataclass(frozen=True)
class Refetched:
    outcome: str  # one of `OUTCOMES`
    data: bytes | None = None  # only with `refetched`


@dataclass
class RefetchBudget:
    """A refetcher behind the profile's policy and a quota per day of the user's, in their zone `zone`."""

    refetcher: Refetcher
    policy: RefetchPolicy | None
    quota_per_day: int
    zone: tzinfo
    _day: datetime | None = field(default=None, init=False)  # the end of the user's day spent on
    _used: int = field(default=0, init=False)

    def used(self, now: datetime) -> int:
        """Units spent on `now`'s day (the user's)."""
        return self._used if self._day == self._day_of(now) else 0

    def fetch(self, ref: ObservationRef, *, now: datetime, matter_open: bool, owner_asked: bool) -> Refetched:
        if not may_refetch(self.policy, matter_open=matter_open, owner_asked=owner_asked):
            return Refetched("policy_forbids")
        day = self._day_of(now)
        if self._day != day:
            self._day, self._used = day, 0
        if self._used >= self.quota_per_day:
            return Refetched("quota_exhausted")
        self._used += 1  # an attempt costs its unit whether or not the source still has the item
        data = self.refetcher.fetch(ref)
        if data is None:
            return Refetched("source_gone")
        return Refetched("refetched", data)

    def _day_of(self, now: datetime) -> datetime:
        if now.tzinfo is None:
            raise ValueError("naive_datetime")
        return day_end(now, self.zone)


def budget_for(profile: Profile, refetcher: Refetcher, zone: tzinfo) -> RefetchBudget:
    """The budget a profile gives in the user's zone `zone`: its policy and its daily quota (a profile that
    never re-fetches: none)."""
    return RefetchBudget(refetcher, profile.refetch, profile.refetch_quota_per_day, zone)
