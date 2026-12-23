"""Gmail as a MailSource over Google's Gmail MCP server (scopes gmail.readonly).

Tools (the server's own names; its schemas are in Google's reference, see docs/pisa/V018-WORKSPACE.md):
- search_threads(query, pageSize ≤ 50, pageToken, includeTrash, view) → threads[] (`Thread`: id, messages[]
  in the view's fields: the default THREAD_VIEW_MINIMAL gives each message's id, snippet, date, labelIds...;
  THREAD_VIEW_SUMMARY the newest message and `messageCount`; THREAD_VIEW_IDS_ONLY the id alone),
  nextPageToken, resultCountEstimate; costs 10 of the day's 5,000 requests. Its query is Gmail's syntax, where
  the reference gives `after:` a date (`after:YYYY/MM/DD`) and `newer_than:` a duration (`2d`)
- get_thread(threadId, messageFormat: MINIMAL | FULL_CONTENT | METADATA_ONLY | PLAIN_TEXT, no RAW) →
  messages[] (id, subject, sender, toRecipients, ccRecipients, date, snippet, plaintextBody, htmlBody,
  attachments[] (id, mimeType, filename, partId: no size), labelIds, addressDisplayNames; `sender` and the
  recipients are addresses, their display names apart in `addressDisplayNames`; `date` is RFC 3339 UTC;
  threadId and internalDate are output-only fields FULL_CONTENT's list does not name: read when given).
  Google's reference, developers.google.com/workspace/gmail/api/reference/mcp/tools_list/get_thread and
  .../get_message (updated 26 Nov 2026)

The server has no change feed, no attachment download and no time of day on a message. So:
- the cursor is a time (`t:<epoch seconds>`), in the history column. A poll lists the last days
  (`newer_than:`, at least `POLL_DAYS` and back past the cursor; never `after:<epoch>`, a form the reference
  does not give, nor a window as short as the poll: a server that lists a message late must not lose it).
  Each listed thread has a fingerprint of what its listing said (its messages' ids, else its other fields),
  kept by the sync (`seen`); a thread is read when its fingerprint changed, unless every message it lists is
  held already. It returns the messages Pisa does not hold (`known`). The cursor moves to now only when the
  whole listing was checked, one that ended on a page with no `nextPageToken`. A page may hold few threads
  or none beside its token (the owner's server filters after paging): that is no end. A listing that met a
  token it had followed already (the server loops: `gmail_listing_repeat`) or spent `PAGE_BUDGET` pages
  (`gmail_listing_budget`) or `THREADS_MAX` threads is short; it, or more threads to read than
  `POLL_READS_MAX`, keep it (and the unread threads' fingerprints) where it was, and a failed read fails the
  poll. A listing of ids only (no message in it) cannot show a new message in a thread already seen: the
  thread is read again only when it leaves the listing and comes back. Once after the upgrade from the
  `after:` poll (`catchup`, the sync's marker), a poll lists `CATCHUP_DAYS`, over as many polls as its
  reads take, to bring back the mail that poll lost;
- a pass (`changes_since`, `recent`, `reach_back`) that stops at Google's question keeps what it had read
  (`read_before_stop`), and a thread the person's answer then read is kept by the sync (`answered_thread`);
- a message's time is its `internalDate` (epoch ms). A message that has none keeps its `date`: a day, whose
  time is the day's midnight in the user's zone plus one second per place in its thread (the thread's order);
- the message is rebuilt in the shape Gmail's REST API gives, and `gmail.parse_message` cuts it as it cuts
  any mail: one code path for the quote cut. It is built from the thread's `FULL_CONTENT` fields
  (`plaintextBody`, `htmlBody`, `sender`, the attachments' metadata), never from the `RAW` format, which
  carries every attachment's bytes ("attachments are never fetched in bulk"). What the fields lose against
  the real bytes: the message's own headers (Message-ID, In-Reply-To and References: a reply is told by its
  place in the thread; List-* and Authentication-Results), a time when the server gives no `internalDate`,
  the invitation's `text/calendar` part and a forward's inner message structure. The field names are
  the reference's; what a real server fills is not verified here (no test account);
- an attachment's bytes are never fetched here (`attachment` is None): `fetch_attachment` is the one fetch,
  of the one message a task points at, in the RAW format, at most `raw_max_bytes`; the PDFs' names and ids
  are read from the message's metadata and stored;
- a mail deleted or relabelled in Gmail is seen once a day (`window_threads`, `thread_labels`);
- once Gmail's access works again after a withheld period, the sync reaches back once (`reach_back`): day
  windows of `REACH_WINDOW_DAYS` (`newer_than:Nd older_than:Md`, the reference's operators), each its own
  listing within `PAGE_BUDGET` and `THREADS_MAX`, over at most `REACH_BACK_DAYS_MAX` days; a window cut
  short is counted (`capped` when it hit `THREADS_MAX`);
- a page may say it left threads out (`omittedContent`: "omitted from this page due to security or DLP
  policy filters", never to be fetched): a listing sums them per reason code (`omitted_counts`; a code
  not in `OMISSION_REASONS` is `OTHER`), counts only; the sync keeps a whole listing's (`OMITTED_KEY`).
"""

