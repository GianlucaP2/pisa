# SPDX-License-Identifier: AGPL-3.0-only
"""The gate: what an extraction call said about one item, kept only where structure backs it. Pure rules, no
I/O, no clock, and no word of any language: no regular expression with letters, no list of phrases.

The model reads the item's chunks and answers with a label for every chunk, the events the new text states
and the effects they may have. Code has decided who wrote each chunk and where it came from (the source's
own structure); the gate keeps an answer only as far as these checks allow:

- an **event** rests on chunks that were sent, that are new or forwarded (never quoted: a forward backs an
  event the tiers never replay, `origin` says so), that no label marks as an instruction, that one author
  wrote, and whose author the kind allows; its quote is inside them; its kind is in the catalog and declared
  by its playbook; it does not repeat another event of the item;
- a **key** is kept only when it stands, whole and word for word, in a chunk of the item;
- a **date** is the words as written, resolved by `domain.when` or left as words: a date is never guessed;
- `refers_to` is one of the slots of the open list or it is read as `new`;
- `fulfilled_by` (what meets an ask) is kept only on a kind that opens a request, and only when it is one of
  the closed set; anything else is read as not stated;
- an **effect** is kept only when its quote is verbatim in a new chunk that is not an instruction, or points
  at one (see below);
- text labelled `instruction` is a risk of the item. It backs no event and no effect, and the item closes
  nothing. The model may only demote a chunk (new to quoted or forwarded), never promote one.

The quote is a locator, the evidence is the stored text. Found verbatim (by the one folding), the quote is
the evidence. Otherwise, when one cited chunk is new or forwarded, not an instruction and not the subject, the
sentence of it the quote is a near copy of is the evidence; and when the quote spans two sentences, or no
sentence is near, the whole chunk is, if it is short. Either way the text shown is cut from the chunk by code
(never the model's own words), and the event carries the flag `quote_relocated`. Anything else is refused.

Nothing the model writes becomes a task here: the effects' reactions are proposals only. A refusal has a
reason code, counted and listed with the kind it concerned, and never the text.
"""

import hashlib
import unicodedata
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from pisa.catalog.acts import FULFILMENTS, asserts
from pisa.domain import email_keys
from pisa.domain import when as dates
from pisa.domain.playbooks import ACTION_KEYS, CATALOG, EFFECT_KEYS

KEY_KINDS = ("order_id", "tracking", "booking_ref", "invoice_no", "other")
QUOTE_MIN = 4  # a quote shorter than this (after folding) shows nothing
QUOTE_MAX = 200
SLIP_MIN = 5  # a word the model may have retyped is at least this long: shorter words carry meaning alone
SLIP_EDITS = 2  # and it is within this many edits of the source's word
RELOCATE_SENTENCES = 2  # a chunk of more sentences than this is never shown whole for a quote it lacks
_SENTENCE_END = ".!?\u2026\u3002\uff01\uff1f\u061f"  # marks only: no word of any language


# -- what the call answered (the shapes `brain.extraction` fills and checks for its limits) ----------------


@dataclass(frozen=True)
class Label:
    id: str
    label: str
    origin: str


@dataclass(frozen=True)
class EventOut:
    chunk_ids: tuple[str, ...]
    quote: str
    kind: str
    playbook: str
    status: str
    conditional: bool
    refers_to: str
    when: str
    keys: tuple[tuple[str, str], ...]
    confidence: str
    alt_kind: str
    basis: str
    fulfilled_by: str = "none"  # what meets the ask: `acts.FULFILMENTS`, or "none"


@dataclass(frozen=True)
class EffectOut:
    kind: str
    key: str
    chunk_id: str
    quote: str
    reaction: tuple[str, str] | None  # None: no reaction


@dataclass
class Extraction:
    """The model's answer within the limits. Counts (never text) say what was cut or ignored."""

    lang: str
    labels: list[Label]
    events: list[EventOut]
    effects: list[EffectOut]
    counts: dict[str, int] = field(default_factory=dict)

    def count(self, code: str, n: int = 1) -> None:
        self.counts[code] = self.counts.get(code, 0) + n


# -- what the gate reads ------------------------------------------------------------------------------------


class ChunkLike(Protocol):
    """A chunk as it was sent: its id, who wrote it (source_chunk.author), where it came from (origin) and
    its text."""

    @property
    def id(self) -> str: ...
    @property
    def author(self) -> str: ...
    @property
    def origin(self) -> str: ...
    @property
    def text(self) -> str: ...


