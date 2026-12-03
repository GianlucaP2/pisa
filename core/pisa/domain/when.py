# SPDX-License-Identifier: AGPL-3.0-only
"""Dates by code: a date expression as written in a mail or a message, resolved with ICU's CLDR data.

`resolve(expr, lang=..., sent_at=..., tz=...)` gives a `Resolved` or None. The rule is exact or nothing: the
expression resolves only when every token of it is understood, so a vague or surprising phrase stays a phrase
and a date is never guessed.

The module has no word of any language. For a locale it asks ICU to format every meaning in a closed set
(relative days, this/next/last weekdays and units, "in N units" and "N units ago" with N in digits or words,
weekday and month names, ordinals, AM/PM, day periods, the literal glue of the locale's own date and time
patterns) and keeps what comes back in a table. An expression is cut into tokens by ICU's word breaker and
read against that table and against digit shapes. No regular expression is used.

Choices, all of them stated here because the words alone do not decide them:

- Day zone. "Today", "tomorrow" and every other relative day count from the local date of `sent_at` in the
  user's zone `tz`, not from the date in the sender's own offset. A mail sent at 23:50 by someone in another
  offset, and read as the user's 05:50 the next morning, has "tomorrow" meaning the day after the user's date.
  The cost is a day of error in the rare case where the sender and the user are on different calendar dates;
  the gain is one rule that needs no header the source may not have. A caller that has the sender's offset can
  pass `sent_at` already converted and the same rule gives the sender's day.
- Right after midnight. "Tomorrow" at 00:30 local is the date after the 00:30 date. It is not the date the
  sender probably still had in mind; the rule above is applied as written.
- Clock times are wall time in `tz`. A wall time that does not exist (the hour skipped when the clocks go
  forward) does not resolve. A wall time that happens twice (when they go back) is the first one. "In two
  hours" is elapsed time, not wall time, so it is right across a change.
- Weekdays. A bare weekday looks forward to the first such day strictly after the anchor's day, or back to
  the latest on or before it (`direction`). "Next Friday" is the first Friday strictly after the anchor's day
  (said on a Friday, it is seven days on); "this Friday" is the first on or after it; "last Friday" is the
  latest strictly before it. A weekday written with a date must agree with it.
- Periods. "Next week", "this month", "last year" resolve to the period: `start` its first moment, `end` the
  first moment after it. Weeks begin on the locale's first day of the week.
- A time with no date is its next occurrence in the direction: today if still ahead of `sent_at`, else the
  next day.
- A number alone, a range, a recurrence, a holiday, a day period alone, "end of the month" and anything
  anchored on another event do not resolve. Nor does a result more than two years from the anchor.
- A numeric date whose reading depends on the region ("4/3/2026" in English) does not resolve unless the
  expression has a region (`lang="en-GB"`) or the day is too large to be a month.

The words ICU does not give (a leading article, "by", "at the latest") are not read: they make the expression
unresolved, which is why the extraction asks for the date words alone.
"""

import threading
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from functools import cache, lru_cache
from importlib import import_module
from typing import Any, Literal
from zoneinfo import ZoneInfo

icu: Any = import_module("icu")  # PyICU has no type stubs

type _Breaker = Any
type _Locale = Any

Precision = Literal["instant", "day", "week", "month", "year"]
Direction = Literal["forward", "back"]

# the why of an unresolved expression: a code, never the text
Reason = Literal[
    "empty",
    "unknown_language",
    "extra_words",
    "ambiguous_numeric",
    "invalid_date",
    "weekday_mismatch",
    "bare_number",
    "conflict",
    "nonexistent_time",
    "out_of_range",
    "too_long",
]

# An expression of more characters than this does not resolve: a date is a few words, and what is longer is
# prose or an attack on the reader (a run of thousands of digits).
EXPR_MAX_CHARS = 120

_MAX_YEARS = 2
_NUMBERS = range(1, 100)


@dataclass(frozen=True)
class Resolved:
    """`start` is the first moment; `end` the first moment after it (equal to `start` for an instant). Both
    are aware datetimes in the user's zone."""

    start: datetime
    end: datetime
    precision: Precision


@dataclass(frozen=True)
class Unresolved:
    reason: Reason


class _Stop(Exception):
    def __init__(self, reason: Reason) -> None:
        super().__init__(reason)
        self.reason: Reason = reason


# --- tokens -----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Tok:
    kind: Literal["w", "n", "s"]  # word, number, symbol
    text: str
    val: int
    digits: int
    space: bool  # whitespace before it

    @property
    def key(self) -> str | int:
        return self.val if self.kind == "n" else self.text


def _segments(text: str, breaker: _Breaker) -> Iterator[tuple[str, bool]]:
    """ICU word-break segments of `text`, with whether whitespace came before each. Whitespace is dropped."""
    us = icu.UnicodeString(text)
    breaker.setText(us)
    start, space = 0, False
    for end in breaker:
        part = str(us[start:end])
        start = end
        if not part.strip():
            space = space or bool(part)
            continue
        yield part, space
        space = False


