"""Gmail as a MailSource (Gmail API v1, scope gmail.readonly).

Calls (base https://gmail.googleapis.com/gmail/v1/users/me):
- GET /profile → emailAddress, historyId
- GET /messages?q=newer_than:{days}d -in:trash&includeSpamTrash=true&maxResults&pageToken → messages[].id
- GET /messages/{id}?format=full → id, threadId, labelIds, snippet, internalDate, payload (headers, parts)
- GET /messages/{id}/attachments/{attachmentId} → data (base64url), size (a bill's PDF, read
  locally; gmail.readonly covers it)
- GET /threads/{id}?format=minimal → messages[] (id, labelIds): which of a thread's messages Pisa lacks
- GET /history?startHistoryId&historyTypes=messageAdded|messageDeleted|labelAdded|labelRemoved&pageToken
  → history[].messagesAdded/messagesDeleted/labelsAdded/labelsRemoved[].message{id, labelIds}, historyId;
  404 = the start point is too old (HistoryExpired)
"""

import asyncio
import base64
import re
import time
from collections.abc import Callable
from datetime import UTC, date, datetime
from email.utils import getaddresses, parsedate_to_datetime
from typing import Any
from urllib.parse import quote

from pisa.connectors.google.api import GMAIL_BASE, GoogleApi
from pisa.connectors.google.errors import ConnectorError
from pisa.domain.bill_pdf import MAX_BYTES, is_pdf
from pisa.domain.html_text import html_to_text
from pisa.domain.mail import (
    BODY_MAX_CHARS,
    Address,
    Attachment,
    LabelChange,
    MailChanges,
    MailMessage,
    ThreadFetch,
    ical_uids,
)
from pisa.domain.mail_segments import Cut, Forward, MailInput, cut, segments
from pisa.domain.visible import normalize, plain
from pisa.domain.when import build_tables, stated_instant
from pisa.logging import get_logger
from pisa.ports.sources import HistoryExpired

_log = get_logger("pisa.gmail")

BASE = GMAIL_BASE
_EMBEDDED = "message/rfc822"
_FETCH_CONCURRENCY = 4
_FETCH_PER_SECOND = 20  # messages.get costs 5 quota units; Gmail allows 250 units/s per user: stay at 100


def _header(headers: list[dict[str, Any]], name: str) -> str:
    for h in headers:
        if isinstance(h, dict) and str(h.get("name", "")).lower() == name.lower():
            return str(h.get("value", ""))
    return ""


_RFC_ID = re.compile(r"<([^<>\s]+)>")


def rfc_ids(value: str) -> tuple[str, ...]:
    """The message ids a header names (`Message-ID`, `In-Reply-To`, `References`), each without its angle
    brackets, in order. A value with no bracketed id is read as whitespace-separated bare ids."""
    found = _RFC_ID.findall(value)
    if found:
        return tuple(found)
    return tuple(t.strip("<>") for t in value.split() if t.strip("<>"))


def _addresses(value: str) -> tuple[Address, ...]:
    return tuple(Address(name or None, addr) for name, addr in getaddresses([value]) if addr)


