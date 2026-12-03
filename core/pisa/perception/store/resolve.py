"""The pointer resolver: a segment id with optional offsets in, the exact evidence out. Pure.

`resolve(observation, pointer)` returns a `Resolved` or a `Refusal`. A pointer is `{segment, start?, end?}`
(and, only to choose between several readings of one segment, `description`): `segment` is the local id
(`s3`) or the stored id (the hex digest); `start`/`end` are offsets inside **that segment's text**, end
excluded, narrowing the span. The model never sends a quote string, and nothing here matches near-misses:
every check is an exact comparison, and a failed one is a refusal.

**What "the segment's text" and its offsets are, per selector**

- `TextPositionSelector`, `TextQuoteSelector`: the substring of the text part, in code points. The first
  selector of a list is authoritative; a `TextQuoteSelector` that follows must match the span exactly (its
  `prefix` and `suffix` too), a lone quote must occur exactly once. Offsets count from the span's start.
- `DataPositionSelector`: the bytes `[start, end)` of a blob part (read through `load_blob`) or of a text
  part's UTF-8. Offsets are byte offsets inside the range.
- `FragmentSelector`, media fragments: `t=` the time span (an open end is `None`); `xywh=` the region, in
  pixels (`percent:` needs `image_size`; the box is widened to whole pixels); `t=` refined by `xywh=` gives
  both. `page=N` of a PDF: the page, with its text when it is known (the part has one page, or the selector
  is refined by a position or quote in the rendition's text, and positions then count in the rendition).
- `FragmentSelector`, JSON Pointer: the field value of the `json` part; refined by a position or quote it
  narrows a string value. Offsets count in the string.

**Descriptions.** A segment of a media or scanned page that has a description (a transcript, a scene text, a
caption, a decoded code) resolves to the span underneath **and** carries the description's content. Offsets
then count in the description's text. A pointer into a `transcript` is mapped through `align` (word char
ranges to time ranges): every non-blank code point of the range must lie in an aligned word, and the span is
the hull of those words' times; a reading with no `align` (a scene text) maps to the segment's whole span, and
`span_exact` is false. `as_read` is true and `fidelity` is `reading` for a transcript, a scene text or any
description whose fidelity is `reading` (and for a text part of that fidelity). Code never reads a description
as evidence on its own: the span is what is stored.

**Refusals** are codes, never text (`Refusal.code`):

- `segment_unknown`: no such segment (or a named description is not on it), or a malformed pointer shape.
- `offsets_outside`: start/end are not ints with 0 <= start < end <= length, an `align` leaves part of the
  range unmapped, a time falls outside the segment's, a region is outside the image, a selector's range
  is outside its part.
- `quote_mismatch`: a quote does not match exactly where it points, occurs 0 or 2+ times when it must be
  unique, or two selectors of one segment disagree.
- `part_missing`: what the pointer needs is not there: the part, the blob bytes (no loader, or it returned
  `None` or the wrong size), the image size, the page's text, the description, the JSON field.
- `selector_unsupported`: a selector that cannot apply to its part, a combination not defined here, or offsets
  asked of something with no text.
- `pointer_resolves_to_reading_for_key` (with `for_key=True`): the evidence is a reading or a `partial`
  description; a hard key never comes from one.
"""

import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from pisa.perception.observation import JSON_POINTER, MEDIA_FRAGMENTS, PDF_FRAGMENT, segment_id

REFUSALS = (
    "segment_unknown",
    "offsets_outside",
    "quote_mismatch",
    "part_missing",
    "selector_unsupported",
    "pointer_resolves_to_reading_for_key",
)

BlobLoader = Callable[[Mapping[str, Any]], bytes | None]
"""Given a part's `blob` descriptor, its bytes (or `None` when they are not there)."""
ImageSize = Callable[[Mapping[str, Any]], tuple[int, int] | None]
"""Given a part's `blob` descriptor, the image's (width, height) in pixels (or `None`)."""


@dataclass(frozen=True)
class Refusal:
    """Why a pointer did not resolve: a code from `REFUSALS`, and the segment it named (an id, never text)."""

    code: str
    segment: str = ""


