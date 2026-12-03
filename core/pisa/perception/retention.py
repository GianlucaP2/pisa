"""The retention service's one profile setting, and the decision it drives: for one stored row and a time,
whether its content is kept, expired or purged.

**The profile** is the one setting (`PISA_PERCEPTION_PROFILE`, read by `current_profile` and nowhere else):

- `full`, the baseline: the classes of `catalog/retention.toml` and nothing more.
- `knowledge`: no raw copy outlives `raw_cap_days` after its source arrived (except the classes in
  `raw_cap_keeps`); a pointer to the source is kept only while it is attached to an open matter or an
  owner-confirmed fact; the evidence comes back only by a permitted re-fetch; facts are kept.
- `google-addendum`: on its channel (`google_api`) only, every unconfirmed row is gone `days` after its source
  arrived, counted from the date the addendum takes effect; owner-confirmed graph rows are kept; a pointer is
  kept as under `knowledge`. Every other channel follows `full`. This is the only place a 30-day cap tied to
  one channel exists.

**Kept under every profile:** work accounts disabled (a `work` row is purged), the disconnect purge, and the
`google_api` history backfill bounds (off under `full`). A re-fetch policy (`open_matter | on_request`) and a
daily quota exist only on the profiles that re-fetch; nothing re-fetches on a timer.

**Fates.** `kept`: the content is there. `expired`: the content is nulled and the row, its selectors and
hashes stay (spec 3.4: expiry is not erasure). `purged`: the row itself goes. A class may keep one layer as
another class does (`as_class`): a voice note's audio is `audio_short`, its transcript and the quotes of it
are the owner's statement, kept as `owner_statement` keeps its derived layer. Every decision carries one code
from `CODES`. Nothing here runs an expiry: the job that applies these decisions is later work.
"""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Literal, cast, get_args

from pisa.catalog.models import AsClass, InDays, MatterLife, OwnerSetting, Retention, UntilErased
from pisa.settings import get_perception_settings

ProfileName = Literal["full", "knowledge", "google-addendum"]
RefetchPolicy = Literal["open_matter", "on_request"]
Layer = Literal[
    "raw", "derived", "graph", "pointer"
]  # blobs and bodies; quotes etc.; graph rows; the source id
Fate = Literal["kept", "expired", "purged"]

PROFILES: tuple[str, ...] = get_args(ProfileName)
REFETCH_POLICIES: tuple[str, ...] = get_args(RefetchPolicy)

# Every decision code, in the order `decide` tries the rules.
CODES = (
    "account_class_disabled",  # purged: a work row while work accounts are disabled
    "disconnected",  # purged: the account is disconnected (the disconnect purge)
    "kept_as_note",  # kept: a confirmed fact the disconnect purge keeps as a plain note (an option)
    "owner_confirmed",  # kept: an owner-confirmed graph row, re-sourced to the owner's act
    "addendum_cap",  # purged (graph) or expired (content): the addendum's days after the source are over
    "facts_kept",  # kept: a graph row; graph rows go only by erasure or the addendum
    "pointer_kept",  # kept: the pointer to the source, under a profile that keeps the observation row
    "pointer_attached",  # kept: the pointer is attached to an open matter or an owner-confirmed fact
    "pointer_detached",  # expired: the pointer is attached to neither
    "class_unknown",  # expired: the row names no class of the catalog (fail closed on its content)
    "until_reached",  # expired: the observation's own `retention.until` has passed
    "raw_cap",  # expired: the profile's cap on raw copies is over
    "period_over",  # expired: the class's period is over
    "matter_open",  # kept: the class keeps it while a matter it supports is open
    "until_erased",  # kept: the class keeps it until it is erased
    "owner_setting",  # kept here: the owner's own message-retention setting decides, outside this function
    "within_period",  # kept: inside the class's period
)


@dataclass(frozen=True)
class Addendum:
    """The Google Workspace addendum's per-item limit, on one channel."""

    channel: str = "google_api"
    days: int = 30
    effective: datetime = datetime(2027, 2, 1, tzinfo=UTC)  # the limit applies from this date on
    confirmed_as_notes: bool = False  # disconnect: confirmed facts stay as plain notes (default: deleted)


@dataclass(frozen=True)
class Profile:
    name: ProfileName
    raw_cap_days: int | None = None  # raw copies older than this since their source arrived are gone
    raw_cap_keeps: frozenset[str] = frozenset()  # classes the raw cap does not touch
    pointer_attached_only: bool = False  # a pointer lives only while attached to an open matter or a fact
    refetch: RefetchPolicy | None = None  # None: this profile never re-fetches
    refetch_quota_per_day: int = 0  # re-fetches a day (one `get_thread` each)
    addendum: Addendum | None = None
    # Kept options, the same under every profile.
    work_accounts: bool = False  # work accounts stay disabled until the user confirms the employer's consent
    disconnect_purge: bool = True
    backfill_bounded: bool = False  # the google_api history backfill is bounded and task-driven


# A target: a tenth of Google's 5,000 requests a day per product, the rest left for the sync itself.
REFETCH_QUOTA_PER_DAY = 500
RAW_CAP_DAYS = 30
RAW_CAP_KEEPS = frozenset({"owner_statement", "owner_confirmed"})