def _is_mark(ch: str) -> bool:
    return unicodedata.category(ch)[0] == "M"


def _tokens(text: str, breaker: _Breaker) -> list[_Tok]:
    text = unicodedata.normalize("NFKC", text).replace("\u00ad", "").replace("\u2019", "'").casefold()
    out: list[_Tok] = []
    for part, space in _segments(text, breaker):
        i = 0
        while i < len(part):
            ch = part[i]
            j = i + 1
            if ch.isdecimal():
                while j < len(part) and part[j].isdecimal():
                    j += 1
                run = part[i:j]
                out.append(
                    _Tok("n", run, int("".join(str(unicodedata.decimal(c)) for c in run)), len(run), space)
                )
            elif ch.isalpha():
                while j < len(part) and (part[j].isalpha() or _is_mark(part[j])):
                    j += 1
                out.append(_Tok("w", part[i:j], 0, 0, space))
            else:
                out.append(_Tok("s", ch, 0, 0, space))
            space = False
            i = j
    return out


# --- what ICU says about a locale -------------------------------------------------------------------------

_Meaning = tuple  # ("relday", n) | ("relwd", dir, wd) | ("relunit", dir, unit) | ("offset", n, unit) | ...


@dataclass
class _Data:
    locale: _Locale
    phrases: dict[tuple, list[_Meaning]]
    longest: int
    orders: set[tuple[str, ...]]  # numeric date field orders, e.g. ("d", "M", "y")
    date_syms: set[str]
    time_syms: set[str]
    time_words: set[str]  # words that stand where a time separator or suffix stands ("h", "uhr")
    time_glue: set[str]  # words that join a date to a time ("at", "alle")
    date_glue: set[str]  # literal words of the date patterns ("de")
    dot_ordinal: set[int]  # days whose ordinal is written "19."
    first_dow: int  # Monday = 0
    # a breaker holds the text it walks, and a table is shared by every thread (the mail cut runs in threads,
    # chat on the loop): each thread walks a breaker of its own (E1 TR-1; PyICU's breaker has no clone)
    own: threading.local = field(default_factory=threading.local, compare=False, repr=False)

    def walker(self) -> _Breaker:
        """This thread's word breaker for the table's locale (the build walks one of its own)."""
        mine = getattr(self.own, "breaker", None)
        if mine is None:
            mine = self.own.breaker = icu.BreakIterator.createWordInstance(self.locale)
        return mine


def _utc() -> Any:
    return icu.TimeZone.createTimeZone("GMT")


def _stamp(year: int, month: int, day: int, hour: int = 12) -> float:
    return datetime(year, month, day, hour, tzinfo=UTC).timestamp()


def _fmt(pattern: str, locale: _Locale, moment: float) -> str:
    f = icu.SimpleDateFormat(pattern, locale)
    f.setTimeZone(_utc())
    return str(f.format(moment))


def _pattern_parts(pattern: str) -> list[tuple[str, str]]:
    """A date-format pattern as ("f", letter) fields and ("l", text) literals (quoted or punctuation)."""
    parts: list[tuple[str, str]] = []
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if c == "'":
            j = i + 1
            lit = ""
            while j < len(pattern):
                if pattern[j] == "'":
                    if pattern[j + 1 : j + 2] == "'":
                        lit += "'"
                        j += 2
                        continue
                    break
                lit += pattern[j]
                j += 1
            parts.append(("l", lit))
            i = j + 1
        elif c.isalpha() and c.isascii():
            j = i
            while j < len(pattern) and pattern[j] == c:
                j += 1
            parts.append(("f", c))
            i = j
        else:
            parts.append(("l", c))
            i += 1
    return parts


def _variants(locale: _Locale) -> list[_Locale]:
    """The locale itself when it names a region; else every regional variant of its language."""
    if locale.getCountry():
        return [locale]
    lang = locale.getLanguage()
    return [v for name, v in sorted(icu.Locale.getAvailableLocales().items()) if v.getLanguage() == lang] or [
        locale
    ]


_STYLES = (icu.DateFormat.SHORT, icu.DateFormat.MEDIUM, icu.DateFormat.LONG, icu.DateFormat.FULL)


def _patterns(locale: _Locale) -> tuple[list[str], list[str], list[str]]:
    dates, times, both = [], [], []
    for style in _STYLES:
        dates.append(str(icu.DateFormat.createDateInstance(style, locale).toPattern()))
        times.append(str(icu.DateFormat.createTimeInstance(style, locale).toPattern()))
        both.append(str(icu.DateFormat.createDateTimeInstance(style, style, locale).toPattern()))
    generator = icu.DateTimePatternGenerator.createInstance(locale)
    times += [str(generator.getBestPattern(skeleton)) for skeleton in ("H", "Hm", "Hms", "h", "hm")]
    return dates, times, both


