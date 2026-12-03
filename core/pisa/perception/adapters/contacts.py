"""Contacts: one vCard 4.0 card (RFC 6350) from the user's address book, as a JSContact card (RFC 9553).

The raw item is the text of one card, UTF-8 (vCard 4.0 allows no other charset); `split(raw)` cuts a file of
several cards into one text per card for the caller. The parser is structure only (RFC 6350 section 3): lines
unfolded (a line break followed by one space or tab is removed), `group.NAME;PARAM=VALUE:value` cut at the
first colon outside a quoted parameter value, names compared without case, parameter values with RFC 6868's
caret escapes, text values with section 3.4's backslash escapes, and the components of `N` and `ADR` cut at
unescaped semicolons. `BEGIN:VCARD`, `VERSION:4.0` and `END:VCARD` are required (`card_invalid`,
`card_version_unsupported`); `UID` is required (`card_uid_missing`), since it is the card's subject.

**What is kept.** Only `UID`, `KIND`, `FN`, `EMAIL`, `TEL`, `ADR`, `ORG` and `REV`, rendered into the shape
of a JSContact card: `uid`, `kind` (`individual` when absent), `updated`, `name.full`, `emails.eN.address`,
`phones.pN.number`, `addresses.aN.full` and `organizations.oN.name`, in the card's order. Everything else
(`PHOTO`, `LOGO`, `SOUND`, `KEY`, `BDAY`, `NOTE`, `X-` properties, ...) is dropped unread: no face, no voice,
no birthday reaches the store. An address's `full` is its `LABEL` parameter when it has one, else its
non-empty components in the card's order, joined by ", ". A phone number is kept as written (`tel:` URI or
text); nothing is reformatted. The part is a `rendition` (code made it from the card) and holds no byte of
the card that was not read.

**The record.** `self` when `context.own` is true (the user marked this card as their own in the signed
app), else `card`. Either way the capture is the user's act: actor `owner`, proof `device_signature` with
`context.op_id`, and every field segment is the user's (`author = owner`, `origin = structured`), outside text
because a card may have been sent by its subject.

**Times.** `REV` (basic `20261101T120000Z` or extended form, UTC) is the card's valid and captured time and
its revision; a card with none needs `context.exported` (RFC 3339), and its revision is `""`.
`context.supersedes` is the earlier revision's observation id, passed by the caller (the adapter keeps no
state). `context.book` names the address book (the source).
"""

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from pisa.catalog.models import Sense
from pisa.perception.adapters.common import (
    Json,
    Segments,
    assemble,
    iso,
    parse_time,
    placement,
    pointer_selector,
)
from pisa.perception.observation import normalise_text

JSCONTACT = "application/jscontact+json"
GENERATOR = {"agent": "code", "name": "contacts.vcard", "version": "1"}
KINDS = ("individual", "group", "org", "location")
_READ = frozenset({"UID", "KIND", "FN", "EMAIL", "TEL", "ADR", "ORG", "REV"})
_NAME = re.compile(r"^(?:[A-Za-z0-9-]+\.)?([A-Za-z0-9-]+)$")
_REV_BASIC = re.compile(r"^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z$")
_CARET = {"n": "\n", "^": "^", "'": '"'}


def split(raw: bytes) -> list[str]:
    """The cards of a vCard file, one text each (from `BEGIN:VCARD` to `END:VCARD`), in file order."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("raw_item_invalid") from None
    out: list[str] = []
    current: list[str] | None = None
    for line in _unfold(text):
        name = line.split(":", 1)[0].strip().upper()
        if name == "BEGIN" and line.split(":", 1)[-1].strip().upper() == "VCARD":
            current = [line]
        elif current is not None:
            current.append(line)
            if name == "END":
                out.append("\r\n".join(current) + "\r\n")
                current = None
    return out


def _unfold(text: str) -> list[str]:
    """RFC 6350 3.2: a line break followed by one space or tab is removed. CRLF or a bare LF ends a line."""
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        elif raw:
            lines.append(raw)
    return lines


def _param_value(value: str) -> str:
    """A parameter value: unquoted, with RFC 6868's caret escapes resolved."""
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]
    out, i = [], 0
    while i < len(value):
        if value[i] == "^" and i + 1 < len(value) and value[i + 1] in _CARET:
            out.append(_CARET[value[i + 1]])
            i += 2
        else:
            out.append(value[i])
            i += 1
    return "".join(out)


def _content_line(line: str) -> tuple[str, dict[str, str], str]:
    """(NAME upper case, parameters by upper-case name, raw value) of one unfolded content line."""
    quoted = False
    for at, ch in enumerate(line):
        if ch == '"':
            quoted = not quoted
        elif ch == ":" and not quoted:
            head, value = line[:at], line[at + 1 :]
            break
    else:
        raise ValueError("card_invalid")
    pieces, quoted, start = [], False, 0
    for at, ch in enumerate(head):
        if ch == '"':
            quoted = not quoted
        elif ch == ";" and not quoted:
            pieces.append(head[start:at])
            start = at + 1
    pieces.append(head[start:])
    m = _NAME.match(pieces[0])
    if m is None:
        raise ValueError("card_invalid")
    params: dict[str, str] = {}
    for p in pieces[1:]:
        key, _, val = p.partition("=")
        params[key.strip().upper()] = _param_value(val)
    return m.group(1).upper(), params, value