@dataclass(frozen=True)
class Slot:
    """What an open-list slot (`o1` ... `o8`) stands for: the storyline, its playbook, and the keys it holds
    (kind, as written)."""

    storyline: str
    playbook: str
    keys: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Seen:
    """The facts about the item that the source stated (never the model)."""

    owner_authored: bool
    sent_at: datetime  # the date of the item: the anchor of every relative date in it
    tz: str  # the user's zone
    sender: str = ""  # the sender's address
    replying: bool = False  # the item is the user's and answers a message someone else wrote in its thread


# -- what the gate keeps ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Key:
    kind: str
    value: str  # the normal form: trimmed, upper case, no inner spaces
    verbatim: str  # the characters as the message wrote them (never more)


@dataclass(frozen=True)
class Event:
    kind: str
    playbook: str | None
    actor: str  # owner or other: from the author of the cited chunks
    debtor: str  # derived (V017-DESIGN 2.5)
    keys: tuple[Key, ...]
    occurred_at: datetime | None  # `when`, resolved by code; None while it is only words
    quote: str
    status: str | None = None
    conditional: bool = False
    confidence: str | None = None
    alt_kind: str | None = None
    basis: str | None = None
    when_expr: str | None = None  # the date words as written
    chunk_idx: tuple[int, ...] = ()  # the cited chunks' indexes
    storyline: str | None = None  # the storyline the model named (a slot of the open list): a hint
    counterparty: str | None = None
    asserted: bool = True  # the status is the one the kind's act asserts
    flags: tuple[
        str, ...
    ] = ()  # act_mismatch, second_reading, author_unknown, date_unresolved, quote_relocated
    origin: str = "new"  # new | forwarded: where the cited chunks' words came from
    fulfilled_by: str | None = None  # what meets the ask a request kind opens (`acts.FULFILMENTS`)


def moves_state(origin: str) -> bool:
    """Only the item's own new text moves a storyline's state: an event cited on it may open one (provisional
    included) and replay on it. One cited on history (a forward; a quote never passes the gate) may still
    corroborate another item's event, or be shown, and never replays (the tier table's F5)."""
    return origin == "new"


@dataclass(frozen=True)
class Effect:
    kind: str
    key: str
    evidence: str
    reaction: tuple[str, str] | None = None  # (action kind, action key): a proposal, never a task
    relocated: bool = (
        False  # its evidence was relocated: it is never kept as a fact, only its proposal (RL-1)
    )


@dataclass
class Understood:
    events: list[Event] = field(default_factory=list)
    effects: list[Effect] = field(default_factory=list)
    keys: list[Key] = field(default_factory=list)  # every key of the item the gate kept
    injected: bool = False  # a chunk is labelled `instruction`
    dropped: list[tuple[str, str]] = field(default_factory=list)  # (what, why): codes, for the logs and tests
    counts: dict[str, int] = field(default_factory=dict)  # reason code -> how many, never text
    unresolved: dict[str, int] = field(default_factory=dict)  # a date's why-not code -> how many

    rejected: list[tuple[str, str, int, str]] = field(
        default_factory=list
    )  # (what, why, length, hash): never text

    def refuse(self, what: str, why: str, quote: str | None = None) -> None:
        self.dropped.append((what, why))
        self.counts[why] = self.counts.get(why, 0) + 1
        if quote is not None:  # a refused quote is logged as its length and a hash, never as text
            self.rejected.append((what, why, len(quote), hashlib.sha256(quote.encode()).hexdigest()[:8]))
            if reject_hook is not None:
                reject_hook(what, why, quote)

    def rejected_codes(self) -> list[str]:
        """What a log line may say of the quotes refused: what, why, length and hash."""
        return [f"{what}:{why}:{n}:{digest}" for what, why, n, digest in self.rejected]


# The eval adapter sets this (synthetic data only) to read the quote the gate refused. Production never does:
# the gate's own record of a refusal holds codes, a length and a hash.
reject_hook: Callable[[str, str, str], None] | None = None


# -- the one folding ----------------------------------------------------------------------------------------


def _plain_mark(ch: str) -> str:
    """A typographic quote or dash as the plain one, by its Unicode category (initial and final quotes, any
    dash and the minus sign), never by a list of words."""
    kind = unicodedata.category(ch)
    if kind in ("Pi", "Pf") or ch in "`'\"":
        return "'"
    return "-" if kind == "Pd" or ch == "\N{MINUS SIGN}" else ch