def _build(tag: str) -> _Data:
    locale = icu.Locale.forLanguageTag(tag)
    breaker = icu.BreakIterator.createWordInstance(locale)
    phrases: dict[tuple, list[_Meaning]] = {}

    def add(text: str, meaning: _Meaning, *, dotless: bool = False) -> None:
        toks = _tokens(text, breaker)
        if not toks or not any(t.kind == "w" for t in toks):
            return
        keys = [tuple(t.key for t in toks)]
        if dotless and toks[-1].kind == "s" and toks[-1].text == ".":
            keys.append(tuple(t.key for t in toks[:-1]))
        for key in keys:
            bucket = phrases.setdefault(key, [])
            if meaning not in bucket:
                bucket.append(meaning)

    weekdays = (0, 1, 2, 3, 4, 5, 6)  # Monday = 0; 5 Jan 2026 is a Monday
    for wd in weekdays:
        moment = _stamp(2026, 1, 5 + wd)
        for pattern in ("EEEE", "EEE", "EEEEEE", "cccc", "ccc"):
            add(_fmt(pattern, locale, moment), ("wd", wd), dotless=True)
    for month in range(1, 13):
        moment = _stamp(2026, month, 10)
        for pattern in ("MMMM", "MMM", "LLLL", "LLL"):
            add(_fmt(pattern, locale, moment), ("month", month), dotless=True)

    symbols = icu.DateFormatSymbols(locale)
    for half, text in enumerate(symbols.getAmPmStrings()):
        add(str(text), ("ampm", half), dotless=True)

    # day periods ("in the afternoon"): the words after the hour, with the hours each one covers
    covers: dict[tuple, set[int]] = {}
    for hour in range(24):
        moment = _stamp(2026, 1, 5, hour)
        for pattern in ("h B", "H B"):
            toks = _tokens(_fmt(pattern, locale, moment), breaker)
            if len(toks) > 1 and toks[0].kind == "n" and all(t.kind != "n" for t in toks[1:]):
                covers.setdefault(tuple(t.key for t in toks[1:]), set()).add(hour)
    for key, hours in covers.items():
        phrases.setdefault(key, []).append(("period", frozenset(hours)))

    rel = icu.RelativeDateTimeFormatter(locale)
    direction = {
        -2: icu.UDateDirection.LAST_2,
        -1: icu.UDateDirection.LAST,
        0: icu.UDateDirection.THIS,
        1: icu.UDateDirection.NEXT,
        2: icu.UDateDirection.NEXT_2,
    }
    for n, d in direction.items():
        text = str(rel.format(d, icu.UDateAbsoluteUnit.DAY))
        if text and not any(c.isdecimal() for c in text):
            add(text, ("relday", n))
    absolute_days = (
        icu.UDateAbsoluteUnit.MONDAY,
        icu.UDateAbsoluteUnit.TUESDAY,
        icu.UDateAbsoluteUnit.WEDNESDAY,
        icu.UDateAbsoluteUnit.THURSDAY,
        icu.UDateAbsoluteUnit.FRIDAY,
        icu.UDateAbsoluteUnit.SATURDAY,
        icu.UDateAbsoluteUnit.SUNDAY,
    )
    for d in (icu.UDateDirection.LAST, icu.UDateDirection.THIS, icu.UDateDirection.NEXT):
        sign = {icu.UDateDirection.LAST: -1, icu.UDateDirection.THIS: 0, icu.UDateDirection.NEXT: 1}[d]
        for wd, unit in zip(weekdays, absolute_days, strict=True):
            add(str(rel.format(d, unit)), ("relwd", sign, wd))
        for name, unit in (
            ("week", icu.UDateAbsoluteUnit.WEEK),
            ("month", icu.UDateAbsoluteUnit.MONTH),
            ("year", icu.UDateAbsoluteUnit.YEAR),
        ):
            add(str(rel.format(d, unit)), ("relunit", sign, name))

    spell = icu.RuleBasedNumberFormat(icu.URBNFRuleSetTag.SPELLOUT, locale)
    ordinal = icu.RuleBasedNumberFormat(icu.URBNFRuleSetTag.ORDINAL, locale)
    units = (
        ("second", icu.URelativeDateTimeUnit.SECOND),
        ("minute", icu.URelativeDateTimeUnit.MINUTE),
        ("hour", icu.URelativeDateTimeUnit.HOUR),
        ("day", icu.URelativeDateTimeUnit.DAY),
        ("week", icu.URelativeDateTimeUnit.WEEK),
        ("month", icu.URelativeDateTimeUnit.MONTH),
        ("year", icu.URelativeDateTimeUnit.YEAR),
    )
    for n in _NUMBERS:
        words = str(spell.format(n)).replace("\u00ad", "")
        spelled = [t.text for t in _tokens(words, breaker)]
        for name, unit in units:
            for signed in (n, -n):
                text = str(rel.formatNumeric(float(signed), unit))
                toks = _tokens(text, breaker)
                digits = [i for i, t in enumerate(toks) if t.kind == "n" and t.val == n]
                if len(digits) != 1:
                    continue
                at = digits[0]
                phrases.setdefault(tuple(t.key for t in toks), []).append(("offset", signed, name))
                if spelled:
                    word_key = (
                        tuple(t.key for t in toks[:at])
                        + tuple(spelled)
                        + tuple(t.key for t in toks[at + 1 :])
                    )
                    phrases.setdefault(word_key, []).append(("offset", signed, name))
    dot_ordinal: set[int] = set()
    for n in range(1, 32):
        text = str(ordinal.format(n))
        toks = _tokens(text, breaker)
        if len(toks) == 2 and toks[0].kind == "n" and toks[1].text == "." and toks[0].val == n:
            dot_ordinal.add(n)
        add(text, ("ord", n))

    # numeric patterns, time separators and glue words, over every regional variant
    orders: set[tuple[str, ...]] = set()
    date_syms: set[str] = {"-"}
    time_syms: set[str] = set()
    time_words: set[str] = set()
    time_glue: set[str] = set()
    date_glue: set[str] = set()

    def symbols_of(text: str) -> set[str]:
        return {t.text for t in _tokens(text, breaker) if t.kind == "s" and t.text.strip()}

    def words_of(text: str) -> set[str]:
        return {t.text for t in _tokens(text, breaker) if t.kind == "w"}

    for variant in _variants(locale):
        dates, times, both = _patterns(variant)
        for pattern in dates:
            parts = _pattern_parts(pattern)
            fields = [text for kind, text in parts if kind == "f"]
            for kind, text in parts:
                if kind == "l":
                    date_glue |= words_of(text)
            if "MMM" not in pattern and "LLL" not in pattern:  # the month is a number
                order = tuple("M" if f in "ML" else f for f in fields if f in "dMLy")
                if sorted(order) == ["M", "d", "y"]:
                    orders.add(order)
                    date_syms |= {s for kind, text in parts if kind == "l" for s in symbols_of(text)}
        for pattern in times:
            hour_seen = minute_seen = False
            for kind, text in _pattern_parts(pattern):
                if kind == "f":
                    hour_seen = hour_seen or text in "hHkK"
                    minute_seen = minute_seen or text == "m"
                elif hour_seen:
                    time_words |= words_of(text)
                    if not minute_seen:
                        time_syms |= symbols_of(text)
        for pattern in both:
            time_glue |= _glue_between(pattern, dates, times, breaker)
    time_words -= time_glue
    time_syms.discard("-")

    calendar = icu.Calendar.createInstance(locale)
    first = int(calendar.getFirstDayOfWeek())  # Sunday = 1 ... Saturday = 7
    first_dow = (first - 2) % 7
    longest = max(len(k) for k in phrases)
    return _Data(
        locale,
        phrases,
        longest,
        orders,
        date_syms,
        time_syms,
        time_words,
        time_glue,
        date_glue,
        dot_ordinal,
        first_dow,
    )