def _decode(part: dict[str, Any]) -> str:
    data = (part.get("body") or {}).get("data")
    if not isinstance(data, str):
        return ""
    raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    charset = "utf-8"
    content_type = _header(part.get("headers") or [], "Content-Type")
    for param in content_type.split(";")[1:]:
        key, _, value = param.strip().partition("=")
        if key.lower() == "charset" and value:
            charset = value.strip('"')
    try:
        return raw.decode(charset, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _walk(part: dict[str, Any]) -> list[dict[str, Any]]:
    parts = [part]
    for child in part.get("parts") or []:
        if isinstance(child, dict):
            parts += _walk(child)
    return parts


def _walk_main(part: dict[str, Any]) -> list[dict[str, Any]]:
    """The parts that are the message's own: those inside an embedded message (a forward) are left out."""
    parts = [part]
    if str(part.get("mimeType", "")).lower() != _EMBEDDED:
        for child in part.get("parts") or []:
            if isinstance(child, dict):
                parts += _walk_main(child)
    return parts


def _flat(text: str) -> str:
    return " ".join(text.casefold().split())


def plain_body(payload: dict[str, Any], *, embedded: bool = True) -> tuple[str | None, int]:
    """The message text: text/plain if present (unless the HTML they see hides text), else text/html converted
    to text. Attachments skipped. With it, the hidden runs left out (zero-width characters, hidden HTML), a
    count only. `embedded`: the text of embedded messages (forwards) is read too."""
    plain_parts, html = [], []
    for part in _walk(payload) if embedded else _walk_main(payload):
        if part.get("filename"):
            continue
        mime = str(part.get("mimeType", "")).lower()
        if mime == "text/plain":
            plain_parts.append(_decode(part))
        elif mime == "text/html":
            html.append(_decode(part))
    shown = html_to_text("\n".join(html)) if html else None
    if plain_parts:
        text, hidden = plain(normalize("\n\n".join(plain_parts)))
        # they see the HTML. What it hides that the plain part also
        # carries would reach the model: then the HTML's visible text is what Pisa reads, and those runs are
        # counted. A hidden preheader the plain part doesn't carry is ordinary: neither read nor counted.
        carried = [t for t in shown[2] if t and _flat(t) in _flat(text)] if shown is not None else []
        if shown is not None and carried:
            text, hidden = shown[0], hidden + len(carried)
    elif shown is not None:
        text, hidden = shown[0], shown[1]
    else:
        return None, 0
    return text[:BODY_MAX_CHARS], hidden


def _forwards(payload: dict[str, Any]) -> tuple[Forward, ...]:
    """The embedded messages (`message/rfc822` parts): each one's own sender and date, text and markup."""
    found: list[Forward] = []
    for part in _walk(payload):
        if str(part.get("mimeType", "")).lower() != _EMBEDDED:
            continue
        inner = _walk(part)[1:]
        headers: list[dict[str, Any]] = part.get("headers") or next(
            (p["headers"] for p in inner if p.get("headers")), []
        )
        senders = _addresses(_header(headers, "From"))
        try:
            sent: datetime | None = parsedate_to_datetime(_header(headers, "Date"))
        except (TypeError, ValueError):
            sent = None
        texts = [
            _decode(p)
            for p in inner
            if str(p.get("mimeType", "")).lower() == "text/plain" and not p.get("filename")
        ]
        markup = [
            _decode(p)
            for p in inner
            if str(p.get("mimeType", "")).lower() == "text/html" and not p.get("filename")
        ]
        found.append(
            Forward(
                senders[0].address if senders else "",
                sent,
                plain(normalize("\n\n".join(texts)))[0] if texts else None,
                "\n".join(markup) or None,
            )
        )
    return tuple(found[:10])


def _text_of(markup: str) -> str:
    return html_to_text(markup)[0]


def header_date_reader(sent_at: datetime | None, lang: str) -> Callable[[str], bool] | None:
    """Whether a header's value is a date and a time written out whole, read in the user's language, then
    English, then every other (`domain.when.stated_instant`); None for a message with no date."""
    if sent_at is None:
        return None
    first = tuple(dict.fromkeys(t for t in (lang, "en") if t))

    def dated(value: str) -> bool:
        return stated_instant(value, sent_at=sent_at, first=first)

    return dated


_TABLES_BUILT = False


async def date_tables() -> None:
    """Every language's date table, built once per process in a thread before mail is cut, so the build (about
    5 s) never holds the event loop: the first sync after the user connects Google runs on the API's. Its
    duration is logged, timing only."""
    global _TABLES_BUILT
    if _TABLES_BUILT:
        return
    started = time.perf_counter()
    languages = await asyncio.to_thread(build_tables)
    _TABLES_BUILT = True
    _log.info("date_tables_built", languages=languages, seconds=round(time.perf_counter() - started, 1))


def cut_message(
    payload: dict[str, Any],
    text: str | None,
    owner_addresses: frozenset[str] = frozenset(),
    *,
    sent_at: datetime | None = None,
    lang: str = "",
) -> Cut | None:
    """The message without its quoted history, and the history apart: the new and the quoted/forwarded chunks
    of `segments` (`domain/mail_segments.py`). `text`: the body as `plain_body` made it; `sent_at`, the
    message's own date, and `lang`, the user's language, read a header block's date. None when the message
    has no text."""
    headers = payload.get("headers") or []
    senders = _addresses(_header(headers, "From"))
    forwards = _forwards(payload)
    html = "\n".join(
        _decode(part)
        for part in _walk_main(payload)
        if not part.get("filename") and str(part.get("mimeType", "")).lower() == "text/html"
    )
    if forwards and text is not None:
        text = plain_body(payload, embedded=False)[0]  # the forwards are chunks of their own
    if text is None and not html and not any(f.text or f.html for f in forwards):
        return None
    chunks = segments(
        MailInput(
            sender=senders[0].address if senders else "",
            owner_addresses=owner_addresses,
            replying=bool(_header(headers, "In-Reply-To") or _header(headers, "References")),
            text=text,
            html=html or None,
            forwards=forwards,
        ),
        _text_of,
        header_date_reader(sent_at, lang),
    )
    found = cut(chunks)
    return Cut(
        found.new_text[:BODY_MAX_CHARS], found.quoted[:BODY_MAX_CHARS], found.cut_version, found.chunks
    )


def pdf_parts(payload: dict[str, Any]) -> tuple[Attachment, ...]:
    """The message's PDF attachments (metadata only), at most 10."""
    found: list[Attachment] = []
    for part in _walk(payload):
        name, mime = str(part.get("filename") or ""), str(part.get("mimeType") or "")
        part_id = str(part.get("partId") or "")
        if not name or not part_id or not is_pdf(name, mime):
            continue
        size = int((part.get("body") or {}).get("size") or 0)
        found.append(
            Attachment(part_id[:40], " ".join(name.split())[:200], mime[:100] or "application/pdf", size)
        )
    return tuple(found[:10])


_CALENDAR_MIMES = frozenset({"text/calendar", "application/ics", "application/calendar"})


def calendar_parts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """The message's invitation parts: text/calendar (or an .ics file), inline or attached."""
    return [
        part
        for part in _walk(payload)
        if str(part.get("mimeType", "")).lower() in _CALENDAR_MIMES
        or str(part.get("filename") or "").lower().endswith(".ics")
    ]


def invite_uids(payload: dict[str, Any], fetched: dict[str, str] | None = None) -> tuple[str, ...]:
    """The UIDs of the invitations the message carries, from the parts Gmail sent inline and, by part id,
    those read apart (`fetched`)."""
    texts = [
        _decode(p) or (fetched or {}).get(str(p.get("partId") or ""), "") for p in calendar_parts(payload)
    ]
    return ical_uids("\n".join(texts))


def parse_message(
    body: dict[str, Any],
    fetched: dict[str, str] | None = None,
    owner_addresses: frozenset[str] = frozenset(),
    *,
    lang: str = "",
    threading: bool = True,
) -> MailMessage:
    """`threading`: the message's own Message-ID, In-Reply-To and References are kept. False for a message
    rebuilt from fields that lack them (the MCP read), whose headers are not the sender's: all three stay
    None."""
    payload = body.get("payload") or {}
    headers = payload.get("headers") or []
    own = rfc_ids(_header(headers, "Message-ID")) if threading else ()
    parent = rfc_ids(_header(headers, "In-Reply-To")) if threading else ()
    refs = rfc_ids(_header(headers, "References")) if threading else ()
    senders = _addresses(_header(headers, "From"))
    millis = int(body.get("internalDate") or 0)
    text, hidden = plain_body(payload)
    result = cut_message(
        payload,
        text,
        owner_addresses,
        sent_at=datetime.fromtimestamp(millis / 1000, tz=UTC) if millis else None,
        lang=lang,
    )
    subject, in_subject = plain(_header(headers, "Subject"))  # a subject's hidden characters
    return MailMessage(
        id=str(body["id"]),
        thread_id=str(body.get("threadId", "")),
        sender=senders[0] if senders else None,
        to=_addresses(_header(headers, "To")),
        subject=" ".join(subject.split()),
        sent_at=datetime.fromtimestamp(millis / 1000, tz=UTC),
        sent_day=date.fromisoformat(body["sentDay"]) if body.get("sentDay") else None,
        labels=tuple(str(label) for label in body.get("labelIds") or []),
        snippet=str(body.get("snippet", "")),
        body=text,
        hidden=hidden + in_subject,
        attachments=pdf_parts(payload),
        invites=invite_uids(payload, fetched),
        rfc_message_id=own[0] if own else None,
        in_reply_to=parent[0] if parent else None,
        references=refs or None,
        new_text=result.new_text if result else None,
        quoted=result.quoted if result else None,
        cut_version=result.cut_version if result else 0,
        chunks=result.chunks if result else (),
    )


class GmailSource:
    def __init__(self, api: GoogleApi, *, lang: str = "") -> None:
        self._api = api
        self._lang = lang  # the user's language: a header block's date is read in it first

    async def profile(self) -> tuple[str, str]:
        """(email address, current historyId)."""
        body = await self._api.json(f"{BASE}/profile")
        return str(body.get("emailAddress", "")), str(body.get("historyId", ""))

    async def history_point(self) -> str:
        return (await self.profile())[1]

    async def recent(
        self, *, days: int, limit: int, skip: frozenset[str] = frozenset(), fetch: int | None = None
    ) -> list[MailMessage]:
        ids: list[str] = []
        page: str | None = None
        while len(ids) < limit:
            params: dict[str, Any] = {
                "q": f"newer_than:{days}d -in:trash -in:drafts -in:chats",
                "includeSpamTrash": "true",
                "maxResults": min(500, limit - len(ids)),
            }
            if page:
                params["pageToken"] = page
            body = await self._api.json(f"{BASE}/messages", params)
            ids += [str(m["id"]) for m in body.get("messages") or [] if isinstance(m, dict) and m.get("id")]
            page = body.get("nextPageToken")
            if not page:
                break
        wanted = [i for i in ids[:limit] if i not in skip]
        return await self._fetch(wanted if fetch is None else wanted[:fetch])

    async def list_ids(self, *, days: int, older_than: int, limit: int) -> list[str]:
        """The message ids of the last `days` days older than `older_than` days: the list call alone, no
        message is fetched."""
        ids: list[str] = []
        page: str | None = None
        while len(ids) < limit:
            params: dict[str, Any] = {
                "q": f"newer_than:{days}d older_than:{older_than}d -in:trash -in:drafts -in:chats",
                "includeSpamTrash": "true",
                "maxResults": min(500, limit - len(ids)),
            }
            if page:
                params["pageToken"] = page
            body = await self._api.json(f"{BASE}/messages", params)
            ids += [str(m["id"]) for m in body.get("messages") or [] if isinstance(m, dict) and m.get("id")]
            page = body.get("nextPageToken")
            if not page:
                break
        return ids[:limit]

    async def attachment(self, message_id: str, part_id: str) -> bytes | None:
        """The bytes of one attachment, by its MIME part's id (Gmail's attachmentId changes between reads,
        so the message is read again first). None when it is gone or bigger than a bill's cap."""
        response = await self._api.get(f"{BASE}/messages/{quote(message_id, safe='')}", {"format": "full"})
        if response.status_code == 404:
            return None
        part = next(
            (p for p in _walk(response.json().get("payload") or {}) if str(p.get("partId") or "") == part_id),
            None,
        )
        if part is None:
            return None
        body = part.get("body") or {}
        if int(body.get("size") or 0) > MAX_BYTES:
            return None
        data = body.get("data")
        if not isinstance(data, str) and body.get("attachmentId"):
            got = await self._api.get(
                f"{BASE}/messages/{quote(message_id, safe='')}/attachments/"
                f"{quote(str(body['attachmentId']), safe='')}"
            )
            if got.status_code == 404:
                return None
            data = got.json().get("data")
        if not isinstance(data, str):
            return None
        raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
        return raw if len(raw) <= MAX_BYTES else None

    async def changes_since(self, history_point: str, known: frozenset[str] = frozenset()) -> MailChanges:
        added: dict[str, None] = {}
        labels: dict[str, tuple[str, ...]] = {}
        deleted: set[str] = set()
        page: str | None = None
        latest = history_point
        while True:
            params: list[tuple[str, str]] = [("startHistoryId", history_point)]
            params += [
                ("historyTypes", t) for t in ("messageAdded", "messageDeleted", "labelAdded", "labelRemoved")
            ]
            if page:
                params.append(("pageToken", page))
            response = await self._api.get(f"{BASE}/history", params)
            if response.status_code == 404:
                raise HistoryExpired(history_point)
            body = response.json()
            latest = str(body.get("historyId") or latest)
            for record in body.get("history") or []:
                for item in record.get("messagesAdded") or []:
                    added[str(item["message"]["id"])] = None
                for item in record.get("messagesDeleted") or []:
                    deleted.add(str(item["message"]["id"]))
                for key in ("labelsAdded", "labelsRemoved"):
                    for item in record.get(key) or []:
                        message = item["message"]
                        labels[str(message["id"])] = tuple(message.get("labelIds") or [])
            page = body.get("nextPageToken")
            if not page:
                break
        new = [m for m in added if m not in deleted]
        fetched = await self._fetch(new)
        fetched_ids = {m.id for m in fetched}
        return MailChanges(
            history_id=latest,
            added=tuple(fetched),
            relabelled=tuple(
                LabelChange(mid, labs)
                for mid, labs in labels.items()
                if mid not in deleted and mid not in fetched_ids
            ),
            deleted=tuple(sorted(deleted)),
        )

    async def thread(self, thread_id: str, *, skip: frozenset[str], limit: int) -> ThreadFetch:
        """The messages of the thread that Pisa does not hold: only their ids are listed first (format
        minimal), then the newest `limit` of the unknown ones are read in full. Drafts and chats are not."""
        response = await self._api.get(f"{BASE}/threads/{quote(thread_id, safe='')}", {"format": "minimal"})
        if response.status_code == 404:  # gone in the meantime
            return ThreadFetch(0)
        listed = [m for m in response.json().get("messages") or [] if isinstance(m, dict) and m.get("id")]
        real = [m for m in listed if not {"DRAFT", "CHAT"} & set(m.get("labelIds") or [])]
        wanted = [str(m["id"]) for m in real if str(m["id"]) not in skip]
        return ThreadFetch(len(real), tuple(await self._fetch(wanted[-limit:] if limit > 0 else [])))

    async def _calendar_attachments(self, message_id: str, body: dict[str, Any]) -> dict[str, str]:
        """The invitation parts Gmail did not send inline, read apart (their UIDs mark events as mailed)."""
        texts: dict[str, str] = {}
        for part in calendar_parts(body.get("payload") or {}):
            attachment = (part.get("body") or {}).get("attachmentId")
            if (part.get("body") or {}).get("data") or not attachment:
                continue
            got = await self._api.get(
                f"{BASE}/messages/{quote(message_id, safe='')}/attachments/{quote(str(attachment), safe='')}"
            )
            data = got.json().get("data") if got.status_code == 200 else None
            if isinstance(data, str):
                raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
                texts[str(part.get("partId") or "")] = raw.decode("utf-8", errors="replace")
        return texts

    async def _fetch(self, ids: list[str]) -> list[MailMessage]:
        await date_tables()  # before any message is cut: a header's date may be read in any language
        gate = asyncio.Semaphore(_FETCH_CONCURRENCY)
        pace = asyncio.Lock()  # starts at most _FETCH_PER_SECOND requests a second

        async def one(message_id: str) -> MailMessage | None:
            async with gate:
                async with pace:
                    await asyncio.sleep(1 / _FETCH_PER_SECOND)
                response = await self._api.get(f"{BASE}/messages/{message_id}", {"format": "full"})
            if response.status_code == 404:  # deleted in the meantime
                return None
            try:
                body = response.json()
                fetched = await self._calendar_attachments(message_id, body)
                # the cut is CPU work (a header's date may scan every language): off the event loop, which on
                # the first sync after the user connects Google is the API's (E1 HB-2)
                return await asyncio.to_thread(parse_message, body, fetched, lang=self._lang)
            except (KeyError, ValueError, TypeError):
                raise ConnectorError(
                    f"Gmail returned a message Pisa could not read ({message_id})."
                ) from None

        found = await asyncio.gather(*(one(i) for i in ids))
        return [m for m in found if m is not None]