def _split_escaped(value: str, sep: str) -> list[str]:
    """`value` cut at each `sep` that no backslash escapes; the escapes are kept for `_unescape`."""
    out, cur, i = [], [], 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            cur.append(value[i : i + 2])
            i += 2
            continue
        if ch == sep:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    out.append("".join(cur))
    return out


def _unescape(value: str) -> str:
    """RFC 6350 3.4: `\\\\`, `\\,`, `\\;` and `\\n` (or `\\N`) in a text value."""
    out, i = [], 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            out.append("\n" if nxt in "nN" else nxt)
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _text(value: str) -> str:
    return normalise_text(_unescape(value)).strip()


def _address(params: Mapping[str, str], value: str) -> str:
    label = params.get("LABEL")
    if label:
        return normalise_text(label).strip()
    components = []
    for component in _split_escaped(value, ";"):
        words = [_text(x) for x in _split_escaped(component, ",")]
        joined = " ".join(w for w in words if w)
        if joined:
            components.append(joined)
    return ", ".join(components)


def _rev(value: str) -> str:
    m = _REV_BASIC.match(value.strip())
    if m is not None:
        return iso(datetime(*map(int, m.groups()), tzinfo=UTC))
    try:
        return iso(parse_time(value.strip()))
    except ValueError:
        raise ValueError("card_time_invalid") from None


def parse(text: str) -> Json:
    """One card's text -> its JSContact card (the properties this adapter reads; see the module docstring)."""
    lines = _unfold(text)
    if len(lines) < 3:
        raise ValueError("card_invalid")
    head = [_content_line(x) for x in lines]
    if head[0][0] != "BEGIN" or head[0][2].strip().upper() != "VCARD" or head[-1][0] != "END":
        raise ValueError("card_invalid")
    if head[1][0] != "VERSION":
        raise ValueError("card_invalid")
    if head[1][2].strip() != "4.0":
        raise ValueError("card_version_unsupported")
    card: Json = {"@type": "Card", "version": "1.0"}
    emails: Json = {}
    phones: Json = {}
    addresses: Json = {}
    orgs: Json = {}
    for name, params, value in head[2:-1]:
        if name not in _READ:
            continue
        if name == "UID":
            card["uid"] = _text(value)
        elif name == "KIND":
            kind = value.strip().lower()
            card["kind"] = kind if kind in KINDS else "individual"
        elif name == "FN" and "name" not in card:
            full = _text(value)
            if full:
                card["name"] = {"full": full}
        elif name == "EMAIL":
            address = _text(value)
            if address:
                emails[f"e{len(emails) + 1}"] = {"address": address}
        elif name == "TEL":
            number = _text(value)
            if number:
                phones[f"p{len(phones) + 1}"] = {"number": number}
        elif name == "ADR":
            full = _address(params, value)
            if full:
                addresses[f"a{len(addresses) + 1}"] = {"full": full}
        elif name == "ORG":
            org = _text(_split_escaped(value, ";")[0])
            if org:
                orgs[f"o{len(orgs) + 1}"] = {"name": org}
        elif name == "REV":
            card["updated"] = _rev(value)
    if not card.get("uid"):
        raise ValueError("card_uid_missing")
    card.setdefault("kind", "individual")
    for key, group in (
        ("emails", emails),
        ("phones", phones),
        ("addresses", addresses),
        ("organizations", orgs),
    ):
        if group:
            card[key] = group
    return card


# the field each kept value is at: (top-level key, the member that holds the value)
_FIELDS = (("emails", "address"), ("phones", "number"), ("addresses", "full"), ("organizations", "name"))


def contacts(raw: bytes, context: Mapping[str, Any], entry: Sense) -> Json:
    """`context`: `book`, `device`, `op_id`, and optionally `own` (this is the user's own card), `exported`
    (RFC 3339, for a card with no `REV`) and `supersedes` (see the module docstring)."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("raw_item_invalid") from None
    card = parse(text)
    when = card.get("updated") or (
        iso(parse_time(str(context["exported"]))) if context.get("exported") else None
    )
    if when is None:
        raise ValueError("card_time_missing")
    pointers = ["/uid"]
    if "name" in card:
        pointers.append("/name/full")
    for key, member in _FIELDS:
        pointers += [f"/{key}/{k}/{member}" for k in card.get(key, {})]
    segments = Segments()
    for pointer in pointers:
        segments.add("p1", "field", pointer_selector(pointer), "owner", "structured", True)
    ref: Json = {"revision": card.get("updated", "")}
    if context.get("supersedes"):
        ref["supersedes"] = context["supersedes"]
    channel, account_class = placement(entry, "app_capture", context)
    device = str(context["device"])
    part = {"id": "p1", "role": "record", "fidelity": "rendition", "media_type": JSCONTACT, "json": card}
    part["generated_by"] = dict(GENERATOR)
    return assemble(
        entry,
        channel=channel,
        account_class=account_class,
        source=f"pisa:contacts/{context['book']}",
        record="self" if context.get("own") else "card",
        subject=card["uid"],
        ref=ref,
        times={"valid": {"start": when}, "captured": when, "clock": {"basis": "device"}},
        actor={"role": "owner", "ids": [{"scheme": "device", "value": device}]},
        trust={"proof": "device_signature", "proof_ref": str(context["op_id"])},
        parts=[part],
        segments=segments.items,
        adapter=("contacts.vcard", 1),
    )
