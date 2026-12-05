"""A strict normaliser for the pointers of a model's answer, applied before the schema check (F1).

The prompt shows sentence ids (`s3.2`) and word ids (`s3.2.4`), and a pointer takes a segment id
(`s3`) and word ids only. A model sometimes gives the nearer id: a sentence or a word id as the
`segment`, or a sentence id as `from` or `to`. Each such shape has exactly one meaning in what the
call showed, so it is rewritten; nothing else ever is. The rules:

- Only ids the call showed count: `segments` is the call's own `Context.segments`, and a rewrite
  needs the segment shown with its words. An id of a segment not shown, a sentence or word out of
  range, a word id on its own, or a word or sentence of another segment than the pointer's is left
  as it is (the schema, the plan checks and the retry deal with it as before).
- A rewrite never changes which segment a pointer is in and never adds or removes a pointer.
- A pointer is rewritten whole or not at all, and only when the result passes `plan.span` (as the
  plan checks will read it). The segment's origin and author rules (quoted, forwarded, signature)
  are the plan checks', and still apply to the rewritten pointer.

`normalise(output, segments)` returns a copy of the answer with the rewrites made, and the count of
each shape (`segment_from_sentence`, `segment_from_word`, `sentence_only`, `from_sentence`,
`to_sentence`). The shapes are the only thing a caller may log: never an id or a word."""

import copy
import re
from collections import Counter
from collections.abc import Mapping
from typing import Any

from pisa.perception.tools import words as wordmod
from pisa.perception.tools.plan import Refusal, Shown, span

_SENTENCE = re.compile(r"^(s[0-9]+)\.([1-9][0-9]*)$")
_SEGMENT = re.compile(r"^s[0-9]+$")
_KEYS = frozenset({"segment", "from", "to", "description", "slot"})  # the pointer's own keys


def normalise(output: Any, segments: Mapping[str, Shown]) -> tuple[Any, Counter[str]]:
    """A copy of `output` with its pointers rewritten where they have one meaning, and the shapes counted."""
    out = copy.deepcopy(output)
    counts: Counter[str] = Counter()
    _walk(out, segments, counts)
    return (out, counts) if counts else (output, counts)


def _walk(node: Any, segments: Mapping[str, Shown], counts: Counter[str]) -> None:
    if isinstance(node, dict):
        if isinstance(node.get("segment"), str) and set(node) <= _KEYS:
            _fix(node, segments, counts)
        else:
            for value in node.values():
                _walk(value, segments, counts)
    elif isinstance(node, list):
        for value in node:
            _walk(value, segments, counts)


def _fix(pointer: dict[str, Any], segments: Mapping[str, Shown], counts: Counter[str]) -> None:
    first, last = pointer.get("from"), pointer.get("to")
    if not all(v is None or isinstance(v, str) for v in (first, last)):
        return
    given: str = pointer["segment"]
    shapes: list[str] = []
    sentence_of_segment: int | None = None
    if _SEGMENT.match(given):
        base = given
    elif (found := _SENTENCE.match(given)) is not None:
        base, sentence_of_segment = found[1], int(found[2])
        shapes.append("segment_from_sentence" if (first or last) else "sentence_only")
    elif (word := wordmod.parse(given)) is not None and (first or last):
        base = word[0]
        shapes.append("segment_from_word")
    else:
        return
    shown = segments.get(base)
    sentences = shown.words if shown is not None else None
    if shown is None or not sentences:
        return
    if sentence_of_segment is None and given != base:  # a word id as the segment: it must be a shown word
        _, n, w = wordmod.parse(given) or (base, 0, 0)
        if n > len(sentences) or w > len(sentences[n - 1]):
            return
    if sentence_of_segment is not None and sentence_of_segment > len(sentences):
        return
    new = dict(pointer)
    new["segment"] = base
    if sentence_of_segment is not None and not (first or last):
        new["from"] = wordmod.word_id(base, sentence_of_segment, 1)
        new["to"] = wordmod.word_id(base, sentence_of_segment, len(sentences[sentence_of_segment - 1]))
    for key, value in (("from", first), ("to", last)):
        if value is None:
            continue
        found = _SENTENCE.match(value)
        if found is None:
            continue  # a word id (or anything else): `span` below says whether it is right
        if found[1] != base or int(found[2]) > len(sentences):
            return
        n = int(found[2])
        new[key] = wordmod.word_id(base, n, 1 if key == "from" else len(sentences[n - 1]))
        shapes.append(f"{key}_sentence")
    if not shapes or isinstance(span(shown, new), Refusal):
        return
    pointer.clear()
    pointer.update(new)
    counts.update(shapes)


__all__ = ["normalise"]