def _glue_between(pattern: str, dates: list[str], times: list[str], breaker: _Breaker) -> set[str]:
    """The quoted words of a combined date-time pattern that sit between its date and its time."""
    parts = _pattern_parts(pattern)
    fields = [i for i, p in enumerate(parts) if p[0] == "f"]
    if not fields:
        return set()
    # the pattern is the date pattern and the time pattern joined by glue: find where the time part starts
    for time_pattern in times:
        time_parts = _pattern_parts(time_pattern)
        n = len(time_parts)
        if n and parts[-n:] == time_parts:
            glue = parts[: len(parts) - n]
            for date_pattern in dates:
                date_parts = _pattern_parts(date_pattern)
                if glue[: len(date_parts)] == date_parts:
                    glue = glue[len(date_parts) :]
                    return {
                        t.text
                        for kind, text in glue
                        if kind == "l"
                        for t in _tokens(text, breaker)
                        if t.kind == "w"
                    }
    return set()


@cache  # one table per language asked for: a few in chat, every one in intake (`stated_instant`)
def _data(tag: str) -> _Data:
    return _build(tag)


def tables_built() -> int:
    """How many languages' tables this process holds (for the caller that times the first full build)."""
    return _data.cache_info().currsize


# --- reading an expression --------------------------------------------------------------------------------


@dataclass
class _Item:
    kind: str  # num, sym, glue, tw (time word), date (numeric date), time, + the phrase kinds
    payload: tuple
    options: list[_Meaning]
    space: bool


def _valid_day(y: int, m: int, d: int) -> bool:
    try:
        date(y, m, d)
    except ValueError:
        return False
    return True


def _year(tok: _Tok) -> int:
    return tok.val if tok.digits > 2 else 2000 + tok.val