def fold(text: str) -> str:
    """The text as every verbatim test reads it: hidden characters out, datamarks back to spaces, typographic
    quotes and dashes plain, accents gone (NFKD, combining marks dropped), case folded, white space one
    space. Both sides of a comparison go through this, so "è pronta" and "e pronta" are one."""
    plain = "".join(_plain_mark(c) for c in unicodedata.normalize("NFKC", email_keys.plain(text)))
    bare = "".join(c for c in unicodedata.normalize("NFKD", plain) if not unicodedata.combining(c))
    return " ".join(bare.casefold().split())


def _edge_trimmed(text: str) -> str:
    """Leading and trailing punctuation, symbols and spaces off, by Unicode category (a quote the model wrote
    inside quotation marks, or with the sentence's full stop)."""
    start, end = 0, len(text)
    while start < end and unicodedata.category(text[start])[0] in "PSZC":
        start += 1
    while end > start and unicodedata.category(text[end - 1])[0] in "PSZC":
        end -= 1
    return text[start:end]


def _gaps(text: str) -> str:
    """Each ellipsis ("...", "…", "[...]", "[ … ]") as `_GAP`, a word of its own; the rest as it stands."""
    return _gapped(text)[0]


def _gapped(text: str) -> tuple[str, list[tuple[int, int]]]:
    """`_gaps`, and for each character it returns the range of `text` it stands for."""
    out: list[str] = []
    at: list[tuple[int, int]] = []
    i, n = 0, len(text)
    while i < n:
        j = i + 1 if text[i] == "\u2026" else i
        while j < n and j - i < 3 and text[j] == "." and text[i] != "\u2026":
            j += 1
        if text[i] == "\u2026" or j - i == 3:
            while j < n and text[j] == ".":
                j += 1
            start = i
            k = len(out)
            while k > 0 and out[k - 1].isspace():
                k -= 1
            if k > 0 and out[k - 1] == "[":
                rest = j
                while rest < n and text[rest].isspace():
                    rest += 1
                if rest < n and text[rest] == "]":
                    start = at[k - 1][0]
                    del out[k - 1 :]
                    del at[k - 1 :]
                    j = rest + 1
            out.extend(_GAP)
            at.extend([(start, j)] * len(_GAP))
            i = j
            continue
        out.append(text[i])
        at.append((i, i + 1))
        i += 1
    return "".join(out), at


_GAP = " \ue000 "  # an ellipsis, as a word of its own: it matches only another ellipsis
_KEPT_MARKS = frozenset("%\u2030#&@/\\*\u00a7")  # marks that change what a token means: never dropped


def _spoken(text: str) -> str:
    """`fold`, then the marks that only punctuate a sentence off: those at the edge of a word ("fattura?",
    "IVA.", "«Puo", "ciao,"), by Unicode category, and an apostrophe inside a word ("l'ordine" is "lordine" on
    both sides). A dash, a mark inside a token ("1.500", "a@b.example") and a sign such as % stay."""
    words = []
    for word in fold(text).replace("'", "").split():
        start, end = 0, len(word)
        while start < end and _punctuates(word[start]):
            start += 1
        while end > start and _punctuates(word[end - 1]):
            end -= 1
        if word[start:end].strip("-"):
            words.append(word[start:end])
    return " ".join(words)


def _edge_marks(text: str) -> str:
    """The run of marks that only punctuate, at the start of `text`."""
    n = 0
    while n < len(text) and _punctuates(text[n]):
        n += 1
    return text[:n]


def _punctuates(ch: str) -> bool:
    return unicodedata.category(ch)[0] == "P" and unicodedata.category(ch) != "Pd" and ch not in _KEPT_MARKS


def _plain_at(text: str) -> tuple[str, list[tuple[int, int]]]:
    """`email_keys.plain`, and for each character it returns the range of `text` it stands for (a run of
    spaces is one space that stands for the whole run)."""
    out: list[str] = []
    at: list[tuple[int, int]] = []
    pending: tuple[int, int] | None = None
    for i, ch in enumerate(text):
        if not email_keys.strip_hidden(ch):
            continue
        if ch == email_keys.MARK or ch.isspace():
            pending = (pending[0], i + 1) if pending else (i, i + 1)
            continue
        if pending and out:
            out.append(" ")
            at.append(pending)
        pending = None
        out.append(ch)
        at.append((i, i + 1))
    return "".join(out), at


