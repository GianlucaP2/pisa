"""Mail: an RFC 5322 message in the JMAP `Email` shape (spec 2.3 a and f).

Parts: `p1` the subject; `p2` the body (the message's text/plain, else a rendition of its HTML with
`generated_by`); each attachment a `source` blob part with `parent` the body; a PDF's text layer read with
`pypdf` as a `rendition` part with `derived_from`. A part's `lang` is the one language its `Content-Language`
header names (RFC 3282), else the message's; a list of several, or none, leaves it untagged.

Segments: the subject (`whole`), then the body cut by `pisa.domain.mail_segments.segments` (reused as it is).
Its chunks are paragraphs; each is located in the body part by its lines, so a selector is an exact span of
the body (code points, end excluded; for a quoted paragraph the span includes the `>` marks, so it can be
longer than the chunk's own text). The cut reads a header block's date with the connector's
`domain.when.stated_instant`, against the message's own `Date` (no held chunks at M0: no alignment).

`outside` is true unless the capture is the user's own sent mail (`context.folder == "sent"` and the sender is
one of `context.owner_addresses`: `proof = account_sent`) and the chunk is new text. A PDF's text is outside
text in every case (the owner did not type it).

**Channel.** `context.channel` is the channel the copy came through (`google_api`, `imap_owned`, `jmap_owned`,
`apple_mail_local`, `takeout_import`, `ms_graph`, `ms_imap`); when the context names none it is `google_api`,
the channel whose data keeps the most rules, so that a copy is never labelled freer than it is. This adapter
is the one mail core for every channel: a channel's own collector only fetches bytes and says which it is.
`context.account_class` is `personal` unless the context says `work`, which is refused
(`account_class_disabled`) until the catalog enables it.

**A carrier's mail.** `context.carrier_domains` lists the mail domains of the carriers the user's courier
sources declare (or the catalog does). A mail whose sender's domain is one of them, or a subdomain of one, is
the carrier's: a third party to the user's matters, never their counterpart. Its actor is `third_party`,
and so is the author of every span the sender wrote (`counterpart` in the cut). This is structure only: the
sender's domain against a declared list, never the mail's words.

**Authenticated domains** (A1's ruling b; `adapters.authres` has the rules and the RFC text).
`context.auth_servers` names the receiving servers whose `Authentication-Results` headers (RFC 8601) the
user's own mailbox writes; a header from any other server (a sender can forge one) is not read. Only an
**aligned** pass counts: a `dkim=pass` result's `header.d`, or an `spf=pass` result's `smtp.mailfrom` domain,
whose Organizational Domain is the `From` domain's (RFC 7489 3.1, relaxed mode, by the bundled Public Suffix
List: `perception.domains`). Each is
kept as `dkim:<domain>` or `spf:<domain>`, separated by spaces, in `trust.proof_ref` of a mail that is not
the user's own (its proof stays `none`, its trust `outside`); when the server's header holds no aligned pass
(a failure, `none`, a pass for another domain), `proof_ref` is `unaligned`; with no header of the server, it
is absent. Structure only: the header's method, result and property names, never its comments, reasons or
any word of the mail. The store reads them to tell the matter's own party from a sender that only looks like
it (`store.party`).

**Recipients.** A mail gets one more part, last, of role `header`: `json` `{"to": [...], "cc": [...],
"bcc": [...]}`, the addr-specs of each field (only the fields that hold one), never a display name, never one
of the user's own addresses. It has no segment, so no reader sees it. The user's own sent mail (`proof =
account_sent`) keeps `To`, `Cc` and `Bcc`: the store reads it as the user's own word of whom they wrote to
(`store.party`, source i). Any other mail keeps `To` and `Cc` only (never `Bcc`, nothing else of the headers):
the store reads them to tell an address a reply-all carried over from the user's own recipient (PA-1).

**Scan readings.** `context.readings` holds one reading per page of a scanned PDF attachment (its text layer
is empty): `attachment` (the file name), `page`, `kind` (`scene_text`), `text`, `partial`, `score` and
`engine`. Each becomes a `scene_text` description, `fidelity = "reading"`, of that attachment's `page=`
segment (the reading's `region` is the whole page and is not kept).
"""