import asyncio
import base64
import email
import email.message
import email.policy
import hashlib
import json
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from zoneinfo import ZoneInfo

from pisa.connectors.google.errors import ConnectorError
from pisa.connectors.google.gmail import date_tables, parse_message
from pisa.connectors.google.mcp import McpClient, TooLarge
from pisa.domain.mail import MailChanges, MailMessage, ThreadFetch
from pisa.logging import get_logger
from pisa.ports.sources import HistoryExpired

_log = get_logger("pisa.gmail_mcp")

CURSOR_PREFIX = "t:"
OVERLAP = timedelta(
    minutes=10
)  # the poll looks back this far: no change feed, so a late arrival is not missed
EXPIRES_AFTER = timedelta(days=7)  # a cursor older than this resynchronises from scratch
PAGE_SIZE = 50  # search_threads' maximum
# pages a listing follows (10 units each); past it, it is short. Set from the owner's diagnostic: a week's
# listing ended in 7 pages
PAGE_BUDGET = 12
THREADS_MAX = 300  # threads a listing keeps; past it, it is short
POLL_DAYS = 2  # a poll lists at least these days (`newer_than:`): a message listed late is still listed
CATCHUP_DAYS = 7  # a catch-up poll lists the week (`catchup`): what an earlier poll may have lost
REACH_BACK_DAYS_MAX = 14  # the one-time catch-up after a withheld period reaches back at most this far
REACH_WINDOW_DAYS = 2  # its day windows: each its own listing (14 days of ~38 mails a day pass THREADS_MAX)
POLL_READS_MAX = 60  # threads a poll reads; the rest, and the cursor, wait for the next poll
SEEN_MAX = 2 * THREADS_MAX  # fingerprints kept past a listing cut short
_READ_PER_SECOND = 2.0  # get_thread costs 110 of the user's 15,000 units a minute: at most 136 reads a minute
_CONCURRENCY = 2
_NOT_MAIL = {"DRAFT", "CHAT"}
RAW_MAX_BYTES = (
    10 * 1024 * 1024
)  # the one message a task points at, as RFC 822 bytes (PISA_GOOGLE_RAW_MAX_MB)
# search_threads' `omittedContent.omittedReasonCounts[].reason` (Google's OmissionReason); any other code
# counts as OTHER
OMISSION_REASONS = frozenset({
    "OMISSION_REASON_UNSPECIFIED", "SPAM", "CONFIDENTIAL", "ENCRYPTED", "SUSPICIOUS_SENDER",
    "SUSPICIOUS_CONTENT", "PROMPT_INJECTION_SUSPECTED", "DATA_PROTECTION_POLICY",
})  # fmt: skip
OMITTED_OTHER = "OTHER"
TOO_LARGE = "This mail is larger than Pisa fetches from Gmail ({mb} MB): open it in Gmail."


def cursor_at(moment: datetime) -> str:
    return f"{CURSOR_PREFIX}{int(moment.timestamp())}"


def _cursor_time(cursor: str) -> datetime | None:
    if not cursor.startswith(CURSOR_PREFIX):
        return None
    try:
        return datetime.fromtimestamp(int(cursor[len(CURSOR_PREFIX) :]), tz=UTC)
    except (ValueError, OverflowError, OSError):
        return None