def _numeric_date(data: _Data, nums: list[_Tok], seps: list[_Tok]) -> tuple[int, int, int | None] | None:
    """The one reading of `nums` as a date in the locale's field orders. Raises when two readings differ."""
    found: set[tuple[int, int, int | None]] = set()
    iso = len(nums) == 3 and nums[0].digits == 4 and seps[0].text == "-" and seps[1].text == "-"
    orders = {("y", "M", "d")} if iso else set(data.orders)
    for order in orders:
        letters = list(order) if len(nums) == 3 else [f for f in order if f != "y"]
        if len(nums) == 2 and order.index("y") not in (0, 2):
            continue
        year: int | None = None
        month = day = 0
        ok = True
        for f, tok in zip(letters, nums, strict=True):
            if f == "y":
                if tok.digits not in (2, 4):
                    ok = False
                year = _year(tok)
            elif f == "M":
                month = tok.val
            else:
                day = tok.val
        if not ok or not 1 <= month <= 12 or day < 1:
            continue
        if _valid_day(year if year is not None else 2024, month, day):
            found.add((day, month, year))
    if not found:
        return None
    if len(found) > 1:
        raise _Stop("ambiguous_numeric")
    return next(iter(found))


def _group(data: _Data, toks: list[_Tok], i: int) -> tuple[_Item, int] | None:
    """A numeric date or time starting at token `i`: its item and the index after it."""
    first = toks[i]
    if first.kind != "n":
        return None
    nums = [first]
    seps: list[_Tok] = []
    j = i + 1
    while (
        j + 1 < len(toks)
        and toks[j].kind == "s"
        and toks[j + 1].kind == "n"
        and not toks[j].space
        and not toks[j + 1].space
    ):
        if seps and toks[j].text != seps[0].text:
            break
        seps.append(toks[j])
        nums.append(toks[j + 1])
        j += 2
        if len(nums) == 3:
            break
    end = j
    if seps and seps[0].text in data.date_syms and seps[0].text != ":":
        if (
            len(nums) in (2, 3)
            and seps[0].text == "."
            and end < len(toks)
            and toks[end].text == "."
            and not toks[end].space
        ):
            end += 1
        hit = _numeric_date(data, nums, seps)
        if hit is not None:
            return _Item("date", hit, [], first.space), end
        if seps[0].text not in data.time_syms:
            raise _Stop("invalid_date")
        end = j
    if seps and seps[0].text in data.time_syms:
        clock = _clock(nums)
        if clock is None:
            raise _Stop("invalid_date")
        if end < len(toks) and toks[end].kind == "w" and toks[end].text in data.time_words:
            end += 1
        return _Item("time", clock, [], first.space), end
    # a word as separator or suffix: "9 h 15", "17 uhr", "17h"
    if i + 1 < len(toks) and toks[i + 1].kind == "w" and toks[i + 1].text in data.time_words:
        k = i + 2
        minute = 0
        if k < len(toks) and toks[k].kind == "n" and toks[k].digits == 2:
            minute = toks[k].val
            k += 1
        if first.val < 24 and minute < 60:
            return _Item("time", (first.val, minute, 0), [], first.space), k
        raise _Stop("invalid_date")
    return None


def _clock(nums: list[_Tok]) -> tuple[int, int, int] | None:
    h, m = nums[0].val, nums[1].val
    s = nums[2].val if len(nums) == 3 else 0
    if nums[1].digits != 2 or (len(nums) == 3 and nums[2].digits != 2):
        return None
    if h > 23 or m > 59 or s > 59:
        return None
    return h, m, s


def _lex(data: _Data, text: str) -> list[_Item]:
    toks = _tokens(text, data.walker())
    items: list[_Item] = []
    i = 0
    while i < len(toks):
        tok = toks[i]
        grouped = _group(data, toks, i)
        if grouped is not None:
            item, i = grouped
            items.append(item)
            continue
        for size in range(min(data.longest, len(toks) - i), 0, -1):
            key = tuple(t.key for t in toks[i : i + size])
            options = data.phrases.get(key)
            if options:
                items.append(_Item(options[0][0], options[0], options, tok.space))
                i += size
                break
        else:
            if tok.kind == "n":
                items.append(_Item("num", (tok.val, tok.digits), [], tok.space))
            elif tok.kind == "s":
                items.append(_Item("sym", (tok.text,), [], tok.space))
            elif tok.text in data.time_glue or tok.text in data.date_glue:
                joins_time = tok.text in data.time_glue and tok.text not in data.date_glue
                items.append(_Item("tglue" if joins_time else "glue", (tok.text,), [], tok.space))
            elif tok.text == "t" and items and items[-1].kind == "date" and items[-1].payload[2] is not None:
                items.append(_Item("glue", (tok.text,), [], tok.space))
            else:
                raise _Stop("extra_words")
            i += 1
    return items


