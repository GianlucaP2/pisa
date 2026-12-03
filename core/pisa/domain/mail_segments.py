"""Cut a mail into chunks by structure alone: who wrote each chunk, and whether it is new, quoted history, a
forwarded message or a signature. Pure rules, no I/O, no dependency, and no language rule: no word of any
language is read here (`tests/test_mail_segments.py::test_no_language_rules` keeps it so).

The signals, in the order they are read:
- a `message/rfc822` part is a forward, and carries the author of its own `From`, except that the user's
  address there counts only in the user's own mail (anyone can write it): else the author is `third_party`;
- an HTML quote container (`blockquote`, a client's quote class or id) is history: `quoted` when the mail
  names a parent (`In-Reply-To` or `References`), `forwarded` when it names none;
- a line that starts with `>` is `quoted`; the one line directly above such a block (or a container) that ends
  with a colon is the client's attribution and goes with it;
- a header block a client writes above the message it replies to or forwards, without marking it (at least
  three `label: value` lines in a row, so it ends at the first blank line; two of them carrying an address,
  the message's sender and recipient; one whose value is a date and a time written out whole, the message's
  own date, by the caller's `dated`), and everything below it, is history: `quoted` when the mail names a
  parent, `forwarded` when it names none. A rule line (runs of dashes or underscores at both ends) directly
  above the block goes with it. With no `dated` (a mail with no date), no header block is looked for;
- a line that is only `--` starts the signature (RFC 3676); it ends at the first `>` block (with the
  client's attribution line directly above it) or at an unmarked header block, whichever comes first, and
  what follows is cut by the rules above: the signature is only its own lines;
- text outside all of these that PISA already holds (8-word shingles) is `quoted`, with the held chunk's
  author and reference (alignment);
- everything else is `new`, written by the sender.

Where structure is missing, the text stays `new` and the model may only demote it (V017-DESIGN 2.3).
A chunk is a paragraph: text cut at blank lines and where the origin changes, never at punctuation.

`CUT_VERSION` goes up whenever the rules change, and each stored row keeps the version that cut it, so a night
job can cut older rows again.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime

CUT_VERSION = 7
# What is read at most, so a huge mail costs no more than this to cut (E1 QC-1): four times what is kept of a
# body as text (`pisa.domain.mail.BODY_MAX_CHARS`, 8 000), and eight times that for markup, (mostly tags)
TEXT_MAX_CHARS = 32_000
MARKUP_MAX_CHARS = 256_000
TAGS_MAX = 50_000  # tags read at most from one markup (a mail of nothing but tags holds up to 85 000)
HELD_MAX_CHARS = 128_000  # what alignment reads of the chunks PISA holds
SHINGLE = 8  # words in a shingle
EXACT_MIN_CHARS = 16  # a text of fewer words is aligned only when it is a held chunk whole, and this long
HEADER_LINES = 3  # an unmarked header block: at least this many `label: value` lines in a row
HEADER_ADDRESSES = 2  # of which at least this many carry an address (a sender and a recipient)
LABEL_MAX_CHARS = 24  # a header's label: short, at most two words, no digit, no mark of an address
LABEL_MAX_WORDS = 2
HEADER_DATE_TRIES = 4  # values one text may ask `dated` about at most: a date read can scan every language

NEW, QUOTED, FORWARDED, SIGNATURE = "new", "quoted", "forwarded", "signature"
OWNER, COUNTERPART, THIRD_PARTY, UNKNOWN = "owner", "counterpart", "third_party", "unknown"

# Marks and names that are data, not words: HTML quote containers (clients' own class and id names)
_QUOTE_CLASSES = frozenset({"gmail_quote", "yahoo_quoted", "protonmail_quote", "gmail_extra"})
# an Outlook reply: its header block and everything after it is the history
_TO_END_IDS = frozenset({"divrplyfwdmsg", "appendonsend", "mail-editor-reference-message-container"})
_CLASS_TAGS = frozenset({"div", "section", "span"})
_VOID = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param"}
                  | {"source", "track", "wbr"})  # fmt: skip
_COLONS = (":", "\N{FULLWIDTH COLON}", "\N{PRESENTATION FORM FOR VERTICAL COLON}", "\N{SMALL COLON}")
_QUOTE_MARKS = " \t>"
_RULE_MARKS = "-_"  # a rule line above a header block is made of these at both ends


@dataclass(frozen=True)
class Chunk:
    """One piece of a mail: its text, who wrote it and where it stands. `source_ref` names the held item an
    aligned chunk was found in; `sent` is a forwarded part's own date; `subject` marks segment 0."""

    text: str
    author: str  # owner, counterpart, third_party, unknown
    origin: str  # new, quoted, forwarded, signature
    source_ref: str = ""
    sent: datetime | None = None
    subject: bool = False