def omitted_counts(body: Any) -> dict[str, int]:
    """The threads a search_threads page says it left out, per reason code (`omittedContent`: an
    OmittedContentSummary, `omittedReasonCounts[]` of {reason, omittedCount}). A code not in
    `OMISSION_REASONS` counts as `OTHER`; an entry without a string reason and a positive integer count is
    ignored. Codes and integers only: nothing else of the reply is kept."""
    summary = body.get("omittedContent") if isinstance(body, dict) else None
    entries = summary.get("omittedReasonCounts") if isinstance(summary, dict) else None
    counts: dict[str, int] = {}
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        reason, count = entry.get("reason"), entry.get("omittedCount")
        if not isinstance(reason, str) or type(count) is not int or count <= 0:
            continue
        code = reason if reason in OMISSION_REASONS else OMITTED_OTHER
        counts[code] = counts.get(code, 0) + count
    return counts


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def people(value: Any, names: dict[str, str] | None = None) -> list[str]:
    """Recipients as address text: a list of strings or of {name, email}, or one string. A plain address
    gets its display name back from `names` (`addressDisplayNames`: Google gives `sender` and the recipients
    as addresses, the names apart)."""
    items = value if isinstance(value, list) else [value] if value else []
    found: list[str] = []
    for item in items:
        if isinstance(item, dict):
            address = _text(item.get("email") or item.get("address"))
            name = _text(item.get("name") or item.get("displayName"))
            if address:
                found.append(_named(name, address))
        elif isinstance(item, str) and item:
            name = (names or {}).get(item.strip().lower(), "")
            found.append(_named(name, item.strip()) if "<" not in item else item)
    return found


def _named(name: str, address: str) -> str:
    """`Name <address>` as a header carries it (the name quoted when it holds a separator), or the address."""
    if not name:
        return address
    if any(c in name for c in ',;:<>@"()[]\\'):
        name = '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return f"{name} <{address}>"


def _sender(value: Any, names: dict[str, str] | None = None) -> str:
    return next(iter(people(value, names)), "")


def display_names(message: dict[str, Any]) -> dict[str, str]:
    """`addressDisplayNames` as address (lower case) → the name "exactly as it appears in the header"
    (Google's `AddressDisplayName`: emailAddress, displayName; an address without a name is left out)."""
    found: dict[str, str] = {}
    for entry in message.get("addressDisplayNames") or []:
        if isinstance(entry, dict):
            address, name = _text(entry.get("emailAddress")).strip(), _text(entry.get("displayName")).strip()
            if address and name:
                found.setdefault(address.lower(), name)
    return found


def sent_at(raw: Any, index: int, zone: ZoneInfo, internal: Any = None) -> datetime:
    """`sent_on`'s moment."""
    return sent_on(raw, index, zone, internal)[0]


def sent_on(raw: Any, index: int, zone: ZoneInfo, internal: Any = None) -> tuple[datetime, date | None]:
    """When a message was sent: its `internalDate` (epoch ms) when the server gives it, else the date's own
    time when it has one, else its day at midnight in `zone`, one second later for each earlier message of the
    thread (`index`), so a thread keeps its order. With it, the day of a date with no time (else None)."""
    try:
        if internal not in (None, "", 0, "0"):
            return datetime.fromtimestamp(int(str(internal)) / 1000, tz=UTC), None
    except (ValueError, OverflowError, OSError):
        pass
    text = _text(raw).strip()
    try:  # an RFC 2822 date ("Tue, 20 Oct 2026 09:00:00 +0000"), as a message header gives it
        if "," in text:
            dated = parsedate_to_datetime(text)
            return (dated if dated.tzinfo else dated.replace(tzinfo=zone)), None
    except (TypeError, ValueError):
        pass
    if "T" in text or ":" in text:
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return (moment if moment.tzinfo else moment.replace(tzinfo=zone)), None
        except ValueError:
            pass
    try:
        day = date.fromisoformat(text[:10])
    except ValueError:
        day = datetime.now(zone).date()
    return datetime.combine(day, time.min, tzinfo=zone) + timedelta(seconds=index), day