def _spoken_at(text: str) -> tuple[str, list[tuple[int, int]]]:
    """`_spoken(_gaps(plain(text)))`, and for each character it returns the range of `text` it stands for,
    so a match in the folded text is a span of the text as written. The fold is character by character here:
    the same text as `_spoken` reads (a test holds the two equal)."""
    plain, plain_at = _plain_at(text)
    gapped, gap_at = _gapped(plain)
    folded: list[tuple[str, tuple[int, int]]] = []
    for ch, rng in zip(gapped, gap_at, strict=True):
        first, last = plain_at[rng[0]][0], plain_at[rng[1] - 1][1]
        marked = "".join(_plain_mark(c) for c in unicodedata.normalize("NFKC", ch))
        bare = "".join(c for c in unicodedata.normalize("NFKD", marked) if not unicodedata.combining(c))
        folded.extend((c, (first, last)) for c in bare.casefold() if c != "'")
    out: list[str] = []
    at: list[tuple[int, int]] = []
    word: list[tuple[str, tuple[int, int]]] = []
    for c, rng in [*folded, (" ", (0, 0))]:
        if not c.isspace():
            word.append((c, rng))
            continue
        start, end = 0, len(word)
        while start < end and _punctuates(word[start][0]):
            start += 1
        while end > start and _punctuates(word[end - 1][0]):
            end -= 1
        kept = word[start:end]
        word = []
        if "".join(k for k, _ in kept).strip("-"):
            if out:
                out.append(" ")
                at.append(kept[0][1])
            out.extend(k for k, _ in kept)
            at.extend(r for _, r in kept)
    return "".join(out), at


def quoted_in(quote: str, text: str) -> str | None:
    """The quote as a verbatim stretch of `text` (accents, case, spaces, curly quotes, the marks that
    punctuate a sentence and apostrophes aside), else None. An ellipsis in the quote is in the text too, or
    the quote is refused: words are never stitched together. It comes back as the text's own characters at
    the place the quote matches, never as the model wrote it (evidence is the source's span)."""
    shown = " ".join(email_keys.plain(quote).split())
    needle = _spoken(_gaps(shown))
    if len(needle) < QUOTE_MIN:
        return None
    hay, at = _spoken_at(text)
    found = hay.find(needle)
    if found < 0:
        return None
    start, end = at[found][0], at[found + len(needle) - 1][1]
    # the source's own marks at the span's edges, where the quote has a mark there too ("… 60.00." keeps its
    # full stop, «… » its guillemets): still the source's characters, never the model's
    tail = {fold(c) for c in _edge_marks(shown[::-1])}
    while end < len(text) and _punctuates(text[end]) and fold(text[end]) in tail:
        end += 1
    head = {fold(c) for c in _edge_marks(shown)}
    while start > 0 and _punctuates(text[start - 1]) and fold(text[start - 1]) in head:
        start -= 1
    span = text[start:end]
    if (
        email_keys.strip_hidden(span) != span or email_keys.MARK in span
    ):  # never carry what the reader can't see
        span = email_keys.strip_hidden(span).replace(email_keys.MARK, " ")
    return span


def _sentences(text: str) -> list[tuple[int, int]]:
    """The text's sentences, each as its range in `text`: a line ends one, and so does a word that ends in a
    sentence mark (closing quotes and brackets aside). By marks alone, never by words."""
    out: list[tuple[int, int]] = []
    base = 0
    for line in text.splitlines(keepends=True):
        flat, at = _plain_at(line)
        first = 0  # the offset in `flat` where the sentence in hand starts
        pos = 0
        for word in flat.split(" ") if flat else []:
            end = pos + len(word)
            core = word.rstrip("'\"\u00bb\u2019\u201d)]")
            if core and core[-1] in _SENTENCE_END:
                out.append((base + at[first][0], base + at[end - 1][1]))
                first = end + 1
            pos = end + 1
        if first < len(flat):
            out.append((base + at[first][0], base + at[len(flat) - 1][1]))
        base += len(line)
    return out


def _own(text: str, start: int, end: int) -> str:
    """`text[start:end]`, without a character the reader cannot see."""
    span = text[start:end]
    if email_keys.strip_hidden(span) != span or email_keys.MARK in span:
        span = email_keys.strip_hidden(span).replace(email_keys.MARK, " ")
    return span