@dataclass(frozen=True)
class Held:
    """A chunk PISA already holds for the thread, to align a mail's text against."""

    text: str
    author: str
    source_ref: str


@dataclass(frozen=True)
class Forward:
    """A `message/rfc822` part: the embedded message's sender address and date, and its text and markup."""

    sender: str
    sent: datetime | None = None
    text: str | None = None
    html: str | None = None


@dataclass(frozen=True)
class MailInput:
    """What the cutter reads of a mail. `text` is the plain body, `html` the markup of the main (not
    forwarded) parts. `replying`: the mail has an `In-Reply-To` or `References` header."""

    sender: str = ""
    owner_addresses: frozenset[str] = frozenset()
    subject: str = ""
    replying: bool = False
    text: str | None = None
    html: str | None = None
    forwards: tuple[Forward, ...] = ()
    held: tuple[Held, ...] = ()


@dataclass(frozen=True)
class Cut:
    """What the sender just wrote (`new_text`), and the history under it (`quoted`)."""

    new_text: str
    quoted: str
    cut_version: int = CUT_VERSION
    chunks: tuple["Chunk", ...] = field(default=(), compare=False)  # what the two texts were cut from


def author_of(address: str, owner_addresses: frozenset[str], item_sender: str = "") -> str:
    """The author an address stands for: an owner's address is `owner`; the item's sender, `counterpart`;
    anyone else, `third_party`. With no owner address known, nothing but `unknown` can be said."""
    who = address.strip().casefold()
    if not who or not owner_addresses:
        return UNKNOWN
    if who in {a.strip().casefold() for a in owner_addresses}:
        return OWNER
    return COUNTERPART if who == item_sender.strip().casefold() else THIRD_PARTY


# --- plain text ---------------------------------------------------------------------------------------------


def _unmark(line: str) -> str:
    return line.lstrip(_QUOTE_MARKS).rstrip()


def _header_value(line: str) -> str | None:
    """The value of a `label: value` line, or None: the label is short, starts with a letter and holds no
    digit and no mark of an address (a date or an address is a value, never a label)."""
    text = line.strip()
    at = min((i for i in (text.find(c) for c in _COLONS) if i > 0), default=-1)
    if at < 0:
        return None
    label, value = text[:at].strip(), text[at + 1 :].strip()
    if not value or not label or len(label) > LABEL_MAX_CHARS or len(label.split()) > LABEL_MAX_WORDS:
        return None
    if not label[0].isalpha() or any(ch.isdigit() or ch in "<>@" for ch in label):
        return None
    return value


def _addressed(value: str) -> bool:
    """The value carries an address: an `@` with no space on either side."""
    at = value.find("@")
    return 0 < at < len(value) - 1 and not value[at - 1].isspace() and not value[at + 1].isspace()


def _rule_line(line: str) -> bool:
    text = line.strip()
    return len(text) >= 4 and all(c in _RULE_MARKS for c in text[:2] + text[-2:])


def _history_start(lines: list[str], is_q: list[bool], dated: Callable[[str], bool]) -> tuple[int, int]:
    """Where an unmarked header block starts the history and where the block ends (line indexes), or
    `(len(lines), len(lines))` when there is none. The block is outside every `>` block and holds a value
    `dated` takes for a date and time (a contact block of addresses does not); a rule line directly above it
    (a blank line between is allowed) goes with it."""
    i, n, tries = 0, len(lines), HEADER_DATE_TRIES

    def dated_once(value: str) -> bool:
        nonlocal tries
        if tries <= 0 or _addressed(value) or not any(ch.isdigit() for ch in value):
            return False  # a date and a time are never written without a digit
        tries -= 1
        return dated(value)

    while i < n:
        j, addressed, values = i, 0, []
        while j < n and not is_q[j] and (value := _header_value(lines[j])) is not None:
            addressed += _addressed(value)
            values.append(value)
            j += 1
        if j - i >= HEADER_LINES and addressed >= HEADER_ADDRESSES and any(dated_once(v) for v in values):
            above = i - 1
            while above >= 0 and not lines[above].strip():
                above -= 1
            return (above if above >= 0 and not is_q[above] and _rule_line(lines[above]) else i), j
        i = max(j, i + 1)
    return n, n