def _data(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode()


def gmail_shape(
    message: dict[str, Any], *, index: int, previous: str | None, zone: ZoneInfo
) -> dict[str, Any]:
    """An MCP message as the body of Gmail REST's `messages.get` (format full): headers, a text/plain and a
    text/html part, the attachments as named parts. `previous` (the thread's message before it) stands for
    In-Reply-To: a message that is not the first of its thread is a reply, which is structure, not words."""
    names = display_names(message)
    headers = [
        {"name": "From", "value": _sender(message.get("sender"), names)},
        {"name": "To", "value": ", ".join(people(message.get("toRecipients"), names))},
        {"name": "Subject", "value": _text(message.get("subject"))},
    ]
    if cc := people(message.get("ccRecipients"), names):
        headers.append({"name": "Cc", "value": ", ".join(cc)})
    if previous:
        headers.append({"name": "In-Reply-To", "value": previous})
    parts: list[dict[str, Any]] = []
    if plain := _text(message.get("plaintextBody")):
        parts.append({"mimeType": "text/plain", "body": {"data": _data(plain)}})
    if markup := _text(message.get("htmlBody")):
        parts.append({"mimeType": "text/html", "body": {"data": _data(markup)}})
    parts += _attachment_parts(message)
    moment, day = sent_on(message.get("date"), index, zone, message.get("internalDate"))
    return {
        "id": str(message["id"]),
        "threadId": _text(message.get("threadId")),
        "labelIds": [str(label) for label in message.get("labelIds") or []],
        "snippet": _text(message.get("snippet")),
        "internalDate": str(int(moment.timestamp() * 1000)),
        "sentDay": day.isoformat() if day else None,  # not Google's: a date with no time (`parse_message`)
        "payload": {"mimeType": "multipart/mixed", "headers": headers, "parts": parts},
    }


def _attachment_parts(message: dict[str, Any]) -> list[dict[str, Any]]:
    """The message's attachment metadata (id, filename, mimeType, partId, size) as named parts."""
    parts: list[dict[str, Any]] = []
    for attachment in message.get("attachments") or []:
        if (
            isinstance(attachment, dict)
            and attachment.get("filename")
            and (attachment.get("partId") or attachment.get("id"))
        ):
            parts.append(
                {
                    "mimeType": _text(attachment.get("mimeType")) or "application/octet-stream",
                    "filename": _text(attachment["filename"]),
                    "partId": str(attachment.get("partId") or attachment["id"]),
                    "body": {"size": int(attachment.get("size") or 0)},
                }
            )
    return parts


class McpGmailSource:
    seen: dict[str, str]  # thread id -> its last checked listing's fingerprint (`changes_since`)
    catchup: bool  # the poll lists `CATCHUP_DAYS`, not `POLL_DAYS` (set by the sync, once after the upgrade)
    checked: bool  # the last `changes_since` checked its whole listing (its cursor is now)
    short: bool  # the last `changes_since`'s listing was short: a page was left (the sync counts these)
    repeated: bool  # the last listing met a token it had followed already (the server loops)
    omitted: dict[str, int]  # the last `changes_since`'s listing: threads its pages left out, per reason code
    listed_at: datetime | None  # when the last `changes_since` listed
    marks: dict[str, str]  # the last pass's listing: thread id -> fingerprint
    read: dict[str, list[MailMessage]]  # the threads the last pass read whole
    cut: date | None  # the last pass takes as new only mail from this day on (None: all of it)

    def __init__(
        self,
        client: McpClient,
        *,
        zone: ZoneInfo,
        lang: str = "",
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        pace_s: float = 1 / _READ_PER_SECOND,
        raw_max_bytes: int = RAW_MAX_BYTES,
    ) -> None:
        self._client = client
        self.zone = zone  # the user's: a day without a time is their midnight
        self._lang = lang
        self._clock = clock
        self._pace_s = pace_s
        self._raw_max = raw_max_bytes
        self.seen = {}
        self.catchup = False
        self.checked = False
        self.short = False
        self.repeated = False
        self.omitted = {}
        self.listed_at = None
        self._start_pass()

    def _start_pass(self, known: frozenset[str] = frozenset(), cut: date | None = None) -> None:
        self.marks, self.read, self._known, self.cut = {}, {}, known, cut

    def read_before_stop(self) -> tuple[list[MailMessage], list[MailMessage]]:
        """What the last pass read and pisa lacked: the new mail, and the older of those threads (context)."""
        found = [m for thread in self.read.values() for m in thread if m.id not in self._known]
        older = [m for m in found if self.cut and m.sent_at.astimezone(self.zone).date() < self.cut]
        return [m for m in found if m not in older], older

    # --- the MailSource port ------------------------------------------------------------------------------

    async def history_point(self) -> str:
        return cursor_at(self._clock())

    async def recent(
        self, *, days: int, limit: int, skip: frozenset[str] = frozenset(), fetch: int | None = None
    ) -> list[MailMessage]:
        """Threads of the last `days` days, newest first, are read until `fetch` messages Pisa lacks are in
        hand (a thread is kept whole: more than `fetch` may come back). At most `limit` threads are listed.
        A thread held whole (`skip`), or one as `seen` says, is not read."""
        self._start_pass(skip)
        entries, _, _ = await self._list(f"newer_than:{days}d -in:trash -in:drafts -in:chats", limit)
        self.marks = {str(e["id"]): fingerprint(e) for e in entries}
        wanted = limit if fetch is None else fetch
        found: list[MailMessage] = []
        for entry in entries:
            thread_id = str(entry["id"])
            if len(found) >= wanted:
                break
            ids = listed_ids(entry)
            if (ids and ids <= skip) or self.seen.get(thread_id) == self.marks[thread_id]:
                continue
            self.read[thread_id] = await self._read_thread(thread_id)
            found += [m for m in self.read[thread_id] if m.id not in skip]
        return found

    async def list_ids(self, *, days: int, older_than: int, limit: int) -> list[str]:
        """The ids of the threads of the last `days` days with mail older than `older_than` days: one listing
        in the ids-only view, no thread is read."""
        entries, _, _ = await self._list(
            f"newer_than:{days}d older_than:{older_than}d -in:trash -in:drafts -in:chats",
            limit,
            ids_only=True,
        )
        return [str(e["id"]) for e in entries]

    async def changes_since(self, history_point: str, known: frozenset[str] = frozenset()) -> MailChanges:
        """The messages Pisa lacks in the threads whose listing changed since `seen` (updated here). The
        cursor is now only when the whole listing was checked, else `history_point` again."""
        since = _cursor_time(history_point)
        now = self._clock()
        if since is None or now - since > EXPIRES_AFTER:
            raise HistoryExpired(history_point)
        days = max(CATCHUP_DAYS if self.catchup else POLL_DAYS, (now - since + OVERLAP).days + 2)
        oldest = (now - timedelta(days=days)).astimezone(self.zone).date() - timedelta(days=1)
        self._start_pass(known, oldest)
        entries, complete, omitted = await self._list(f"newer_than:{days}d -in:trash -in:drafts -in:chats")
        short = not complete
        self.omitted, self.listed_at = omitted, now
        if omitted:
            _log.info("gmail_listing_omitted", **{code.lower(): n for code, n in omitted.items()})
        seen = dict(self.seen)
        new: list[tuple[str, str]] = []  # threads with no message Pisa holds, read first
        changed: list[tuple[str, str]] = []
        for entry in entries:
            thread_id, mark = str(entry["id"]), fingerprint(entry)
            self.marks[thread_id] = mark
            if seen.get(thread_id) == mark:
                continue
            ids = listed_ids(entry)
            if ids and ids <= known:
                seen[thread_id] = mark
                continue
            (changed if ids & known else new).append((thread_id, mark))
        due = new + changed
        reading = due[:POLL_READS_MAX]
        complete = complete and len(due) <= POLL_READS_MAX
        added: list[MailMessage] = []
        for message in await self._read_threads([t for t, _ in reading]):  # a failed read fails the poll
            # what the thread held before the window is read apart, as thread context (`thread`)
            if message.id not in known and message.sent_at.astimezone(self.zone).date() >= oldest:
                added.append(message)
        seen.update(reading)
        listed = {str(e["id"]) for e in entries}
        if complete or len(seen) > SEEN_MAX:
            seen = {t: m for t, m in seen.items() if t in listed}
        self.seen = seen
        self.checked = complete
        self.short = short
        if self.catchup:
            _log.info(
                "gmail_catchup", listed=len(entries), due=len(due), read=len(reading), added=len(added),
                short=int(short), done=complete,
            )  # fmt: skip
        elif not complete:
            _log.info(
                "gmail_poll_partial", listed=len(entries), due=len(due), read=len(reading), short=int(short)
            )
        return MailChanges(history_id=cursor_at(now) if complete else history_point, added=tuple(added))

    async def reach_back(
        self, days: int, known: frozenset[str] = frozenset()
    ) -> tuple[list[MailMessage], dict[str, int]]:
        """The messages pisa lacks of the last `days` days (at most `REACH_BACK_DAYS_MAX`), listed in day
        windows of `REACH_WINDOW_DAYS`, newest first, each its own listing; every thread a window lists with
        a message pisa lacks is read. Returns them and the counts: `days`, `windows`, `listed` (threads),
        `short` (windows cut short), `capped` (windows that hit `THREADS_MAX`), `added`."""
        days = max(1, min(days, REACH_BACK_DAYS_MAX))
        now = self._clock()
        oldest = (now - timedelta(days=days)).astimezone(self.zone).date() - timedelta(days=1)
        self._start_pass(known, oldest)
        held = set(known)
        added: list[MailMessage] = []
        counts = {"days": days, "windows": 0, "listed": 0, "short": 0, "capped": 0}
        for start in range(0, days, REACH_WINDOW_DAYS):
            end = min(start + REACH_WINDOW_DAYS, days)
            older = f" older_than:{start}d" if start else ""
            limit = THREADS_MAX
            entries, complete, _ = await self._list(
                f"newer_than:{end}d{older} -in:trash -in:drafts -in:chats", limit
            )
            self.marks |= {str(e["id"]): fingerprint(e) for e in entries}
            counts["windows"] += 1
            counts["listed"] += len(entries)
            counts["short"] += int(not complete)
            counts["capped"] += int(len(entries) >= limit)  # it hit the cap: threads past it were not read
            due = [t for e in entries if self._due(t := str(e["id"]), listed_ids(e), held)]
            for message in await self._read_threads(due):  # a failed read fails it: it runs again
                if message.id not in held and message.sent_at.astimezone(self.zone).date() >= oldest:
                    added.append(message)
                    held.add(message.id)
        counts["added"] = len(added)
        _log.info("gmail_reach_back", **counts)
        return added, counts

    def _due(self, thread_id: str, ids: frozenset[str], held: set[str]) -> bool:
        """Whether `reach_back` reads a listed thread: one with a message pisa lacks. An entry naming no
        message is taken as `seen` says."""
        if ids:
            return not ids <= held
        return self.seen.get(thread_id) != self.marks[thread_id]

    async def answered_thread(self, thread_id: str, body: dict[str, Any]) -> list[MailMessage]:
        """A `get_thread` FULL_CONTENT reply the person's answer let through, cut like any read."""
        return await self._cut(thread_id, [_without_bytes(m) for m in _messages(body) if m.get("id")])

    async def thread(self, thread_id: str, *, skip: frozenset[str], limit: int) -> ThreadFetch:
        messages = await self._read_thread(thread_id)
        wanted = [m for m in messages if m.id not in skip]
        return ThreadFetch(len(messages), tuple(wanted[-limit:] if limit > 0 else []))

    async def attachment(self, message_id: str, part_id: str) -> bytes | None:
        """Never fetched by the reads (no bulk download): None. `fetch_attachment` is the one fetch, for a
        mail a task points at (`GoogleService.task_attachment`)."""
        return None

    async def fetch_attachment(self, message_id: str, part_id: str) -> bytes | None:
        """One attachment's bytes, from the one message's RAW format (the server has no attachment download):
        the part by the `partId` Google's metadata gave it (stored as the attachment's part id: "1" is the
        first part after the body), else a file of the same name when the reply also lists the metadata (RAW
        is documented with the MIME text only). None when the bytes are not there. A message larger than
        `raw_max_bytes` is refused (`TOO_LARGE`), before its reply is read whole."""
        refused = ConnectorError(TOO_LARGE.format(mb=f"{self._raw_max / (1024 * 1024):.0f}"), 413)
        try:  # base64 of the bytes, in JSON: 4/3 of them, and the reply's own fields
            body = await self._client.call(
                "get_message", {"messageId": message_id, "messageFormat": "RAW"},
                limit=self._raw_max * 4 // 3 + 64 * 1024,
            )  # fmt: skip
        except TooLarge:
            raise refused from None
        found = body.get("message")
        message: dict[str, Any] = found if isinstance(found, dict) else body
        raw = message.get("raw")
        if not isinstance(raw, str) or not raw:
            return None
        try:
            data = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
        except (ValueError, TypeError):
            return None
        if len(data) > self._raw_max:
            raise refused
        try:
            parsed = email.message_from_bytes(data, policy=email.policy.default)
        except (ValueError, TypeError):
            return None
        by_path = dict(_paths(parsed))
        part = by_path.get(part_id)
        if part is None:
            name = next(
                (
                    str(a.get("filename"))
                    for a in message.get("attachments") or []
                    if isinstance(a, dict) and str(a.get("partId") or a.get("id") or "") == part_id
                ),
                None,
            )
            part = next((p for p in by_path.values() if name and p.get_filename() == name), None)
        if part is None or part.is_multipart():
            return None
        data = part.get_payload(decode=True)
        return data if isinstance(data, bytes) and data else None

    # --- the daily reconcile ------------------------------------------------------------------------------

    async def window_threads(self, *, days: int) -> list[str]:
        """Every thread id of the last `days` days. Raises when the listing is cut short, so a partial one
        is never taken for what is left."""
        listed = await self._search(
            f"newer_than:{days}d -in:trash -in:drafts -in:chats", THREADS_MAX, complete=True
        )
        return listed

    async def thread_labels(self, thread_id: str) -> dict[str, tuple[str, ...]]:
        """The thread's messages and their labels now (MINIMAL: no bodies). Empty when it is gone."""
        body = await self._client.call("get_thread", {"threadId": thread_id, "messageFormat": "MINIMAL"})
        return {
            str(m["id"]): tuple(str(label) for label in m.get("labelIds") or [])
            for m in _messages(body)
            if m.get("id")
        }

    # --- reads --------------------------------------------------------------------------------------------

    async def _search(self, query: str, limit: int, *, complete: bool = False) -> list[str]:
        entries, whole, _ = await self._list(query, limit)
        if complete and not whole:  # it did not end on its last page: the listing is not all there is
            raise ConnectorError("Gmail listed more threads than Pisa reads in one pass.")
        return [str(e["id"]) for e in entries]

    async def _list(
        self, query: str, limit: int = THREADS_MAX, *, ids_only: bool = False
    ) -> tuple[list[dict[str, Any]], bool, dict[str, int]]:
        """The threads the query lists (each its listing entry), newest first, whether that is all of them,
        and the threads its pages left out per reason code (`omitted_counts`, summed over the pages read).
        All of them: True only when the last page had no `nextPageToken`. A page with few threads or none
        beside its token is followed (a server may filter after paging). Short (False): a token followed
        already came back (the server loops: `repeated`), or `PAGE_BUDGET` pages or `limit` threads left
        one."""
        found: dict[str, dict[str, Any]] = {}
        omitted: dict[str, int] = {}
        page: str | None = None
        followed: set[str] = set()
        self.repeated = False
        for pages in range(1, PAGE_BUDGET + 1):
            arguments: dict[str, Any] = {"query": query, "pageSize": PAGE_SIZE, "includeTrash": False}
            if ids_only:
                arguments["view"] = "THREAD_VIEW_IDS_ONLY"
            if page:
                arguments["pageToken"] = page
                followed.add(page)
            body = await self._client.call("search_threads", arguments)
            for thread in body.get("threads") or []:
                if isinstance(thread, dict) and thread.get("id"):
                    found.setdefault(str(thread["id"]), thread)
            for code, count in omitted_counts(body).items():
                omitted[code] = omitted.get(code, 0) + count
            page = str(body.get("nextPageToken") or "") or None
            if page is None:
                return list(found.values())[:limit], True, omitted
            if page in followed:  # the server loops: following it brings nothing more
                _log.info("gmail_listing_repeat", pages=pages, listed=len(found))
                self.repeated = True
                return list(found.values())[:limit], False, omitted
            if len(found) >= limit:
                return list(found.values())[:limit], False, omitted
        _log.info("gmail_listing_budget", pages=PAGE_BUDGET, listed=len(found))
        return list(found.values())[:limit], False, omitted

    async def _read_threads(self, thread_ids: list[str]) -> list[MailMessage]:
        gate = asyncio.Semaphore(_CONCURRENCY)
        pace = asyncio.Lock()
        failed = False

        async def one(thread_id: str) -> list[MailMessage]:
            nonlocal failed
            async with gate:
                async with pace:
                    await asyncio.sleep(self._pace_s)
                if failed:  # the pass stops here: nothing more is asked
                    return []
                try:
                    self.read[thread_id] = await self._read_thread(thread_id)
                except ConnectorError:
                    failed = True
                    raise
                return self.read[thread_id]

        # the reads under way end first: what they got is kept (`read_before_stop`)
        found = await asyncio.gather(*(one(t) for t in thread_ids), return_exceptions=True)
        for result in found:
            if isinstance(result, BaseException):
                raise result
        return [m for thread in found if isinstance(thread, list) for m in thread]

    async def _thread_messages(self, thread_id: str) -> list[dict[str, Any]]:
        """The thread's messages in the `FULL_CONTENT` format: the bodies as text and the attachments'
        metadata, never their bytes (never `RAW`: it carries them all). Any bytes a server sent anyway are
        dropped unread."""
        body = await self._client.call("get_thread", {"threadId": thread_id, "messageFormat": "FULL_CONTENT"})
        return [_without_bytes(m) for m in _messages(body) if m.get("id")]

    async def _read_thread(self, thread_id: str) -> list[MailMessage]:
        """The thread's messages (drafts and chats left out), oldest first, each cut like any mail."""
        return await self._cut(thread_id, await self._thread_messages(thread_id))

    async def _cut(self, thread_id: str, raw: list[dict[str, Any]]) -> list[MailMessage]:
        await date_tables()  # before any message is cut: a header's date may be read in any language
        real = [m for m in raw if not _NOT_MAIL & set(m.get("labelIds") or [])]
        messages: list[MailMessage] = []
        previous: str | None = None
        for index, message in enumerate(real):
            message.setdefault("threadId", thread_id)
            shaped = gmail_shape(message, index=index, previous=previous, zone=self.zone)
            try:
                messages.append(
                    await asyncio.to_thread(parse_message, shaped, None, lang=self._lang, threading=False)
                )
            except (KeyError, ValueError, TypeError):
                raise ConnectorError(
                    f"Gmail returned a message Pisa could not read ({message['id']})."
                ) from None
            previous = str(message["id"])
        return messages


def listed_ids(entry: dict[str, Any]) -> frozenset[str]:
    """The ids of the messages a listing entry names (none in THREAD_VIEW_IDS_ONLY)."""
    return frozenset(str(m["id"]) for m in entry.get("messages") or [] if isinstance(m, dict) and m.get("id"))


def fingerprint(entry: dict[str, Any]) -> str:
    """What a thread's listing said, as a short hash: its messages' ids (and `messageCount`), else its other
    fields. Labels and snippets of listed messages are left out: a relabel is the daily reconcile's."""
    ids = listed_ids(entry)
    fields: Any = (
        {"ids": sorted(ids), "count": entry.get("messageCount")}
        if ids
        else {k: v for k, v in entry.items() if k != "id"}
    )
    text = json.dumps(fields, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _paths(part: email.message.Message, path: str = "") -> list[tuple[str, email.message.Message]]:
    """Every MIME part with its path, as Google numbers an attachment's `partId` (AttachmentMetadata, Gmail
    MCP tool reference, get_message): "The root message container is omitted, so direct top-level parts are
    indexed as "0", "1", etc."; nested children append their sub-index ("0.1"). The root is ""."""
    found = [(path, part)]
    children = part.get_payload() if part.is_multipart() else None
    if isinstance(children, list):
        kids = [c for c in children if isinstance(c, email.message.Message)]
        for i, child in enumerate(kids):
            found += _paths(child, f"{path}.{i}" if path else str(i))
    return found


def _without_bytes(message: dict[str, Any]) -> dict[str, Any]:
    """The message's fields, less any raw bytes and any attachment's data."""
    kept = {k: v for k, v in message.items() if k != "raw"}
    kept["attachments"] = [
        {k: v for k, v in a.items() if k not in ("data", "content", "bytes")}
        for a in message.get("attachments") or []
        if isinstance(a, dict)
    ]
    return kept


def _messages(body: dict[str, Any]) -> list[dict[str, Any]]:
    """A thread's messages: under `messages`, or the thread is one message itself."""
    found = body.get("messages")
    if isinstance(found, list):
        return [m for m in found if isinstance(m, dict)]
    return [body] if body.get("id") and (body.get("plaintextBody") or body.get("subject")) else []