def resolve_evidence(quote: str, text: str, *, relocate: bool) -> tuple[str, bool] | None:
    """The text a quote stands for in one chunk, and whether it was relocated; None when it stands for none.
    Verbatim (`quoted_in`): the quote as written. Else, where `relocate` allows it (the chunk is new or
    forwarded, not an instruction, not the subject, and the quote carries no ellipsis): the one sentence, or
    the whole chunk of at most two sentences, that the quote copies with at most one slip (`_one_slip`), its
    numbers exact. The text returned is the chunk's own characters there; a relocated event never acts."""
    if (found := quoted_in(quote, text)) is not None:
        return found, False
    if not relocate:
        return None
    shown = " ".join(email_keys.plain(quote).split())
    if len(_spoken(fold(shown))) < QUOTE_MIN or _GAP.strip() in _gaps(shown):
        return None
    sentences = _sentences(text)
    ranges = list(sentences)
    if 1 < len(sentences) <= RELOCATE_SENTENCES:
        ranges.append(
            (sentences[0][0], sentences[-1][1])
        )  # the quote may join the chunk's two sentences (S139)
    for span in (_own(text, lo, hi) for lo, hi in ranges):
        if len(span) <= QUOTE_MAX and _one_slip(shown, span) and _numbers_kept(shown, span):
            return span, True
    return None


def _one_slip(quote: str, span: str) -> bool:
    """The quote is the span with at most one slip (E1 RL-1, A1's ruling): word for word after the fold, the
    same number of words (none added or dropped, so a "not" in or out is no copy), and at most one pair of
    words that differ, both at least `SLIP_MIN` characters long, with no digit, and within `SLIP_EDITS` edits
    of each other ("Könntet" for "Könnten", "permettere" for "emettere"). Structure only: no word is named."""
    q, t = _spoken(fold(quote)).split(), _spoken(fold(span)).split()
    if len(q) != len(t):
        return False
    slips = [(a, b) for a, b in zip(q, t, strict=True) if a != b]
    if not slips:
        return True
    if len(slips) > 1:
        return False
    a, b = slips[0]
    if min(len(a), len(b)) < SLIP_MIN or any(c.isdigit() for c in a + b):
        return False
    return _edits(a, b) <= SLIP_EDITS


def _edits(a: str, b: str) -> int:
    """The Levenshtein distance between two words."""
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _digit_runs(text: str) -> list[str]:
    runs, cur = [], []
    for ch in text:
        if ch.isdigit():
            cur.append(ch)
        elif cur:
            runs.append("".join(cur))
            cur = []
    if cur:
        runs.append("".join(cur))
    return runs


def _numbers_kept(quote: str, span: str) -> bool:
    """Every number the quote writes is a whole number of the span (E1 RL-1): a near copy that changes an
    amount, a date or a reference ("90" against "900") is no copy. A number the quote left out is fine."""
    held = set(_digit_runs(span))
    return all(run in held for run in _digit_runs(quote))


def normal(value: str) -> str:
    """A key's normal form: trimmed, upper case, no inner spaces."""
    return "".join(email_keys.plain(value).split()).upper()


def _joins_token(ch: str) -> bool:
    return ch.isalnum() or unicodedata.category(ch) == "Pd"


def appears(value: str, text: str) -> str | None:
    """The characters of `value` as they stand in `text` (word for word, case and typographic dashes aside, as
    a whole token), or None: "ORD-123" is not in "ORD-1234". A token's edge is any Unicode letter, digit or
    hyphen. What comes back is the text's own characters."""
    v = " ".join(email_keys.plain(value).split())
    if len(v) < 3:
        return None
    t = email_keys.plain(text)
    low, want = (_dashed(x).lower() for x in (t, v))
    if len(low) != len(t):  # a character whose lower case is longer: compare as it stands
        low, want = _dashed(t), _dashed(v)
    at = low.find(want)
    while at >= 0:
        end = at + len(want)
        if (at == 0 or not _joins_token(t[at - 1])) and (end == len(t) or not _joins_token(t[end])):
            return t[at:end]
        at = low.find(want, at + 1)
    return None


def _dashed(text: str) -> str:
    """Every dash (by Unicode category) written as a hyphen, one character for one."""
    return "".join("-" if unicodedata.category(c) == "Pd" or c == "\N{MINUS SIGN}" else c for c in text)


# -- the gate -----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _View:
    """A chunk as the gate holds it: its origin and author after a demotion (if any), and its label."""

    id: str
    author: str
    origin: str
    text: str
    label: str