import email
import hashlib
import io
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import datetime
from email import policy
from email.message import EmailMessage, Message
from email.utils import getaddresses, parsedate_to_datetime
from typing import Any

import pypdf

from pisa.catalog.models import Sense
from pisa.domain.html_text import html_to_text
from pisa.domain.mail_segments import COUNTERPART, THIRD_PARTY, Chunk, MailInput, author_of, segments
from pisa.domain.when import stated_instant
from pisa.perception.adapters import authres
from pisa.perception.adapters.common import (
    Json,
    Segments,
    assemble,
    iso,
    page_selector,
    placement,
    text_selector,
)
from pisa.perception.observation import normalise_text

PDF_MAX_PAGES = 50
DEFAULT_CHANNEL = "google_api"
_MARKS = " \t>"


def _dated(sent_at: datetime | None, lang: str, own: str | None = None) -> Callable[[str], bool] | None:
    """Whether a header's value is a date and a time written out whole (`domain.when.stated_instant`, read in
    the user's language, the message's own (`Content-Language`), then English, then every other); None for a
    message with no date."""
    if sent_at is None:
        return None
    first = tuple(dict.fromkeys(t for t in (lang, own, "en") if t))
    return lambda value: stated_instant(value, sent_at=sent_at, first=first)


def _content_language(part: Message, default: str | None = None) -> str | None:
    """The one language a part's `Content-Language` header (RFC 3282) names, else `default` (the message's).
    A list of several, or a value that is not a BCP 47 tag's shape (letters and digits in hyphen-separated
    subtags, a primary of two or three letters), names none: the part stays untagged."""
    value = part.get("Content-Language")
    if value is None:
        return default
    tags = [t.strip() for t in str(value).split(",") if t.strip()]
    if len(tags) != 1:
        return None
    subtags = tags[0].split("-")
    if not (2 <= len(subtags[0]) <= 3 and subtags[0].isascii() and subtags[0].isalpha()):
        return None
    if not all(x and len(x) <= 8 and x.isascii() and x.isalnum() for x in subtags[1:]):
        return None
    return tags[0]


def _leaves(msg: Message, number: str = "") -> Iterator[tuple[str, Message]]:
    """The leaf parts with their IMAP-style numbers (`1`, `1.2`, `2`...); an embedded message is a leaf."""
    if msg.is_multipart() and msg.get_content_type() != "message/rfc822":
        for i, child in enumerate(msg.iter_parts(), 1):  # type: ignore[attr-defined]
            yield from _leaves(child, f"{number}.{i}" if number else str(i))
    else:
        yield number or "1", msg


def _payload(part: Message) -> bytes:
    data = part.get_payload(decode=True)
    return data if isinstance(data, bytes) else b""


def _text_of_part(part: Message) -> str:
    try:
        return str(part.get_content())  # type: ignore[attr-defined]
    except (LookupError, UnicodeError, ValueError):
        return _payload(part).decode("utf-8", "replace")


def _to_text(markup: str) -> str:
    return normalise_text(html_to_text(markup)[0])


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _lines(body: str) -> list[tuple[int, str]]:
    out, pos = [], 0
    for line in body.split("\n"):
        out.append((pos, line))
        pos += len(line) + 1
    return out


def _norm(line: str) -> str:
    return line.lstrip(_MARKS).strip()


