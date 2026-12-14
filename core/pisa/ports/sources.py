"""Ports for the information sources Pisa reads. Connectors implement them."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol, runtime_checkable

from pisa.domain.calendar import CalendarInfo, EventChanges
from pisa.domain.mail import MailChanges, MailMessage, ThreadFetch

Author = Literal["owner", "counterpart", "third_party", "unknown"]
Origin = Literal["new", "quoted", "forwarded", "signature"]


class CursorExpired(Exception):
    """A source no longer has changes since this cursor: resynchronise from scratch."""


class HistoryExpired(CursorExpired):
    """The mail source no longer has changes since this point: resynchronise from scratch."""


class SyncTokenExpired(CursorExpired):
    """The calendar sync token is no longer valid: resynchronise from scratch."""


@dataclass(frozen=True)
class Segment:
    """A span of an item's text with one author and one origin."""

    text: str
    author: Author
    origin: Origin


@dataclass(frozen=True)
class RawItem:
    """What `changes` yields: opaque to the kernel except the ids and the time. `payload` is the adapter's own
    raw form (a mail, a chat turn, a calendar event)."""

    ref: str
    thread_ref: str | None
    parent_ref: str | None
    occurred_at: datetime
    payload: object


@dataclass(frozen=True)
class Changes:
    items: Sequence[RawItem]
    deleted: Sequence[str]  # refs the source no longer has (a mail deleted, an event cancelled)
    cursor: str  # the new point (a history id, a sync token, a chat turn id)


@runtime_checkable
class SourceAdapter(Protocol):
    """What the kernel asks of a source (`services/source_items.py`). `segments` and `structured` are pure
    functions of the raw item (no I/O, no clock): structure only, they never classify words, and never
    decide trust. `changes` and `purge` do the I/O."""

    name: str  # the catalog's name for the source: the value of `source_item.source`

    async def changes(self, cursor: str | None) -> Changes:
        """What changed since `cursor` (None: the first sync). Raises CursorExpired when it is too old."""
        ...

    def segments(self, raw: RawItem) -> Sequence[Segment]:
        """The item's text as spans of one author and one origin. Empty: the item has no text."""
        ...

    def structured(self, raw: RawItem) -> Mapping[str, object] | None:
        """The facts the source states in fields (ids, times, a status), or None."""
        ...

    async def purge(self, refs: Sequence[str]) -> int:
        """Delete the adapter's own rows for these refs (the source deleted them). Returns how many."""
        ...


class MailSource(Protocol):
    async def history_point(self) -> str:
        """The current point in the mailbox's change history (taken before a full sync)."""
        ...

    async def recent(
        self, *, days: int, limit: int, skip: frozenset[str] = frozenset(), fetch: int | None = None
    ) -> list[MailMessage]:
        """Messages from the last `days` days, newest first, among the newest `limit`: those not in `skip`,
        at most `fetch` of them (all when None)."""
        ...

    async def list_ids(self, *, days: int, older_than: int, limit: int) -> list[str]:
        """The ids the provider lists for the mail of the last `days` days that is older than `older_than`
        days, at most `limit`: its list call with a date query and nothing more. No message is fetched, so
        no content is read. A source that lists threads gives the threads' ids."""
        ...

    async def changes_since(self, history_point: str, known: frozenset[str] = frozenset()) -> MailChanges:
        """Changes since `history_point`. Raises HistoryExpired when it is too old. `known`: the ids of the
        messages Pisa holds; a source with no change feed (a time query) returns only the others."""
        ...

    async def thread(self, thread_id: str, *, skip: frozenset[str], limit: int) -> ThreadFetch:
        """The thread's messages that are not in `skip`, the newest `limit` of them (oldest first), and how
        many messages the thread holds. An unknown thread is empty."""
        ...


class CalendarSource(Protocol):
    async def calendars(self) -> list[CalendarInfo]:
        """The calendars the user has selected (shown) in their calendar app."""
        ...

    async def events(
        self, calendar_id: str, *, sync_token: str | None, time_min: datetime, time_max: datetime
    ) -> EventChanges:
        """A full sync in [time_min, time_max) when `sync_token` is None, else the changes since the token.
        Raises SyncTokenExpired when the token is no longer valid."""
        ...