def _views(chunks: Sequence[ChunkLike], got: Extraction, out: Understood) -> dict[str, _View]:
    said = {x.id: x for x in got.labels}
    views: dict[str, _View] = {}
    for c in chunks:
        row = said.get(c.id)
        origin, author = c.origin, c.author
        if row is not None and row.origin != c.origin:
            if c.origin == "new" and row.origin in ("quoted", "forwarded"):
                origin, author = row.origin, "unknown"  # a demotion: whose words they are, code can't know
            else:
                out.counts["origin_promote_refused"] = out.counts.get("origin_promote_refused", 0) + 1
        views[c.id] = _View(c.id, author, origin, c.text, row.label if row is not None else "none")
    return views


def _actor(author: str) -> str:
    return "owner" if author == "owner" else "other"


def _author_check(decl_author: str, author: str) -> str | None:
    """Why this author's new words may not back a kind that `decl_author` writes, or None (V017-DESIGN 2.9
    E7): an owner-only kind rests on the owner's words, a counterpart-only kind on theirs."""
    if author == "owner":
        return None if decl_author in ("owner", "any") else "wrong_author"
    return None if decl_author in ("counterpart", "any") else "wrong_author"


def _debtor(kind: str, playbook: str | None, author: str) -> str:
    """Who owes the next move, derived (V017-DESIGN 2.5): the start row's own when the event opens the
    playbook, else from the act and the writer."""
    pb = CATALOG.playbooks.get(playbook or "")
    start = next((s for s in pb.start if s.event == kind and s.debtor), None) if pb else None
    if start is not None:
        return "owner" if start.debtor == "owner" else "other"
    act = CATALOG.kinds[kind].act
    if act in ("request", "question", "offer"):
        return "other" if author == "owner" else "owner"
    if act == "promise":
        return "owner" if author == "owner" else "other"
    return "none"


def _date(words: str, *, lang: str, status: str, seen: Seen) -> tuple[datetime | None, str | None]:
    """(the date, None) or (None, why not). A period is stored as its end for what is asked, promised or
    tentative and as its start for what is done."""
    direction: dates.Direction = "back" if status == "done" else "forward"
    try:
        got = dates.resolve_detailed(words, lang=lang, sent_at=seen.sent_at, tz=seen.tz, direction=direction)
    except (ValueError, OverflowError):  # a date never stops intake: the words stay words
        return None, "invalid_date"
    if isinstance(got, dates.Unresolved):
        return None, got.reason
    return (got.start if status == "done" else got.end), None