def _starts_quote(lines: list[str], is_q: list[bool], k: int) -> bool:
    """Line `k` is in a `>` block, or is the client's attribution line directly above one."""
    return is_q[k] or (k + 1 < len(lines) and is_q[k + 1] and lines[k].rstrip().endswith(_COLONS))


def _paragraphs(
    text: str,
    origin: str,
    *,
    force: bool = False,
    history: str | None = QUOTED,
    dated: Callable[[str], bool] | None = None,
) -> list[tuple[str, str]]:
    """(text, origin) paragraphs. `origin` is the default for lines outside any `>` block; a line that starts
    with `>` is `quoted`, with its attribution line directly above; a line of only `--` and all after it is
    the signature; an unmarked header block and all after it is `history` (`quoted` in a reply, `forwarded`
    otherwise; None, or no `dated`: no header is looked for), cut by the same rules, once. `force`: every
    paragraph has `origin` (history and forwards: none of that is read)."""
    lines = text[:TEXT_MAX_CHARS].replace("\r\n", "\n").replace("\r", "\n").split("\n")
    is_q = [line.lstrip().startswith(">") for line in lines]
    out: list[tuple[str, str]] = []
    current: list[str] = []
    current_origin = origin
    end, block_end = (
        (len(lines), len(lines))
        if force or history is None or dated is None
        else _history_start(lines, is_q, dated)
    )
    below = (  # the header block, then what is under it: history, whatever the default above it
        [
            *_paragraphs("\n".join(lines[end:block_end]), history, force=True),
            *_paragraphs("\n".join(lines[block_end:]), history, history=None),
        ]
        if history is not None and end < len(lines)
        else []
    )

    def flush() -> None:
        body = "\n".join(current).strip()
        if body:
            out.append((body, current_origin))
        current.clear()

    for i, line in enumerate(lines[:end]):
        if not force and not is_q[i] and line.rstrip() == "--":
            flush()
            stop = next((k for k in range(i + 1, end) if _starts_quote(lines, is_q, k)), end)
            rest = "\n".join(lines[i + 1 : stop]).strip()
            if rest:
                out.append((rest, SIGNATURE))
            if stop < end:  # a `>` block under the signature: the same rules, outside any signature
                out += _paragraphs("\n".join(lines[stop:end]), origin, history=None)
            return out + below
        where = origin
        if force:
            piece = _unmark(line) if is_q[i] else line.strip()
        elif is_q[i]:
            piece, where = _unmark(line), QUOTED
        elif i + 1 < len(lines) and is_q[i + 1] and line.rstrip().endswith(_COLONS):
            piece, where = line.strip(), QUOTED  # the client's attribution line
        else:
            piece = line.strip()
        if not piece:  # a blank line, or a bare `>`, separates paragraphs
            flush()
            continue
        if where != current_origin:
            flush()
            current_origin = where
        current.append(piece)
    flush()
    return out + below


# --- HTML ---------------------------------------------------------------------------------------------------


def _tags(markup: str) -> Iterator[tuple[int, int, bool, str, str]]:
    """(start, end, closing, name, attributes) of each tag, in one pass. Stops at a tag that never ends."""
    n, i = len(markup), 0
    while True:
        i = markup.find("<", i)
        if i < 0:
            return
        j = i + 1
        closing = j < n and markup[j] == "/"
        j += closing
        if j >= n or not markup[j].isalpha():
            i += 1
            continue
        k = j
        while k < n and (markup[k].isalnum() or markup[k] in ":-"):
            k += 1
        quote = ""
        e = k
        while e < n:
            c = markup[e]
            if quote:
                quote = "" if c == quote else quote
            elif c in "\"'":
                quote = c
            elif c == ">":
                break
            e += 1
        if e >= n:
            return
        yield i, e + 1, closing, markup[j:k].lower(), markup[k:e]
        i = e + 1


def _attr(attrs: str, name: str) -> str:
    """The value of one attribute, lower-cased ("" if absent). One pass, quotes honoured."""
    n, i = len(attrs), 0
    while i < n:
        while i < n and (attrs[i].isspace() or attrs[i] == "/"):
            i += 1
        start = i
        while i < n and not attrs[i].isspace() and attrs[i] not in "=/":
            i += 1
        key = attrs[start:i].lower()
        while i < n and attrs[i].isspace():
            i += 1
        value = ""
        if i < n and attrs[i] == "=":
            i += 1
            while i < n and attrs[i].isspace():
                i += 1
            if i < n and attrs[i] in "\"'":
                close = attrs.find(attrs[i], i + 1)
                close = n if close < 0 else close
                value, i = attrs[i + 1 : close], close + 1
            else:
                start = i
                while i < n and not attrs[i].isspace():
                    i += 1
                value = attrs[start:i]
        if key == name:
            return value.lower()
        if i == start and not key:
            i += 1  # no progress: a stray character
    return ""


