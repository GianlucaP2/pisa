"""Gmail as a MailSource over Google's Gmail MCP server (scopes gmail.readonly).

Tools (the server's own names; its schemas are in Google's reference, see docs/pisa/V018-WORKSPACE.md):
- search_threads(query, pageSize ≤ 50, pageToken, includeTrash, view) → threads[].id, nextPageToken; costs 10
  of the day's 5,000 requests
- get_thread(threadId, messageFormat: MINIMAL | FULL_CONTENT | METADATA_ONLY | PLAIN_TEXT, no RAW) →
  messages[] (id, subject, sender, toRecipients, ccRecipients, date, snippet, plaintextBody, htmlBody,
  attachments[] (id, mimeType, filename, partId: no size), labelIds, addressDisplayNames; `sender` and the
  recipients are addresses, their display names apart in `addressDisplayNames`; `date` is RFC 3339 UTC;
  threadId and internalDate are output-only fields FULL_CONTENT's list does not name: read when given).
  Google's reference, developers.google.com/workspace/gmail/api/reference/mcp/tools_list/get_thread and
  .../get_message (updated 26 Nov 2026)

The server has no change feed, no attachment download and no time of day on a message. So:
- the cursor is a time (`t:<epoch seconds>`), in the history column; a poll searches `after:` the cursor less
  an overlap and reads the threads it lists, and returns the messages Pisa does not hold (`known`);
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
- a mail deleted or relabelled in Gmail is seen once a day (`window_threads`, `thread_labels`).
"""