def _locate(body: str, chunks: list[Chunk]) -> list[tuple[Chunk, int, int]]:
    """Each chunk with its span in `body`, in order. A chunk is a run of body lines (its `>` marks and the
    white space around its lines dropped); one that cannot be found is left out."""
    lines = _lines(body)
    norms = [_norm(line) for _, line in lines]
    found: list[tuple[Chunk, int, int]] = []
    cursor = 0
    for chunk in chunks:
        want = [_norm(x) for x in chunk.text.split("\n")]
        k = len(want)
        hit = next(
            (
                i
                for start in (cursor, 0)
                for i in range(start, len(lines) - k + 1)
                if norms[i : i + k] == want
            ),
            None,
        )
        if hit is None:
            at = body.find(chunk.text, lines[cursor][0] if cursor < len(lines) else 0)
            if at < 0 or not chunk.text:
                continue
            found.append((chunk, at, at + len(chunk.text)))
            continue
        first_pos, first = lines[hit]
        last_pos, last = lines[hit + k - 1]
        start = first_pos + len(first) - len(first.lstrip(_MARKS).lstrip())
        end = last_pos + len(last.rstrip())
        found.append((chunk, start, end))
        cursor = hit + k
    return found


def _header(msg: EmailMessage, name: str) -> str:
    value = msg.get(name)
    return " ".join(str(value).split()) if value is not None else ""


def _pdf(data: bytes) -> tuple[str, int]:
    """The text layer (pages joined by a line feed) and the page count; ("", 0) when unreadable."""
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        pages = reader.pages[:PDF_MAX_PAGES]
        return normalise_text("\n".join(page.extract_text() or "" for page in pages)), len(pages)
    except Exception:  # a damaged file counts as a scan with no text layer, whatever pypdf raises
        return "", 0


def _is_carrier(address: str, domains: Iterable[str]) -> bool:
    """Whether the sender's domain is one of the declared carrier domains, or a subdomain of one."""
    if "@" not in address:
        return False
    domain = address.rsplit("@", 1)[1].strip().casefold()
    declared = {str(d).strip().casefold().lstrip("@") for d in domains}
    return any(domain == d or domain.endswith("." + d) for d in declared if d)


def _reading(number: int, reading: Mapping[str, Any], pages_of: Mapping[str, Mapping[int, str]]) -> Json:
    """The description for one scan reading of the context: a `scene_text` reading of an attachment's page."""
    if reading["kind"] != "scene_text":
        raise ValueError("reading_kind_unknown")
    name = reading.get("attachment")
    if name is None and len(pages_of) == 1:
        name = next(iter(pages_of))
    target = pages_of.get(str(name), {}).get(reading["page"]) if name is not None else None
    if target is None:
        raise ValueError("reading_unresolved")
    engine = reading["engine"]
    description: Json = {
        "id": f"d{number}",
        "segment": target,
        "kind": "scene_text",
        "fidelity": "reading",
        "text": reading["text"],
        "generated_by": {"agent": "device", "name": engine["name"], "version": engine["version"]},
    }
    if reading.get("partial"):
        description["partial"] = True
    if "score" in reading:
        description["score"] = reading["score"]
    return description


def _recipients(msg: EmailMessage, owners: frozenset[str], fields: tuple[str, ...]) -> Json:
    """The addresses a mail is sent to (`fields` of `To`, `Cc`, `Bcc`; RFC 5322 3.6.3), each field's
    addr-specs in order without repeats and without the user's own: never a display name."""
    out: Json = {}
    for field in fields:
        seen: list[str] = []
        for _, addr in getaddresses([_header(msg, field)]):
            addr = addr.strip()
            if "@" in addr and addr.casefold() not in owners and addr not in seen:
                seen.append(addr)
        if seen:
            out[field.lower()] = seen
    return out