def _settle(data: _Data, items: list[_Item]) -> list[_Item]:
    """Drop commas and abbreviation dots, pick one meaning for words that have two, and check glue."""
    out: list[_Item] = []
    for idx, item in enumerate(items):
        if item.kind == "sym":
            if item.payload[0] == "," or (
                item.payload[0] == "."
                and out
                and out[-1].kind in ("month", "wd", "ampm", "ord")
                and not item.space
            ):
                continue
            if (
                item.payload[0] == "."
                and out
                and out[-1].kind == "num"
                and out[-1].payload[0] in data.dot_ordinal
                and not item.space
            ):
                out[-1] = _Item("ord", ("ord", out[-1].payload[0]), [], out[-1].space)
                continue
            raise _Stop("extra_words")
        if len(item.options) > 1:
            kinds = {m[0] for m in item.options}
            pick = item.options[0]
            if kinds == {"month", "wd"}:
                # another item that can only be a month (or a numeric date, which holds one) makes this word
                # the weekday: an expression names one month, so a word that is both a weekday's and a
                # month's abbreviation, beside a day and another month, is the weekday
                month_elsewhere = any(
                    k != idx and (other.kind == "date" or {m[0] for m in other.options} == {"month"})
                    for k, other in enumerate(items)
                )
                near = [items[k] for k in (idx - 1, idx + 1) if 0 <= k < len(items)]
                numbered = any(n.kind in ("num", "ord") for n in near)
                wanted = "month" if numbered and not month_elsewhere else "wd"
                pick = next(m for m in item.options if m[0] == wanted)
            item = _Item(pick[0], pick, item.options, item.space)
        out.append(item)
    for k, item in enumerate(out):
        if item.kind in ("glue", "tglue") and (k == 0 or k == len(out) - 1):
            raise _Stop("extra_words")
    return out


# --- composing a moment -----------------------------------------------------------------------------------


@dataclass
class _Parts:
    day: int | None = None
    month: int | None = None
    year: int | None = None
    weekday: int | None = None
    relday: int | None = None
    relwd: tuple[int, int] | None = None
    relunit: tuple[int, str] | None = None
    offset: tuple[int, str] | None = None
    hms: tuple[int, int, int] | None = None
    ampm: int | None = None
    period: frozenset[int] | None = None


def _set[T](current: T | None, value: T) -> T:
    if current is not None:
        raise _Stop("conflict")
    return value


def _compose(items: list[_Item]) -> _Parts:
    p = _Parts()
    loose: list[tuple[int, int]] = []  # numbers still to place: (value, digits)
    for k, item in enumerate(items):
        kind = item.kind
        prev = items[k - 1] if k else None
        nxt = items[k + 1] if k + 1 < len(items) else None
        if kind in ("glue", "tglue"):
            continue
        if kind == "date":
            day, month, year = item.payload
            p.day, p.month = _set(p.day, day), _set(p.month, month)
            if year is not None:
                p.year = _set(p.year, year)
        elif kind == "time":
            p.hms = _set(p.hms, item.payload)
        elif kind == "relday":
            p.relday = _set(p.relday, item.payload[1])
        elif kind == "relwd":
            p.relwd = _set(p.relwd, (item.payload[1], item.payload[2]))
        elif kind == "relunit":
            p.relunit = _set(p.relunit, (item.payload[1], item.payload[2]))
        elif kind == "offset":
            p.offset = _set(p.offset, (item.payload[1], item.payload[2]))
        elif kind == "wd":
            p.weekday = _set(p.weekday, item.payload[1])
        elif kind == "month":
            p.month = _set(p.month, item.payload[1])
        elif kind == "ord":
            p.day = _set(p.day, item.payload[1])
        elif kind == "ampm":
            if prev is None or prev.kind not in ("time", "num"):
                raise _Stop("conflict")
            p.ampm = _set(p.ampm, item.payload[1])
        elif kind == "period":
            if prev is None or prev.kind not in ("time", "num"):
                raise _Stop("conflict")
            p.period = _set(p.period, item.payload[1])
        elif kind == "num":
            value, digits = item.payload
            if nxt is not None and nxt.kind in ("ampm", "period"):
                p.hms = _set(p.hms, (value, 0, 0))
            elif prev is not None and prev.kind == "tglue":
                p.hms = _set(p.hms, (value, 0, 0))
            else:
                loose.append((value, digits))
        else:
            raise _Stop("extra_words")
    if p.hms is not None:
        h, m, s = p.hms
        if p.ampm is not None:
            if not 1 <= h <= 12 and not (h == 0):
                raise _Stop("conflict")
            h = h % 12 + 12 * p.ampm
        elif p.period is not None:
            options = (
                [x for x in p.period if x % 12 == h % 12] if h <= 12 else [x for x in p.period if x == h]
            )
            if len(options) != 1:
                raise _Stop("conflict")
            h = options[0]
        if h > 23:
            raise _Stop("conflict")
        p.hms = (h, m, s)
    for value, digits in loose:
        if p.month is None and p.day is None:
            raise _Stop("bare_number")
        if digits == 4 or (p.day is not None and digits == 2 and p.year is None):
            p.year = _set(p.year, value if digits == 4 else 2000 + value)
        elif p.day is None:
            p.day = value
        else:
            raise _Stop("conflict")
    if p.day is not None and p.month is None and loose:
        raise _Stop("bare_number")
    return p


# --- the calendar -----------------------------------------------------------------------------------------


