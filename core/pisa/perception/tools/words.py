"""Sentences and words of a segment's text, by structure only: ICU's sentence and word boundaries (UAX #29)
with the root locale, the same splitter for every language. No word of any language is known here.

`split(text)` gives the sentences of `text` in order, each a tuple of its words, each word the (start, end)
of its code points in `text`, end excluded. A word is every piece between two word boundaries that is not
whitespace: letters, a number, a mark of punctuation or a symbol each count as one. A sentence with no word
is left out, so sentence and word numbers count from 1 over what is shown.

`word_id(segment, sentence, word)` and `parse(word_id)` are the ids the model points with: `s3.2.4` is the
fourth word of the second sentence of segment `s3`.
"""

import re
import threading
from importlib import import_module
from typing import Any

icu: Any = import_module("icu")  # PyICU has no type stubs

Word = tuple[int, int]
Sentence = tuple[Word, ...]
Words = tuple[Sentence, ...]

WORD_ID = re.compile(r"^(s[0-9]+|[a-f0-9]{64})\.[1-9][0-9]*\.[1-9][0-9]*$")
WORD_ID_PATTERN = WORD_ID.pattern

# A breaker holds the text it walks, and PyICU's breaker has no clone: each thread walks its own.
_own = threading.local()


def _breakers() -> tuple[Any, Any]:
    mine = getattr(_own, "breakers", None)
    if mine is None:
        root = icu.Locale.getRoot()
        mine = _own.breakers = (
            icu.BreakIterator.createSentenceInstance(root),
            icu.BreakIterator.createWordInstance(root),
        )
    return mine


def _pieces(text: str, breaker: Any) -> list[tuple[int, int, str]]:
    """The pieces between `breaker`'s boundaries, in code points (ICU counts UTF-16 units)."""
    us = icu.UnicodeString(text)
    breaker.setText(us)
    out: list[tuple[int, int, str]] = []
    unit, at = 0, 0
    for boundary in breaker:
        piece = str(us[unit:boundary])
        out.append((at, at + len(piece), piece))
        unit, at = boundary, at + len(piece)
    return out


def split(text: str) -> Words:
    sentences, words = _breakers()
    found = [(a, b) for a, b, piece in _pieces(text, words) if piece.strip()]
    out: list[Sentence] = []
    i = 0
    for _, end, _ in _pieces(text, sentences):
        mine: list[Word] = []
        while i < len(found) and found[i][0] < end:
            mine.append(found[i])
            i += 1
        if mine:
            out.append(tuple(mine))
    if i < len(found):  # never: a sentence boundary is a word boundary, and the last one is the text's end
        out.append(tuple(found[i:]))
    return tuple(out)


def word_id(segment: str, sentence: int, word: int) -> str:
    return f"{segment}.{sentence}.{word}"


def sentence_id(segment: str, sentence: int) -> str:
    return f"{segment}.{sentence}"


def parse(value: str) -> tuple[str, int, int] | None:
    """(segment, sentence, word) of a word id, numbers from 1; None for anything else."""
    if WORD_ID.match(value) is None:
        return None
    segment, sentence, word = value.split(".")
    return segment, int(sentence), int(word)


__all__ = [
    "WORD_ID",
    "WORD_ID_PATTERN",
    "Sentence",
    "Word",
    "Words",
    "parse",
    "sentence_id",
    "split",
    "word_id",
]