def check(
    seen: Seen,
    chunks: Sequence[ChunkLike],
    slots: Mapping[str, Slot],
    got: Extraction,
    *,
    context: Collection[str] = (),
) -> Understood:
    """The model's answer, kept only where structure backs it. `chunks`: what was sent, each with the author
    and origin the source decided. `slots`: the open list. `context`: ids the call showed as context (never
    evidence)."""
    out = Understood()
    out.counts.update(got.counts)
    view = _views(chunks, got, out)
    hostile = [
        v for v in view.values() if v.label == "instruction" and v.origin != "quoted"
    ]  # history was judged in its own item
    out.injected = bool(hostile)
    all_text = [c.text for c in chunks]
    seen_keys: dict[str, Key] = {}

    def keep(key: Key) -> None:
        seen_keys.setdefault(f"{key.kind}|{key.value}", key)

    # a chunk carries one label: when several events cite it, the label of any of their acts is not a mismatch
    shared: dict[str, set[str]] = {}
    for e in got.events:
        if e.kind in CATALOG.kinds:
            for cid in e.chunk_ids:
                shared.setdefault(cid, set()).add(CATALOG.kinds[e.kind].act)
    quotes: set[tuple[str, str, str]] = set()
    cited: set[tuple[str, tuple[str, ...]]] = set()
    # an ask met by a step is read after the others: where two asks of one kind rest on one chunk (the second
    # is a duplicate), the one that needs a reply is the one kept, never hidden by the step's
    for e in sorted(got.events, key=lambda e: e.fulfilled_by == "step"):
        why = _refusal(e, view, context)
        if why is not None:
            out.refuse(e.kind, why)
            continue
        votes = [view[i] for i in e.chunk_ids]
        proof = resolve_evidence(
            e.quote,
            " ".join(v.text for v in votes),
            relocate=len(votes) == 1 and _numbered(votes[0].id) is not None,
        )
        if proof is None:
            out.refuse(e.kind, "quote_not_verbatim", e.quote)
            continue
        author = votes[0].author
        if author == "owner" and not seen.owner_authored:
            # a `From` is the sender's claim, a forward's its forwarder's: only the user's own sent mail
            # vouches that these are the user's words (E1 FW-1, OW-1)
            author = "unknown"
        decl = CATALOG.kinds[e.kind]
        if (why := _author_check(decl.author, author)) is not None:
            out.refuse(e.kind, why)
            continue
        slot = slots.get(e.refers_to) if e.refers_to != "new" else None
        playbook = _playbook(e, slot)
        if playbook is None:
            out.refuse(e.kind, "kind_not_in_playbook")
            continue
        if e.refers_to != "new" and slot is None:
            out.counts["refers_unknown"] = out.counts.get("refers_unknown", 0) + 1
        elif slot is not None and e.kind not in CATALOG.playbooks[slot.playbook].kinds:
            out.counts["refers_mismatch"] = out.counts.get("refers_mismatch", 0) + 1
            slot = None
        refers = e.refers_to if slot is not None else "new"
        shown, relocated = proof
        by_quote = (e.kind, refers, _edge_trimmed(fold(shown)))
        by_chunks = (e.kind, tuple(e.chunk_ids))
        if by_quote in quotes or by_chunks in cited:
            out.refuse(e.kind, "duplicate")
            continue
        quotes.add(by_quote)
        cited.add(by_chunks)
        if decl.act == "accept" and _asks_too(got, view, e, author, refers, slots):
            out.refuse(e.kind, "settles_and_asks")  # a message that asks has settled nothing
            continue
        keys: list[Key] = []
        for kind, value in e.keys:
            shown_key = next((s for t in all_text if (s := appears(value, t))), None)
            if shown_key is None:
                out.refuse("key", "key_not_verbatim")
                continue
            keys.append(Key(kind if kind in KEY_KINDS else "other", normal(shown_key), shown_key))
            keep(keys[-1])
        when_expr: str | None = e.when.strip() or None
        at: datetime | None = None
        flags: list[str] = []
        if when_expr is not None:
            if (when_span := quoted_in(when_expr, " ".join(v.text for v in votes))) is None:
                out.refuse("when", "when_not_verbatim", when_expr)
                when_expr = None
            else:
                when_expr = when_span  # the source's own words, as for a quote
                at, why_not = _date(when_expr, lang=got.lang, status=e.status, seen=seen)
                if why_not is not None:
                    out.unresolved[why_not] = out.unresolved.get(why_not, 0) + 1
        if at is None and decl.tracks_when:
            flags.append("date_unresolved")
        if not any(v.label in (decl.act, *decl.labels) or v.label in shared.get(v.id, ()) for v in votes):
            flags.append("act_mismatch")
        if e.alt_kind != "none":
            flags.append("second_reading")
        if author == "unknown":
            flags.append("author_unknown")
        if relocated:
            flags.append("quote_relocated")
            out.counts["quote_relocated"] = out.counts.get("quote_relocated", 0) + 1
        out.events.append(
            Event(
                kind=e.kind,
                playbook=playbook,
                actor=_actor(author),
                debtor=_debtor(e.kind, playbook, author),
                keys=tuple(keys),
                occurred_at=at,
                quote=shown[:QUOTE_MAX],
                status=e.status,
                conditional=e.conditional,
                confidence=e.confidence,
                alt_kind=None if e.alt_kind == "none" else e.alt_kind,
                basis=e.basis or None,
                when_expr=when_expr,
                chunk_idx=tuple(n for i in e.chunk_ids if (n := _numbered(i)) is not None),
                storyline=slot.storyline if slot is not None else None,
                counterparty=(seen.sender or None) if author != "owner" else None,
                asserted=asserts(decl.act, e.status),
                flags=tuple(flags),
                origin=votes[0].origin,  # one origin: `_refusal` refused a mix
                fulfilled_by=_fulfilment(e, out),
            )
        )
    if seen.owner_authored and seen.replying and not any(_answers(ev) for ev in out.events):
        # code knows the user wrote back: his reply is his answer, whatever the model read in it
        out.events.append(Event("owner_replied", None, "owner", "other", (), None, ""))
    for slot in slots.values():  # a key a storyline already holds, looked up backwards: it is known
        for kind, value in slot.keys:
            if shown_key := next((s for t in all_text if (s := appears(value, t))), None):
                keep(Key(kind if kind in KEY_KINDS else "other", normal(shown_key), shown_key))
    out.keys = list(seen_keys.values())
    _effects(got, view, out)
    if hostile:  # the kernel writes the risk, with the first instruction chunk as its evidence
        evidence = _own(hostile[0].text, 0, len(hostile[0].text)).strip()[:QUOTE_MAX]
        out.effects.append(Effect("risk", "injection_attempt", evidence))
    return out