@dataclass(frozen=True)
class Resolved:
    """The exact evidence a pointer names.

    `kind` is `text`, `bytes`, `time`, `region`, `page` or `field`. `start`/`end` are code points (bytes for
    `bytes`) in the part's text, the rendition's text, the JSON string or the description's text (see
    `description`). `t` is (start, end) in seconds, `end` None when open; `region` is (x, y, width, height) in
    pixels, or None when the selector is percent and no image size was given."""

    segment: str
    part: str
    kind: str
    fidelity: str
    as_read: bool = False
    partial: bool = False
    text: str | None = None
    value: Any = None
    data: bytes | None = None
    start: int | None = None
    end: int | None = None
    t: tuple[float, float | None] | None = None
    region: tuple[int, int, int, int] | None = None
    page: int | None = None
    pointer: str | None = None
    description: str | None = None
    text_part: str | None = None
    span_exact: bool = True


class _Refuse(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _no(code: str) -> _Refuse:
    return _Refuse(code)


# -- parsing the selector values -----------------------------------------------------------------------------

_NUM = r"\d+(?:\.\d+)?"
_CLOCK = rf"(?:{_NUM}|\d+:\d{{2}}:\d{{2}}(?:\.\d+)?)"
_T = re.compile(rf"^t=(?:npt:)?(?:({_CLOCK}),({_CLOCK})|({_CLOCK})|,({_CLOCK}))$")
_XYWH = re.compile(rf"^xywh=(?:(pixel|percent):)?({_NUM}),({_NUM}),({_NUM}),({_NUM})$")
_PAGE = re.compile(r"^page=([1-9][0-9]*)$")


def _seconds(text: str) -> float:
    if ":" in text:
        h, m, s = text.split(":")
        return int(h) * 3600 + int(m) * 60 + float(s)
    return float(text)


def _parse_t(value: str) -> tuple[float, float | None]:
    m = _T.match(value)
    if m is None:
        raise _no("selector_unsupported")
    if m.group(1) is not None:
        a, b = _seconds(m.group(1)), _seconds(m.group(2))
        if not a < b:
            raise _no("selector_unsupported")
        return a, b
    if m.group(3) is not None:
        return _seconds(m.group(3)), None
    return 0.0, _seconds(m.group(4))


def _parse_xywh(value: str) -> tuple[str, tuple[Fraction, Fraction, Fraction, Fraction]]:
    m = _XYWH.match(value)
    if m is None:
        raise _no("selector_unsupported")
    x, y, w, h = (Fraction(g) for g in m.groups()[1:])
    unit = m.group(1) or "pixel"
    if w <= 0 or h <= 0 or (unit == "percent" and (x + w > 100 or y + h > 100)):
        raise _no("selector_unsupported")
    return unit, (x, y, w, h)


def _region(
    value: str, blob: Mapping[str, Any] | None, image_size: ImageSize | None
) -> tuple[int, int, int, int] | None:
    unit, (x, y, w, h) = _parse_xywh(value)
    size = image_size(blob) if image_size is not None and blob is not None else None
    if unit == "percent":
        if size is None:
            return None
        width, height = size
        x0, y0 = math.floor(x * width / 100), math.floor(y * height / 100)
        x1, y1 = math.ceil((x + w) * width / 100), math.ceil((y + h) * height / 100)
        return x0, y0, x1 - x0, y1 - y0
    if any(v.denominator != 1 for v in (x, y, w, h)):
        raise _no("selector_unsupported")
    box = (int(x), int(y), int(w), int(h))
    if size is not None and (box[0] + box[2] > size[0] or box[1] + box[3] > size[1]):
        raise _no("offsets_outside")
    return box


# -- the pointer ---------------------------------------------------------------------------------------------


def _offset(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise _no("offsets_outside")
    return value


def _narrow(length: int, start: int | None, end: int | None) -> tuple[int, int]:
    """The range of a span of `length` that a pointer's offsets name; whole when it names none."""
    if start is None and end is None:
        return 0, length
    s = 0 if start is None else start
    e = length if end is None else end
    if not 0 <= s < e <= length:
        raise _no("offsets_outside")
    return s, e


def _find_once(text: str, quote: Mapping[str, Any]) -> tuple[int, int]:
    """The one place a quote occurs, with its prefix and suffix; any other count is a mismatch."""
    exact = quote["exact"]
    pre, post = quote.get("prefix", ""), quote.get("suffix", "")
    if exact == "":
        raise _no("quote_mismatch")
    hits: list[int] = []
    at = text.find(pre + exact + post)
    while at != -1:
        hits.append(at + len(pre))
        at = text.find(pre + exact + post, at + 1)
    if len(hits) != 1:
        raise _no("quote_mismatch")
    return hits[0], hits[0] + len(exact)


def _quote_holds(text: str, quote: Mapping[str, Any], start: int, end: int) -> bool:
    pre, post = quote.get("prefix", ""), quote.get("suffix", "")
    return text[start:end] == quote["exact"] and text[:start].endswith(pre) and text[end:].startswith(post)


def _text_span(text: str, selectors: Sequence[Mapping[str, Any]]) -> tuple[int, int]:
    """The span the authoritative (first) selector names in `text`, every later one verified against it."""
    first = selectors[0]
    if first["type"] == "TextPositionSelector":
        start, end = first["start"], first["end"]
        if not 0 <= start <= end <= len(text):
            raise _no("offsets_outside")
    elif first["type"] == "TextQuoteSelector":
        start, end = _find_once(text, first)
    else:
        raise _no("selector_unsupported")
    for other in selectors[1:]:
        if other["type"] == "TextQuoteSelector":
            if not _quote_holds(text, other, start, end):
                raise _no("quote_mismatch")
        elif other["type"] == "TextPositionSelector":
            if (other["start"], other["end"]) != (start, end):
                raise _no("quote_mismatch")
        else:
            raise _no("selector_unsupported")
    return start, end


def _refined_text(refined: Mapping[str, Any] | None, text: str, whole: tuple[int, int]) -> tuple[int, int]:
    """The span `refinedBy` names in `text` (absolute positions), or `whole` when there is no refinement."""
    if refined is None:
        return whole
    if "refinedBy" in refined or refined["type"] not in ("TextPositionSelector", "TextQuoteSelector"):
        raise _no("selector_unsupported")
    return _text_span(text, [refined])


# -- JSON Pointer --------------------------------------------------------------------------------------------

_INDEX = re.compile(r"^(0|[1-9][0-9]*)$")


def _walk(doc: Any, pointer: str) -> Any:
    node = doc
    if pointer == "":
        return node
    if not pointer.startswith("/"):
        raise _no("selector_unsupported")
    for raw in pointer.split("/")[1:]:
        token = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, Mapping) and token in node:
            node = node[token]
        elif isinstance(node, list) and _INDEX.match(token) and int(token) < len(node):
            node = node[int(token)]
        else:
            raise _no("part_missing")
    return node


# -- the resolver --------------------------------------------------------------------------------------------

_READING_KINDS = ("transcript", "scene_text")


@dataclass
class _Ctx:
    obs: Mapping[str, Any]
    segment: Mapping[str, Any]
    part: Mapping[str, Any]
    start: int | None
    end: int | None
    description: str | None
    load_blob: BlobLoader | None
    image_size: ImageSize | None

    @property
    def sid(self) -> str:
        return self.segment["id"]


def _text_result(ctx: _Ctx, s: int, e: int) -> Resolved:
    """A text span of a text part, narrowed by the pointer's offsets."""
    text = ctx.part["text"]
    ns, ne = _narrow(e - s, ctx.start, ctx.end)
    a, b = s + ns, s + ne
    return Resolved(
        segment=ctx.sid,
        part=ctx.part["id"],
        kind="text",
        fidelity=ctx.part["fidelity"],
        as_read=ctx.part["fidelity"] == "reading",
        text=text[a:b],
        start=a,
        end=b,
    )


def _text_selected(ctx: _Ctx, selectors: Sequence[Mapping[str, Any]]) -> Resolved:
    if "text" not in ctx.part:
        raise _no("selector_unsupported")
    s, e = _text_span(ctx.part["text"], selectors)
    return _text_result(ctx, s, e)


def _data(ctx: _Ctx, selectors: Sequence[Mapping[str, Any]]) -> Resolved:
    sel = selectors[0]
    if len(selectors) != 1:
        raise _no("selector_unsupported")
    part = ctx.part
    if "blob" in part:
        size = part["blob"]["size"]
    elif "text" in part:
        size = len(part["text"].encode("utf-8"))
    else:
        raise _no("selector_unsupported")
    if not 0 <= sel["start"] <= sel["end"] <= size:
        raise _no("offsets_outside")
    ns, ne = _narrow(sel["end"] - sel["start"], ctx.start, ctx.end)
    a, b = sel["start"] + ns, sel["start"] + ne
    if "blob" in part:
        raw = ctx.load_blob(part["blob"]) if ctx.load_blob is not None else None
        if raw is None or len(raw) != size:
            raise _no("part_missing")
    else:
        raw = part["text"].encode("utf-8")
    return Resolved(
        segment=ctx.sid,
        part=part["id"],
        kind="bytes",
        fidelity=part["fidelity"],
        as_read=part["fidelity"] == "reading",
        data=raw[a:b],
        start=a,
        end=b,
    )


def _description(ctx: _Ctx) -> Mapping[str, Any] | None:
    mine = [d for d in ctx.obs["data"].get("descriptions", ()) if d["segment"] == ctx.sid]
    if ctx.description is not None:
        named = [d for d in mine if d["id"] == ctx.description]
        if not named:
            raise _no("segment_unknown")
        return named[0]
    return mine[0] if mine else None


def _align_time(
    desc: Mapping[str, Any], start: int, end: int, span: tuple[float, float | None]
) -> tuple[float, float]:
    """The time hull of the words covering `text[start:end]`; refuses when a code point is unmapped."""
    text = desc["text"]
    words = [w for w in desc["align"] if w[0] < end and w[1] > start]
    if not words:
        raise _no("offsets_outside")
    for at in range(start, end):
        if not text[at].isspace() and not any(w[0] <= at < w[1] for w in words):
            raise _no("offsets_outside")
    t0, t1 = min(w[2] for w in words), max(w[3] for w in words)
    if t0 < span[0] or (span[1] is not None and t1 > span[1]) or not t0 < t1:
        raise _no("offsets_outside")
    return t0, t1


def _with_description(ctx: _Ctx, base: Resolved) -> Resolved:
    """Attach the description under a media or scanned-page span, mapping offsets through `align`."""
    desc = _description(ctx)
    asked = ctx.start is not None or ctx.end is not None
    if desc is None:
        if asked or ctx.description is not None:
            raise _no("part_missing")
        return base
    reading = desc["kind"] in _READING_KINDS or desc["fidelity"] == "reading"
    fields: dict[str, Any] = {
        "as_read": reading,
        "fidelity": "reading" if reading else desc["fidelity"],
        "partial": bool(desc.get("partial", False)),
        "description": desc["id"],
    }
    if "text" in desc:
        text = desc["text"]
        s, e = _narrow(len(text), ctx.start, ctx.end)
        fields.update(text=text[s:e], start=s, end=e)
        if asked and base.t is not None and "align" in desc:
            fields["t"] = _align_time(desc, s, e, base.t)
        elif asked:
            fields["span_exact"] = False
    else:
        if asked:
            raise _no("selector_unsupported")
        fields["value"] = desc.get("json")
    return Resolved(**{**base.__dict__, **fields})


def _media(ctx: _Ctx, sel: Mapping[str, Any]) -> Resolved:
    part = ctx.part
    if "blob" not in part:
        raise _no("selector_unsupported")
    value: str = sel["value"]
    blob = part["blob"]
    t = region = None
    kind = "time" if value.startswith("t=") else "region"
    if kind == "time":
        t = _parse_t(value)
        inner = sel.get("refinedBy")
        if inner is not None:
            if inner["type"] != "FragmentSelector" or inner["conformsTo"] != MEDIA_FRAGMENTS:
                raise _no("selector_unsupported")
            if "refinedBy" in inner or not inner["value"].startswith("xywh="):
                raise _no("selector_unsupported")
            region = _region(inner["value"], blob, ctx.image_size)
    else:
        if "refinedBy" in sel:
            raise _no("selector_unsupported")
        region = _region(value, blob, ctx.image_size)
    base = Resolved(
        segment=ctx.sid, part=part["id"], kind=kind, fidelity=part["fidelity"], t=t, region=region
    )
    return _with_description(ctx, base)


def _page(ctx: _Ctx, sel: Mapping[str, Any]) -> Resolved:
    part = ctx.part
    if "blob" not in part:
        raise _no("selector_unsupported")
    m = _PAGE.match(sel["value"])
    if m is None:
        raise _no("selector_unsupported")
    number = int(m.group(1))
    parts = ctx.obs["data"]["parts"]
    layers = [
        p for p in parts if p.get("derived_from") == part["id"] and "text" in p and p["fidelity"] != "reading"
    ]
    pages = sum(1 for s in ctx.obs["data"]["segments"] if s["part"] == part["id"] and _is_page(s["selector"]))
    refined = sel.get("refinedBy")
    base = Resolved(segment=ctx.sid, part=part["id"], kind="page", fidelity=part["fidelity"], page=number)
    asked = ctx.start is not None or ctx.end is not None
    if not layers:
        if refined is not None:
            raise _no("part_missing")
        return _with_description(ctx, base)  # a scan: its text is a reading, if any
    layer = layers[0]
    text = layer["text"]
    if refined is None and not (pages == 1 and number == 1):
        if asked:
            raise _no("selector_unsupported")
        return base  # the page's own text is not separable from the layer
    s, e = _refined_text(refined, text, (0, len(text)))
    ns, ne = _narrow(e - s, ctx.start, ctx.end)
    a, b = s + ns, s + ne
    return Resolved(
        **{
            **base.__dict__,
            "fidelity": layer["fidelity"],
            "as_read": False,
            "text": text[a:b],
            "start": a,
            "end": b,
            "text_part": layer["id"],
        }
    )


def _is_page(selector: Any) -> bool:
    first = selector[0] if isinstance(selector, list) else selector
    return first["type"] == "FragmentSelector" and first["conformsTo"] == PDF_FRAGMENT


def _field(ctx: _Ctx, sel: Mapping[str, Any]) -> Resolved:
    part = ctx.part
    if "json" not in part:
        raise _no("selector_unsupported")
    value = _walk(part["json"], sel["value"])
    refined = sel.get("refinedBy")
    asked = ctx.start is not None or ctx.end is not None
    base = Resolved(
        segment=ctx.sid,
        part=part["id"],
        kind="field",
        fidelity=part["fidelity"],
        as_read=part["fidelity"] == "reading",
        value=value,
        pointer=sel["value"],
    )
    if refined is None and not asked:
        return Resolved(**{**base.__dict__, "text": value if isinstance(value, str) else None})
    if not isinstance(value, str):
        raise _no("selector_unsupported")
    s, e = _refined_text(refined, value, (0, len(value)))
    ns, ne = _narrow(e - s, ctx.start, ctx.end)
    a, b = s + ns, s + ne
    return Resolved(**{**base.__dict__, "value": value[a:b], "text": value[a:b], "start": a, "end": b})


def _dispatch(ctx: _Ctx) -> Resolved:
    selectors: list[Mapping[str, Any]] = (
        list(ctx.segment["selector"])
        if isinstance(ctx.segment["selector"], list)
        else [ctx.segment["selector"]]
    )
    first = selectors[0]
    kind = first["type"]
    if kind in ("TextPositionSelector", "TextQuoteSelector"):
        return _text_selected(ctx, selectors)
    if kind == "DataPositionSelector":
        return _data(ctx, selectors)
    if kind != "FragmentSelector" or len(selectors) != 1:
        raise _no("selector_unsupported")
    conforms = first["conformsTo"]
    if conforms == MEDIA_FRAGMENTS:
        return _media(ctx, first)
    if conforms == PDF_FRAGMENT:
        return _page(ctx, first)
    if conforms == JSON_POINTER:
        return _field(ctx, first)
    raise _no("selector_unsupported")


def _find_segment(obs: Mapping[str, Any], wanted: str) -> Mapping[str, Any]:
    for seg in obs["data"]["segments"]:
        if seg["id"] == wanted:
            return seg
    for seg in obs["data"]["segments"]:  # the stored id: a hash of (observation, part, selector)
        if segment_id(obs["id"], seg["part"], seg["selector"]) == wanted:
            return seg
    raise _no("segment_unknown")


def resolve(
    observation: Mapping[str, Any],
    pointer: Mapping[str, Any],
    *,
    for_key: bool = False,
    load_blob: BlobLoader | None = None,
    image_size: ImageSize | None = None,
) -> Resolved | Refusal:
    """The evidence `pointer` names in `observation`, or the code of the first reason it cannot be had.

    `for_key` is set by a caller that wants a hard key: a reading, or a `partial` description, is refused with
    `pointer_resolves_to_reading_for_key`. `load_blob` and `image_size` take a part's `blob` descriptor; the
    resolver reads no store and no file."""
    wanted = pointer.get("segment") if isinstance(pointer, Mapping) else None
    name = wanted if isinstance(wanted, str) else ""
    try:
        if not isinstance(wanted, str):
            raise _no("segment_unknown")
        description = pointer.get("description")
        if description is not None and not isinstance(description, str):
            raise _no("segment_unknown")
        segment = _find_segment(observation, wanted)
        part = next((p for p in observation["data"]["parts"] if p["id"] == segment["part"]), None)
        if part is None:
            raise _no("part_missing")
        ctx = _Ctx(
            observation,
            segment,
            part,
            _offset(pointer.get("start")),
            _offset(pointer.get("end")),
            description,
            load_blob,
            image_size,
        )
        found = _dispatch(ctx)
        if for_key and (found.as_read or found.partial):
            raise _no("pointer_resolves_to_reading_for_key")
        return found
    except _Refuse as refused:
        return Refusal(refused.code, name if _is_id(name) else "")


def _is_id(name: str) -> bool:
    """Only an id-shaped name is echoed back; a pointer's segment is model output, never trusted as text."""
    return re.fullmatch(r"s[0-9]+|[a-f0-9]{64}", name) is not None