def _wall(day: date, clock: tuple[int, int, int], tz: tzinfo) -> datetime:
    """Wall time in `tz`: the first of two when the hour repeats, `_Stop` when it does not exist."""
    naive = datetime.combine(day, time(*clock))
    local = naive.replace(tzinfo=tz, fold=0)
    if local.astimezone(UTC).astimezone(tz).replace(tzinfo=None) != naive:
        raise _Stop("nonexistent_time")
    return local


def _day_start(day: date, tz: tzinfo) -> datetime:
    """The first moment of a local day (after the gap, where a change falls at midnight)."""
    naive = datetime.combine(day, time())
    return naive.replace(tzinfo=tz, fold=0).astimezone(UTC).astimezone(tz)


def _add_months(day: date, months: int) -> date:
    index = day.year * 12 + day.month - 1 + months
    year, month = divmod(index, 12)
    month += 1
    for d in range(day.day, 0, -1):
        if _valid_day(year, month, d):
            return date(year, month, d)
    raise _Stop("invalid_date")


def _weekday_on(anchor: date, wd: int, *, after: bool, strict: bool) -> date:
    """The nearest day with weekday `wd`: after the anchor or before it, strictly or counting the anchor."""
    step = 1 if after else -1
    day = anchor + timedelta(days=step if strict else 0)
    while day.weekday() != wd:
        day += timedelta(days=step)
    return day


def _dated(anchor: date, month: int, day: int, year: int | None, after: bool) -> date:
    if year is not None:
        if not _valid_day(year, month, day):
            raise _Stop("invalid_date")
        return date(year, month, day)
    step = 1 if after else -1
    for offset in range(0, 9):
        y = anchor.year + step * offset
        if _valid_day(y, month, day):
            candidate = date(y, month, day)
            if (candidate >= anchor) if after else (candidate <= anchor):
                return candidate
    raise _Stop("invalid_date")


def _day_of_month(anchor: date, day: int, after: bool) -> date:
    cursor = anchor.replace(day=1)
    step = 1 if after else -1
    for _ in range(14):
        if _valid_day(cursor.year, cursor.month, day):
            candidate = date(cursor.year, cursor.month, day)
            if (candidate >= anchor) if after else (candidate <= anchor):
                return candidate
        cursor = _add_months(cursor, step)
    raise _Stop("invalid_date")


def _compute(p: _Parts, data: _Data, sent_at: datetime, tz: tzinfo, direction: Direction) -> Resolved:
    after = direction == "forward"
    local = sent_at.astimezone(tz)
    anchor = local.date()

    def with_time(day: date, precision_without: Precision) -> Resolved:
        if p.hms is None:
            start = _day_start(day, tz)
            return Resolved(start, _day_start(day + timedelta(days=1), tz), precision_without)
        start = _wall(day, p.hms, tz)
        return Resolved(start, start, "instant")

    if p.offset is not None:
        n, unit = p.offset
        if p.relday is not None or p.relwd or p.relunit or p.weekday is not None or p.month or p.day:
            raise _Stop("conflict")
        if unit in ("second", "minute", "hour"):
            if p.hms is not None:
                raise _Stop("conflict")
            seconds = {"second": 1, "minute": 60, "hour": 3600}[unit] * n
            start = (sent_at.astimezone(UTC) + timedelta(seconds=seconds)).astimezone(tz)
            return Resolved(start, start, "instant")
        day = {
            "day": lambda: anchor + timedelta(days=n),
            "week": lambda: anchor + timedelta(days=7 * n),
            "month": lambda: _add_months(anchor, n),
            "year": lambda: _add_months(anchor, 12 * n),
        }[unit]()
        return with_time(day, "day")

    if p.relunit is not None:
        if (
            p.hms is not None
            or p.day is not None
            or p.month is not None
            or p.weekday is not None
            or p.relday is not None
            or p.relwd
        ):
            raise _Stop("conflict")
        sign, unit = p.relunit
        if unit == "week":
            first = (
                anchor - timedelta(days=(anchor.weekday() - data.first_dow) % 7) + timedelta(days=7 * sign)
            )
            return Resolved(_day_start(first, tz), _day_start(first + timedelta(days=7), tz), "week")
        if unit == "month":
            first = _add_months(anchor.replace(day=1), sign)
            return Resolved(_day_start(first, tz), _day_start(_add_months(first, 1), tz), "month")
        first = date(anchor.year + sign, 1, 1)
        return Resolved(_day_start(first, tz), _day_start(date(first.year + 1, 1, 1), tz), "year")

    day: date | None = None
    if p.relday is not None:
        if p.day is not None or p.month is not None or p.relwd:
            raise _Stop("conflict")
        day = anchor + timedelta(days=p.relday)
    elif p.relwd is not None:
        if p.day is not None or p.month is not None or p.weekday is not None:
            raise _Stop("conflict")
        sign, wd = p.relwd
        if sign > 0:
            day = _weekday_on(anchor, wd, after=True, strict=True)
        elif sign < 0:
            day = _weekday_on(anchor, wd, after=False, strict=True)
        else:
            day = _weekday_on(anchor, wd, after=after, strict=False)
    elif p.month is not None:
        if p.day is None:
            raise _Stop("bare_number")
        day = _dated(anchor, p.month, p.day, p.year, after)
    elif p.day is not None:
        day = _day_of_month(anchor, p.day, after)
    elif p.weekday is not None:
        day = _weekday_on(anchor, p.weekday, after=after, strict=after)
        p = _Parts(**{**p.__dict__, "weekday": None})
    elif p.hms is not None:
        start = _wall(anchor, p.hms, tz)
        if after and start <= local:
            start = _wall(anchor + timedelta(days=1), p.hms, tz)
        elif not after and start > local:
            start = _wall(anchor - timedelta(days=1), p.hms, tz)
        return Resolved(start, start, "instant")
    else:
        raise _Stop("empty")
    if p.weekday is not None and day.weekday() != p.weekday:
        raise _Stop("weekday_mismatch")
    return with_time(day, "day")