def _opens_quote(name: str, attrs: str) -> str | None:
    """The kind of quote the element opens: "block", "end" (the history to the end of the mail) or None."""
    if name == "blockquote":
        return "block"
    if _attr(attrs, "id") in _TO_END_IDS:
        return "end"
    if name in _CLASS_TAGS and _QUOTE_CLASSES & set(_attr(attrs, "class").split()):
        return "block"
    return None


def html_pieces(markup: str) -> list[tuple[str, bool]]:
    """The markup in order as (piece, is_quote). A `blockquote` or a client's quote block is one quote piece,
    nested ones inside it; an Outlook reply header takes everything after it; a block left open runs to the
    end."""
    markup = markup[:MARKUP_MAX_CHARS]
    stack: list[tuple[str, int, bool]] = []  # (tag name, where it starts, is the quote's root)
    open_names: dict[str, int] = {}  # tag name -> how many are in the stack: a close tag of none is skipped
    spans: list[tuple[int, int]] = []
    inside = False  # an outer quote block is open: the ones inside it are part of it
    for read, (start, end, closing, name, attrs) in enumerate(_tags(markup)):
        if read >= TAGS_MAX:
            break
        if not closing:
            if name in _VOID or attrs.rstrip().endswith("/"):
                continue
            kind = None if inside else _opens_quote(name, attrs)
            if kind == "end":
                spans.append((start, len(markup)))
                stack.clear()
                break
            root = kind == "block"
            stack.append((name, start, root))
            open_names[name] = open_names.get(name, 0) + 1
            inside = inside or root
        elif open_names.get(name):  # a close tag that matches nothing open costs nothing
            for depth in range(len(stack) - 1, -1, -1):
                if stack[depth][0] == name:
                    _, begin, root = stack[depth]
                    for popped, _, _ in stack[depth:]:
                        open_names[popped] -= 1
                    del stack[depth:]
                    if root:
                        spans.append((begin, end))
                        inside = False
                    break
    for _, begin, root in stack:  # a quote block left open runs to the end
        if root:
            spans.append((begin, len(markup)))
            break
    pieces: list[tuple[str, bool]] = []
    at = 0
    for start, end in sorted(spans):
        if start < at:
            continue
        if start > at:
            pieces.append((markup[at:start], False))
        pieces.append((markup[start:end], True))
        at = end
    if at < len(markup):
        pieces.append((markup[at:], False))
    return pieces


# --- alignment ----------------------------------------------------------------------------------------------


def _words(text: str) -> list[str]:
    return text.casefold().split()


class _Alignment:
    """The held chunks' shingles: where a text's 8-word runs are found, it is something PISA holds."""

    def __init__(self, held: tuple[Held, ...]) -> None:
        self._shingles: dict[tuple[str, ...], Held] = {}
        self._whole: dict[str, Held] = {}
        budget = HELD_MAX_CHARS
        for h in held:
            if budget <= 0:
                break
            words = _words(h.text[:budget])
            budget -= len(h.text)
            if len(words) >= SHINGLE:
                for i in range(len(words) - SHINGLE + 1):
                    self._shingles.setdefault(tuple(words[i : i + SHINGLE]), h)
            elif sum(map(len, words)) + len(words) - 1 >= EXACT_MIN_CHARS:
                self._whole.setdefault(" ".join(words), h)

    def find(self, text: str) -> Held | None:
        words = _words(text)
        if len(words) < SHINGLE:
            return self._whole.get(" ".join(words)) if self._whole else None
        total = len(words) - SHINGLE + 1
        hits, first = 0, None
        for i in range(total):
            h = self._shingles.get(tuple(words[i : i + SHINGLE]))
            if h is not None:
                hits += 1
                first = first or h
        return first if hits * 2 >= total else None


# --- the cutter ---------------------------------------------------------------------------------------------