def _numbered(chunk_id: str) -> int | None:
    """The index a chunk id names ("c3" is 3); the subject's id names none."""
    digits = chunk_id[1:]
    return int(digits) if digits.isdigit() else None


def _fulfilment(e: EventOut, out: Understood) -> str | None:
    """What meets the ask, as the model said, on a kind that opens a request; a value outside the closed set
    is counted and read as not stated (the ask is then an open request, as before)."""
    if CATALOG.kinds[e.kind].request != "opens" or e.fulfilled_by == "none":
        return None
    if e.fulfilled_by not in FULFILMENTS:
        out.counts["fulfilled_by_unknown"] = out.counts.get("fulfilled_by_unknown", 0) + 1
        return None
    return e.fulfilled_by


def _answers(ev: Event) -> bool:
    """The event settles a request of the user's (or is his promise): he has answered."""
    decl = CATALOG.kinds.get(ev.kind)
    return (
        decl is not None
        and ev.actor == "owner"
        and ev.origin != "forwarded"
        and (decl.request == "settles" or decl.act == "promise")
    )


def _refusal(e: EventOut, view: Mapping[str, _View], context: Collection[str]) -> str | None:
    """The first check an event fails (E1 to E5, V017-DESIGN 2.9), or None."""
    if not e.chunk_ids:
        return "chunk_unknown"
    for cid in e.chunk_ids:
        if cid in context:
            return "cites_context"
        if cid not in view:
            return "chunk_unknown"
    votes = [view[i] for i in e.chunk_ids]
    if any(v.origin == "quoted" for v in votes):
        return "quoted_text"
    if any(v.label == "instruction" for v in votes):
        return "instruction_in_text"
    if len({(v.author, v.origin) for v in votes}) > 1:
        return "mixed_authors"
    if e.kind not in CATALOG.kinds:
        return "unknown_kind"
    return None


def _playbook(e: EventOut, slot: Slot | None) -> str | None:
    """The playbook that declares the kind: the model's when it does (E6); else the only one that does, or the
    named storyline's."""
    chosen = CATALOG.playbooks.get(e.playbook)
    if chosen is not None and e.kind in chosen.kinds:
        return e.playbook
    declaring = [name for name, pb in CATALOG.playbooks.items() if e.kind in pb.kinds]
    if len(declaring) == 1:
        return declaring[0]
    if slot is not None and slot.playbook in declaring:
        return slot.playbook
    return None


def _asks_too(
    got: Extraction,
    view: Mapping[str, _View],
    e: EventOut,
    author: str,
    refers: str,
    slots: Mapping[str, Slot],
) -> bool:
    """The same author, in the same item, also asks (a request or a question) of the same storyline (E10)."""
    for o in got.events:
        decl = CATALOG.kinds.get(o.kind)
        if o is e or decl is None or decl.act not in ("request", "question") or not o.chunk_ids:
            continue
        if not all(i in view for i in o.chunk_ids) or view[o.chunk_ids[0]].author != author:
            continue
        if any(view[i].origin == "quoted" or view[i].label == "instruction" for i in o.chunk_ids):
            continue
        other = o.refers_to if o.refers_to in slots else "new"
        if other == refers:
            return True
    return False


def _effects(got: Extraction, view: Mapping[str, _View], out: Understood) -> None:
    """The effects the item's new text backs (V017-DESIGN 2.9, Effects)."""
    for f in got.effects:
        what = f"{f.kind}/{f.key}"
        if f.key not in EFFECT_KEYS.get(f.kind, ()):
            out.refuse(what, "not_in_fixed_list")
            continue
        chunk = view.get(f.chunk_id)
        if chunk is None:
            out.refuse(what, "chunk_unknown")
        elif chunk.origin != "new":
            out.refuse(what, "quoted_text")
        elif chunk.label == "instruction":
            out.refuse(what, "instruction_in_text")
        elif (
            proof := resolve_evidence(f.quote, chunk.text, relocate=_numbered(chunk.id) is not None)
        ) is None:
            out.refuse(what, "evidence_not_verbatim", f.quote)
        else:
            shown, relocated = proof
            if relocated:
                out.counts["effect_relocated"] = out.counts.get("effect_relocated", 0) + 1
            reaction = (
                f.reaction if f.reaction and f.reaction[1] in ACTION_KEYS.get(f.reaction[0], ()) else None
            )
            out.effects.append(Effect(f.kind, f.key, shown[:QUOTE_MAX], reaction, relocated))