_PROFILES: dict[str, Profile] = {
    "full": Profile("full"),
    "knowledge": Profile(
        "knowledge",
        raw_cap_days=RAW_CAP_DAYS,
        raw_cap_keeps=RAW_CAP_KEEPS,
        pointer_attached_only=True,
        refetch="open_matter",
        refetch_quota_per_day=REFETCH_QUOTA_PER_DAY,
        backfill_bounded=True,
    ),
    "google-addendum": Profile(
        "google-addendum",
        pointer_attached_only=True,
        refetch="open_matter",
        refetch_quota_per_day=REFETCH_QUOTA_PER_DAY,
        addendum=Addendum(),
        backfill_bounded=True,
    ),
}


def profile(name: str, *, refetch: str | None = None) -> Profile:
    """The named profile; `refetch` overrides its re-fetch policy (a parameter of the profiles that have one).
    Raises `ValueError` (message: a code) for an unknown name or policy, or a policy on `full`."""
    base = _PROFILES.get(name)
    if base is None:
        raise ValueError("profile_unknown")
    if refetch is None:
        return base
    if refetch not in REFETCH_POLICIES:
        raise ValueError("refetch_policy_unknown")
    if base.refetch is None:
        raise ValueError("profile_never_refetches")
    return replace(base, refetch=cast(RefetchPolicy, refetch))


def current_profile() -> Profile:
    """The profile the setting names. The only reader of the setting."""
    return profile(get_perception_settings().perception_profile)


@dataclass(frozen=True)
class Row:
    """What the decision needs to know of one stored row. Times are aware datetimes."""

    layer: Layer
    channel: str
    account_class: str
    retention_class: str
    source_at: datetime  # when its source arrived (the observation's capture)
    until: datetime | None = None  # the observation's `retention.until`, which may only shorten
    matter_open: bool = False  # a matter it supports is open now
    matter_closed_at: datetime | None = None  # when the last matter it supports closed (none open)
    owner_confirmed: bool = False  # the owner confirmed it, or a fact it supports
    connected: bool = True  # the account it came through is still connected


@dataclass(frozen=True)
class Decision:
    fate: Fate
    code: str  # one of `CODES`
    changes_at: datetime | None = None  # kept: when time alone changes the fate (None: time alone never does)


def _class_end(
    row: Row, retention: Retention, layer: Literal["raw", "derived"]
) -> tuple[datetime | None, str]:
    """When the class's period ends for this row (None: not by time), and the code that keeps it till then."""
    decl = retention.classes[row.retention_class]
    span = decl.raw if layer == "raw" else decl.derived
    if isinstance(span, AsClass):  # kept as another class keeps this layer (the loader checks it is a period)
        other = retention.classes[span.as_class]
        span = other.raw if layer == "raw" else other.derived
    if isinstance(span, InDays):
        return row.source_at + timedelta(days=span.days), "within_period"
    if isinstance(span, MatterLife):
        if row.matter_open:
            return None, "matter_open"
        anchor = row.matter_closed_at or row.source_at  # a row that supports no matter counts from its source
        return anchor + timedelta(days=span.matter_life_plus_days), "within_period"
    if isinstance(span, UntilErased):
        return None, "until_erased"
    assert isinstance(span, OwnerSetting), span
    return None, "owner_setting"


def _addendum_end(row: Row, addendum: Addendum) -> datetime:
    return max(row.source_at + timedelta(days=addendum.days), addendum.effective)


def decide(row: Row, now: datetime, *, profile: Profile, retention: Retention) -> Decision:
    """What `row` keeps at `now` under `profile`, from the classes of `retention` (the catalog's). Pure."""
    addendum = profile.addendum if profile.addendum and profile.addendum.channel == row.channel else None
    if row.account_class == "work" and not profile.work_accounts:
        return Decision("purged", "account_class_disabled")
    if not row.connected and profile.disconnect_purge:
        if row.layer == "graph" and row.owner_confirmed:
            if addendum is None:
                return Decision("kept", "owner_confirmed")
            if addendum.confirmed_as_notes:
                return Decision("kept", "kept_as_note")
        return Decision("purged", "disconnected")

    if row.layer == "graph":
        if addendum is None:
            return Decision("kept", "facts_kept")
        if row.owner_confirmed:
            return Decision("kept", "owner_confirmed")
        end = _addendum_end(row, addendum)
        return Decision("purged", "addendum_cap") if now >= end else Decision("kept", "within_period", end)

    if row.layer == "pointer":
        attached_only = profile.pointer_attached_only and (profile.addendum is None or addendum is not None)
        if not attached_only:
            return Decision("kept", "pointer_kept")
        if row.matter_open or row.owner_confirmed:
            return Decision("kept", "pointer_attached")
        return Decision("expired", "pointer_detached")

    if row.retention_class not in retention.classes:
        return Decision("expired", "class_unknown")
    end, keep_code = _class_end(row, retention, row.layer)
    bounds: list[tuple[datetime, str]] = []
    if end is not None:
        bounds.append((end, "period_over"))
    if row.until is not None:
        bounds.append((row.until, "until_reached"))
    if (
        row.layer == "raw"
        and profile.raw_cap_days is not None
        and row.retention_class not in profile.raw_cap_keeps
    ):
        bounds.append((row.source_at + timedelta(days=profile.raw_cap_days), "raw_cap"))
    if addendum is not None and not row.owner_confirmed:
        bounds.append((_addendum_end(row, addendum), "addendum_cap"))
    if not bounds:
        return Decision("kept", keep_code)
    first, code = min(bounds, key=lambda b: (b[0], CODES.index(b[1])))
    if now >= first:
        return Decision("expired", code)
    return Decision("kept", keep_code, first)