# --- the entry points -------------------------------------------------------------------------------------


def _zone(tz: str | tzinfo) -> tzinfo:
    return ZoneInfo(tz) if isinstance(tz, str) else tz


def resolve_detailed(
    expr: str,
    *,
    lang: str,
    sent_at: datetime,
    tz: str | tzinfo,
    direction: Direction = "forward",
) -> Resolved | Unresolved:
    """Resolve `expr`, written in `lang` (a BCP 47 tag; a region such as `en-GB` fixes the order of a numeric
    date), against `sent_at` (an aware datetime) in the user's zone. `direction` is `forward` for a thing
    asked or promised, `back` for a thing done."""
    if sent_at.tzinfo is None:
        raise ValueError("sent_at must be aware")
    if not expr.strip():
        return Unresolved("empty")
    if len(expr) > EXPR_MAX_CHARS:
        return Unresolved("too_long")
    zone = _zone(tz)
    try:
        if not lang or lang.casefold() == "und":
            raise _Stop("unknown_language")
        data = _data(lang)
        items = _settle(data, _lex(data, expr))
        if not items:
            raise _Stop("empty")
        parts = _compose(items)
        out = _compute(parts, data, sent_at, zone, direction)
        limit = timedelta(days=366 * _MAX_YEARS)
        if abs(out.start - sent_at) > limit:
            raise _Stop("out_of_range")
        return out
    except _Stop as stop:
        return Unresolved(stop.reason)
    except icu.ICUError:  # a tag that has the shape of a language and that ICU refuses ("en-u")
        return Unresolved("unknown_language")
    except ValueError:  # a number Python will not read
        return Unresolved("invalid_date")


def resolve(
    expr: str,
    *,
    lang: str,
    sent_at: datetime,
    tz: str | tzinfo,
    direction: Direction = "forward",
) -> Resolved | None:
    """`resolve_detailed`, with None for every unresolved expression."""
    out = resolve_detailed(expr, lang=lang, sent_at=sent_at, tz=tz, direction=direction)
    return out if isinstance(out, Resolved) else None


@lru_cache(maxsize=1)
def _languages() -> tuple[str, ...]:
    return tuple(sorted({str(v.getLanguage()) for v in icu.Locale.getAvailableLocales().values()} - {""}))


def _subtag(tag: str) -> str:
    return tag.replace("_", "-").split("-", 1)[0].casefold()


def languages_after(first: Iterable[str]) -> tuple[str, ...]:
    """Every language ICU has data for (BCP 47 language subtags, sorted) whose subtag no tag of `first`
    names: what a reader tries only after the languages it knows missed (v0.1.7's lazy order). No table is
    built here; each is built the first time it is read."""
    known = {_subtag(t) for t in first if t}
    return tuple(t for t in _languages() if t not in known)


def build_tables() -> int:
    """Build every ICU language's table now (about 5 s and 33 MB, once per process) and return how many this
    process holds. A caller on an event loop runs it in a thread, so the loop keeps serving."""
    for lang in _languages():
        _data(lang)
    return tables_built()


def stated_instant(expr: str, *, sent_at: datetime, first: tuple[str, ...] = ()) -> bool:
    """`expr` is a date and a time written out whole: in one of ICU's languages it resolves to an instant, and
    to the same instant from `sent_at` and from a year after it. A clock alone, a weekday, a relative day or a
    date with no year moves with the anchor, so it is not one. The languages in `first` are tried first, then
    every other ICU has, and the first match ends the search. A language's table is built the first time it is
    tried: every language costs about 5 s and 33 MB, once per process, so only mail intake calls this."""
    later = sent_at + timedelta(days=366)
    for lang in (*dict.fromkeys(t for t in first if t), *languages_after(first)):
        got = resolve(expr, lang=lang, sent_at=sent_at, tz=UTC, direction="back")
        if got is not None and got.precision == "instant":
            again = resolve(expr, lang=lang, sent_at=later, tz=UTC, direction="back")
            if again is not None and again.start == got.start:
                return True
    return False