def mail(raw: bytes, context: Mapping[str, Any], entry: Sense) -> Json:
    """`context`: `account`, `owner_addresses`, `folder` (`inbox` or `sent`), and optionally `lang` (the
    user's language, for a header block's date), `channel`, `account_class`, `carrier_domains`,
    `auth_servers` and `readings` (see the module docstring)."""
    channel, account_class = placement(entry, str(context.get("channel", DEFAULT_CHANNEL)), context)
    msg = email.message_from_bytes(raw, policy=policy.default)
    assert isinstance(msg, EmailMessage)
    account = context["account"]
    owners = frozenset(a.strip().casefold() for a in context.get("owner_addresses", ()))
    sender = getaddresses([_header(msg, "From")])
    name, address = sender[0] if sender else ("", "")
    try:
        sent_at = parsedate_to_datetime(_header(msg, "Date"))
    except (TypeError, ValueError):
        raise ValueError("mail_date_invalid") from None
    captured = iso(sent_at)
    own = context.get("folder") == "sent" and address.strip().casefold() in owners
    carrier = not own and _is_carrier(address, context.get("carrier_domains", ()))

    def party(who: str) -> str:
        return THIRD_PARTY if carrier and who == COUNTERPART else who

    author = party(author_of(address, owners, address))
    references = _header(msg, "References").split()
    in_reply_to = _header(msg, "In-Reply-To")
    subject_text = " ".join(_header(msg, "Subject").split())
    subject_text = normalise_text(subject_text)

    leaves = list(_leaves(msg))
    main = [
        (n, p)
        for n, p in leaves
        if p.get_content_maintype() == "text"
        and p.get_content_disposition() != "attachment"
        and not p.get_filename()
    ]
    plain = [(n, _text_of_part(p)) for n, p in main if p.get_content_subtype() == "plain"]
    markup = [(n, _text_of_part(p)) for n, p in main if p.get_content_subtype() == "html"]
    plain_text = "\n\n".join(t for _, t in plain)
    message_lang = _content_language(msg)
    parts: list[Json] = [{"id": "p1", "role": "subject", "fidelity": "source", "text": subject_text}]
    if message_lang:
        parts[0]["lang"] = message_lang
    cut_input = MailInput(
        sender=address,
        owner_addresses=owners,
        subject=subject_text,
        replying=bool(in_reply_to or references),
    )
    body_id = ""
    body = ""
    body_lang: str | None = None
    if plain_text.strip():
        body = normalise_text(plain_text)
        parts.append(
            {"id": "p2", "role": "body", "fidelity": "source", "source_part": plain[0][0], "text": body}
        )
        body_lang = _content_language(next(p for n, p in main if n == plain[0][0]), message_lang)
        cut_input = MailInput(**{**cut_input.__dict__, "text": body})
    elif markup:
        html = "\n".join(t for _, t in markup)
        body = _to_text(html)
        parts.append(
            {
                "id": "p2",
                "role": "body",
                "fidelity": "rendition",
                "source_part": markup[0][0],
                "generated_by": {
                    "agent": "code",
                    "name": "mail.html_to_text",
                    "version": "1",
                    "input": _digest(html.encode("utf-8")),
                },
                "text": body,
            }
        )
        cut_input = MailInput(**{**cut_input.__dict__, "html": html})
    if body:
        body_id = "p2"
        if not plain_text.strip():
            body_lang = _content_language(next(p for n, p in main if n == markup[0][0]), message_lang)
        if body_lang:
            parts[1]["lang"] = body_lang

    chunks = segments(cut_input, _to_text, _dated(sent_at, str(context.get("lang", "")), message_lang))
    segs = Segments()
    for chunk, start, end in _locate(body, [c for c in chunks if not c.subject]) if body_id else []:
        segs.add(
            body_id,
            "block" if "\n" in chunk.text else "sentence",
            text_selector(start, end),
            party(chunk.author),
            chunk.origin,
            not (own and chunk.origin == "new"),
        )
    # The subject goes first: its segment id is s1 (ids are local and sequential).
    ordered = Segments()
    if subject_text:
        subject_chunk = next((c for c in chunks if c.subject), None)
        ordered.add(
            "p1",
            "whole",
            text_selector(0, len(subject_text)),
            party(subject_chunk.author) if subject_chunk else author,
            subject_chunk.origin if subject_chunk else "new",
            not (own and (subject_chunk is None or subject_chunk.origin == "new")),
        )
    for seg in segs.items:
        ordered.add(seg["part"], seg["kind"], seg["selector"], seg["author"], seg["origin"], seg["outside"])

    pages_of: dict[str, dict[int, str]] = {}  # attachment name -> page number -> its segment id
    for number, part in leaves:
        is_main = any(number == n for n, _ in main)
        if is_main:
            continue
        data = _payload(part)
        pid = f"p{len(parts) + 1}"
        attached: Json = {
            "id": pid,
            "role": "inline" if part.get_content_disposition() == "inline" else "attachment",
            "fidelity": "source",
            "source_part": number,
            "blob": {"mediaType": part.get_content_type(), "digest": _digest(data), "size": len(data)},
        }
        if body_id:
            attached["parent"] = body_id
        if part.get_filename():
            attached["name"] = str(part.get_filename())
        parts.append(attached)
        if part.get_content_type() != "application/pdf":
            continue
        layer, pages = _pdf(data)
        if layer.strip():
            rid = f"p{len(parts) + 1}"
            parts.append(
                {
                    "id": rid,
                    "role": "rendition",
                    "fidelity": "rendition",
                    "derived_from": pid,
                    "generated_by": {
                        "agent": "code",
                        "name": "pdf.text_layer",
                        "version": "1",
                        "input": _digest(data),
                    },
                    "text": layer,
                }
            )
            pos = 0
            for line in layer.split("\n"):
                if line.strip():
                    ordered.add(
                        rid, "sentence", text_selector(pos, pos + len(line.rstrip())), author, "new", True
                    )
                pos += len(line) + 1
        for n in range(1, pages + 1):
            page = ordered.add(pid, "page", page_selector(n), author, "new", True)
            pages_of.setdefault(str(part.get_filename() or ""), {}).setdefault(n, page)

    descriptions = [_reading(i, r, pages_of) for i, r in enumerate(context.get("readings", ()), 1)]
    sent_to = _recipients(msg, owners, ("To", "Cc", "Bcc") if own else ("To", "Cc"))
    if sent_to:  # whom the mail went to (an inbound mail's own `Bcc` is never seen), a part with no segment
        parts.append(
            {"id": f"p{len(parts) + 1}", "role": "header", "fidelity": "source", "json": sent_to,
             "media_type": "application/json"}
        )  # fmt: skip

    ids: list[Json] = []
    if address:
        ids = [{"scheme": "mailto", "value": address}]
        if "@" in address:
            ids.append({"scheme": "domain", "value": address.rsplit("@", 1)[1]})
    actor: Json = {"role": "owner" if own else party(COUNTERPART)}
    if ids:
        actor["ids"] = ids
    if name:
        actor["name"] = name
    ref: Json = {"revision": ""}
    if references:
        ref["thread"] = references[0]
    elif context.get("thread_ref"):  # a transport with no RFC headers names the thread itself
        ref["thread"] = str(context["thread_ref"])
    if in_reply_to:
        ref["parent"] = in_reply_to
    trust: Json = {"proof": "account_sent", "proof_ref": account} if own else {"proof": "none"}
    if not own:
        values = [str(v) for v in msg.get_all("Authentication-Results") or ()]
        auth = authres.read(values, context.get("auth_servers", ()), address)
        if auth is not None:
            trust["proof_ref"] = auth
    return assemble(
        entry,
        channel=channel,
        account_class=account_class,
        source=f"pisa:mail/{account}",
        record="message",
        subject=_header(msg, "Message-ID"),
        ref=ref,
        times={"valid": {"start": captured}, "captured": captured, "clock": {"basis": "header"}},
        actor=actor,
        trust=trust,
        parts=parts,
        segments=ordered.items,
        descriptions=descriptions,
        adapter=("mail.jmap_shape", 1),
    )