def _text_chunks(
    text: str,
    origin: str,
    author: str,
    sent: datetime | None = None,
    *,
    force: bool = False,
    history: str = QUOTED,
    dated: Callable[[str], bool] | None = None,
) -> list[Chunk]:
    """Chunks of one text. Only what is `new` or a signature is the sender's: quoted history (and what an
    unmarked header block starts, `history`) has no known author until alignment, and a forward's is its own
    `From`'s (`force`: all of it is `origin`)."""
    return [
        Chunk(body, author if force or found in (NEW, SIGNATURE) else UNKNOWN, found, "", sent)
        for body, found in _paragraphs(text, origin, force=force, history=history, dated=dated)
    ]


def _html_chunks(
    markup: str,
    to_text: Callable[[str], str],
    quote_origin: str,
    author: str,
    dated: Callable[[str], bool] | None = None,
) -> list[Chunk]:
    pieces = html_pieces(markup)
    texts = [to_text(piece) if piece.strip() else "" for piece, _ in pieces]
    # the attribution line outside the container (a line ending with a colon directly above it) goes with it
    for i in range(len(pieces) - 1):
        lines = texts[i].rstrip().split("\n")
        if not pieces[i][1] and pieces[i + 1][1] and lines[-1].rstrip().endswith(_COLONS):
            texts[i + 1] = lines[-1].strip() + "\n" + texts[i + 1]
            texts[i] = "\n".join(lines[:-1])
    out: list[Chunk] = []
    for (_, quote), text in zip(pieces, texts, strict=True):
        out += (
            _text_chunks(text, quote_origin, UNKNOWN, force=True)
            if quote
            else _text_chunks(text, NEW, author, history=quote_origin, dated=dated)
        )
    return out


def segments(
    mail: MailInput,
    to_text: Callable[[str], str] | None = None,
    dated: Callable[[str], bool] | None = None,
) -> list[Chunk]:
    """The chunks of a mail, the subject first (segment 0). `to_text` turns markup into text (the adapter's
    own converter); with none, the markup is not read. `dated` says whether a header's value is a date and a
    time written out whole (the adapter's own date reader, against the mail's date); with none, no unmarked
    header block is looked for."""
    sender = author_of(mail.sender, mail.owner_addresses, mail.sender)
    quote_origin = QUOTED if mail.replying else FORWARDED
    chunks: list[Chunk] = []
    subject = " ".join(mail.subject.split())
    if subject:  # a reply's subject repeats the thread's: it is history; a new thread's is the sender's
        chunks.append(Chunk(subject, UNKNOWN if mail.replying else sender, QUOTED if mail.replying else NEW,
                            subject=True))  # fmt: skip
    if to_text and mail.html and any(quote for _, quote in html_pieces(mail.html)):
        chunks += _html_chunks(mail.html, to_text, quote_origin, sender, dated)
    elif mail.text is not None:
        chunks += _text_chunks(mail.text, NEW, sender, history=quote_origin, dated=dated)
    elif to_text and mail.html:
        chunks += _html_chunks(mail.html, to_text, quote_origin, sender, dated)
    for fwd in mail.forwards:
        body = (
            fwd.text
            if fwd.text is not None
            else to_text(fwd.html[:MARKUP_MAX_CHARS])
            if to_text and fwd.html
            else ""
        )
        who = author_of(fwd.sender, mail.owner_addresses, mail.sender)
        if who == OWNER and sender != OWNER:
            who = THIRD_PARTY  # the inner `From` is the forwarder's claim: only the user's own mail vouches
        chunks += _text_chunks(body, FORWARDED, who, fwd.sent, force=True)
    return _align(chunks, mail.held) if mail.held else chunks


def _align(chunks: list[Chunk], held: tuple[Held, ...]) -> list[Chunk]:
    """A new or quoted chunk whose text PISA holds is `quoted`, by the held chunk's author, from its item."""
    held_index = _Alignment(held)
    out = []
    for c in chunks:
        if c.origin in (NEW, QUOTED):
            found = held_index.find(c.text)
            if found is not None:
                c = Chunk(c.text, found.author, QUOTED, found.source_ref, c.sent, c.subject)
        out.append(c)
    return out


# --- what intake reads today --------------------------------------------------------------------------------


def cut(chunks: list[Chunk]) -> Cut:
    """The new text (paragraphs written now, the subject and signature left out) and the history apart (quoted
    and forwarded chunks), each paragraph on its own."""
    new = [c.text for c in chunks if c.origin == NEW and not c.subject]
    old = [c.text for c in chunks if c.origin in (QUOTED, FORWARDED) and not c.subject]
    return Cut("\n\n".join(new), "\n\n".join(old), chunks=tuple(chunks))


def cut_plain(text: str) -> Cut:
    """The cut of a message that is plain text only."""
    return cut(segments(MailInput(text=text)))