import asyncio
import base64
import email
import email.message
import email.policy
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
SEARCH_PAGES_MAX = 6  # a listing of the 7 days stops here (300 threads)
_READ_PER_SECOND = 2.0  # get_thread costs 110 of the user's 15,000 units a minute: at most 136 reads a minute
_CONCURRENCY = 2
_NOT_MAIL = {"DRAFT", "CHAT"}
RAW_MAX_BYTES = (
    10 * 1024 * 1024
)  # the one message a task points at, as RFC 822 bytes (PISA_GOOGLE_RAW_MAX_MB)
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
    """When a message was sent: its `internalDate` (epoch ms) when the server gives it, else the date's own
    time when it has one, else its day at midnight in `zone`, one second later for each earlier message of the
    thread (`index`), so a thread keeps its order."""
    try:
        if internal not in (None, "", 0, "0"):
            return datetime.fromtimestamp(int(str(internal)) / 1000, tz=UTC)
    except (ValueError, OverflowError, OSError):
        pass
    text = _text(raw).strip()
    try:  # an RFC 2822 date ("Tue, 20 Oct 2026 09:00:00 +0000"), as a message header gives it
        if "," in text:
            dated = parsedate_to_datetime(text)
            return dated if dated.tzinfo else dated.replace(tzinfo=zone)
    except (TypeError, ValueError):
        pass
    if "T" in text or ":" in text:
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return moment if moment.tzinfo else moment.replace(tzinfo=zone)
        except ValueError:
            pass
    try:
        day = date.fromisoformat(text[:10])
    except ValueError:
        day = datetime.now(zone).date()
    return datetime.combine(day, time.min, tzinfo=zone) + timedelta(seconds=index)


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
    moment = sent_at(message.get("date"), index, zone, message.get("internalDate"))
    return {
        "id": str(message["id"]),
        "threadId": _text(message.get("threadId")),
        "labelIds": [str(label) for label in message.get("labelIds") or []],
        "snippet": _text(message.get("snippet")),
        "internalDate": str(int(moment.timestamp() * 1000)),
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
        self._zone = zone  # the user's: a day without a time is their midnight
        self._lang = lang
        self._clock = clock
        self._pace_s = pace_s
        self._raw_max = raw_max_bytes

    # --- the MailSource port ------------------------------------------------------------------------------

    async def history_point(self) -> str:
        return cursor_at(self._clock())

    async def recent(
        self, *, days: int, limit: int, skip: frozenset[str] = frozenset(), fetch: int | None = None
    ) -> list[MailMessage]:
        """Threads of the last `days` days, newest first, are read until `fetch` messages Pisa lacks are in
        hand (a thread is kept whole: more than `fetch` may come back). At most `limit` threads are listed."""
        listed = await self._search(f"newer_than:{days}d -in:trash -in:drafts -in:chats", limit)
        wanted = limit if fetch is None else fetch
        found: list[MailMessage] = []
        for thread_id in listed:
            if len(found) >= wanted:
                break
            found += [m for m in await self._read_thread(thread_id) if m.id not in skip]
        return found

    async def changes_since(self, history_point: str, known: frozenset[str] = frozenset()) -> MailChanges:
        since = _cursor_time(history_point)
        now = self._clock()
        if since is None or now - since > EXPIRES_AFTER:
            raise HistoryExpired(history_point)
        listed = await self._search(
            f"after:{int((since - OVERLAP).timestamp())}", SEARCH_PAGES_MAX * PAGE_SIZE
        )
        oldest = (since - OVERLAP).astimezone(self._zone).date() - timedelta(days=1)
        added: list[MailMessage] = []
        for message in await self._read_threads(listed):
            # what the thread held before the window is read apart, as thread context (`thread`)
            if message.id not in known and message.sent_at.astimezone(self._zone).date() >= oldest:
                added.append(message)
        return MailChanges(history_id=cursor_at(now), added=tuple(added))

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
            f"newer_than:{days}d -in:trash -in:drafts -in:chats", SEARCH_PAGES_MAX * PAGE_SIZE, complete=True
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
        ids: dict[str, None] = {}
        page: str | None = None
        for _ in range(SEARCH_PAGES_MAX):
            arguments: dict[str, Any] = {"query": query, "pageSize": PAGE_SIZE, "includeTrash": False}
            if page:
                arguments["pageToken"] = page
            body = await self._client.call("search_threads", arguments)
            for thread in body.get("threads") or []:
                if isinstance(thread, dict) and thread.get("id"):
                    ids[str(thread["id"])] = None
            page = body.get("nextPageToken") or None
            if not page or len(ids) >= limit:
                return list(ids)[:limit]
        if complete and page:
            raise ConnectorError("Gmail listed more threads than Pisa reads in one pass.")
        return list(ids)[:limit]

    async def _read_threads(self, thread_ids: list[str]) -> list[MailMessage]:
        gate = asyncio.Semaphore(_CONCURRENCY)
        pace = asyncio.Lock()

        async def one(thread_id: str) -> list[MailMessage]:
            async with gate:
                async with pace:
                    await asyncio.sleep(self._pace_s)
                return await self._read_thread(thread_id)

        found = await asyncio.gather(*(one(t) for t in thread_ids))
        return [m for thread in found for m in thread]

    async def _thread_messages(self, thread_id: str) -> list[dict[str, Any]]:
        """The thread's messages in the `FULL_CONTENT` format: the bodies as text and the attachments'
        metadata, never their bytes (never `RAW`: it carries them all). Any bytes a server sent anyway are
        dropped unread."""
        body = await self._client.call("get_thread", {"threadId": thread_id, "messageFormat": "FULL_CONTENT"})
        return [_without_bytes(m) for m in _messages(body) if m.get("id")]

    async def _read_thread(self, thread_id: str) -> list[MailMessage]:
        """The thread's messages (drafts and chats left out), oldest first, each cut like any mail."""
        await date_tables()  # before any message is cut: a header's date may be read in any language
        raw = await self._thread_messages(thread_id)
        real = [m for m in raw if not _NOT_MAIL & set(m.get("labelIds") or [])]
        messages: list[MailMessage] = []
        previous: str | None = None
        for index, message in enumerate(real):
            message.setdefault("threadId", thread_id)
            shaped = gmail_shape(message, index=index, previous=previous, zone=self._zone)
            try:
                messages.append(await asyncio.to_thread(parse_message, shaped, None, lang=self._lang))
            except (KeyError, ValueError, TypeError):
                raise ConnectorError(
                    f"Gmail returned a message Pisa could not read ({message['id']})."
                ) from None
            previous = str(message["id"])
        return messages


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
