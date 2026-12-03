"""The observation: canonical JSON, the three ids, and `validate`.

Pure: nothing here reads a store, a clock or the network; the only file read is the packaged JSON Schema.

**Canonical JSON** (`canonical`) follows RFC 8785 for the data we hold: objects with keys sorted by UTF-16
code unit, no white space, strings in UTF-8 with only the escapes RFC 8785 names, `null`, `true`, `false`.
Numbers covered: integers within +-(2^53 - 1), and finite floats printed as ECMAScript prints a Number (the
shortest digits that read back; a plain form from 1e-6 up to 1e21, an exponent form outside that; `-0` as
`0`). Not covered, and refused with `ValueError`: NaN, infinities, integers beyond the 2^53 range (a JSON
reader would have rounded them), and strings with a lone surrogate. Keys and strings are not normalised (RFC
8785 does not): text parts are normalised before they are hashed (`part_digest`), not by `canonical`.

**Ids.** `part_digest(part)`: a blob part's own digest; a text part: sha256 of the UTF-8 of its NFC, LF-only
text; a json part: sha256 of its canonical JSON; all as `sha256:<hex>`. `observation_id`: sha256 of the
canonical JSON of the object `{"channel", "parts": [part digests in part order], "revision", "source",
"subject"}`. The channel is hashed because one mail that arrives through two channels is two observations
(each keeps the rules of its own channel, and neither is ever re-labelled as the other): their `source`,
`subject`, `revision` and parts are equal, so without it the two would collapse into one id. The account
class is not hashed: a capture is in one class or the other, never both.
`segment_id`: sha256 (hex) of the canonical JSON of the array `[observation id, part id, selector]`, where the
selector is the segment's `selector` value as stored (one selector, or the list of alternatives in order).

**`validate`** returns `Problem(code, pointer)` values. The pointer is an RFC 6901 pointer into the
observation; neither field ever carries text from the observation. It runs the JSON Schema first; if that
finds anything it stops (the format rules read fields the schema has not vouched for), else it runs the
format rules, each with its own code. The codes:

- `schema_*`: the JSON Schema (see `schema_check`); a photo, video or audio sense without a filter result is
  `schema_required` at `/data/privacy/filter`.
- `time_mismatch`: `time` equals `data.times.captured`.
- `adapter_ingested`, `adapter_trust_level`: an adapter sends no `times.ingested` and no `trust.level`.
- `duplicate_id`: part, segment and description ids are unique (reported at the second one).
- `unresolved_ref`: `segment.part`, `description.segment`, `part.derived_from`, `part.parent` name a real id.
- `text_not_normalised`: inline text is NFC with LF line ends (selectors count its code points).
- `selector_part_kind`: the selector type fits the part (text selectors a text part, a JSON Pointer a json
  part, a media fragment or `page=` a blob part, a byte range a blob or text part).
- `selector_range`: a position selector lies inside its part (end excluded), start <= end.
- `selector_quote_mismatch`: a `TextQuoteSelector` matches the span exactly (with its position alternative),
  or occurs in the text.
- `selector_fragment`: a `FragmentSelector` value parses for its `conformsTo`; a JSON Pointer resolves.
- `sense_unknown`, `type_mismatch`, `record_unknown`: the sense is in the catalog; `type` is
  `pisa.obs.<sense>.<record>` with the record declared.
- `channel_not_allowed`: `data.channel` is one the sense's catalog entry lists.
- `account_class_disabled`: `data.account_class` is one the sense's catalog entry lists (`work` is in no
  entry: it stays off until the catalog enables it).
- `retention_class_channel`: when the catalog's per-channel retention names a class for this sense and
  channel, `retention.class` is that class.
- `retention_class_unknown`, `retention_until_lengthens`: the class exists and is not graph-only; `until` is
  no later than `captured` plus the class's longest fixed period (a class with none is shortened by any date).
- `cloud_above_ceiling`: `privacy.cloud` is not above the sense's ceiling (never < codes_only < consent <
  allowed).
- `filter_required`: the sense's catalog entry demands a filter result and there is none.
- `part_not_canonical`: a json part holds a value `canonical` refuses.
- `id_mismatch`: `id` equals `observation_id(...)` recomputed.
"""

import hashlib
import json
import math
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import cache
from importlib import resources
from typing import Any

from pisa.catalog.loader import Catalog
from pisa.catalog.models import CLOUD_ORDER, InDays, Sense
from pisa.perception.schema_check import check as schema_check

SCHEMA_ID = "urn:pisa:schema:observation:1"
_MAX_SAFE = 2**53 - 1
MEDIA_FRAGMENTS = "http://www.w3.org/TR/media-frags/"
PDF_FRAGMENT = "http://tools.ietf.org/rfc/rfc3778"
JSON_POINTER = "https://www.rfc-editor.org/rfc/rfc6901"


@cache
def schema() -> dict[str, Any]:
    """The observation JSON Schema, as packaged."""
    text = resources.files("pisa.perception").joinpath("schema/observation-1.json").read_text("utf-8")
    return json.loads(text)


# -- canonical JSON ----------------------------------------------------------------------------------------


def _number(value: float) -> str:
    """ECMAScript `Number.prototype.toString` for a finite double."""
    if math.isnan(value) or math.isinf(value):
        raise ValueError("number_not_finite")
    if value == 0:
        return "0"
    # `repr` gives the shortest digits that read back; ECMAScript wants the same digits, laid out its way.
    _, raw, exponent = Decimal(repr(abs(value))).as_tuple()
    assert isinstance(exponent, int)
    all_digits = "".join(map(str, raw))
    digits = all_digits.rstrip("0")
    k = len(digits)
    n = k + exponent + (len(all_digits) - k)  # abs(value) = 0.<digits> * 10**n
    if k <= n <= 21:
        body = digits + "0" * (n - k)
    elif 0 < n <= 21:
        body = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        body = "0." + "0" * -n + digits
    else:
        e = n - 1
        body = digits[0] + ("." + digits[1:] if k > 1 else "") + f"e{'+' if e >= 0 else '-'}{abs(e)}"
    return ("-" if value < 0 else "") + body


def _string(value: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("lone_surrogate") from None
    return json.dumps(value, ensure_ascii=False)


def _utf16_key(key: str) -> bytes:
    return key.encode("utf-16-be", "surrogatepass")


def canonical(value: Any) -> str:
    """RFC 8785 canonical JSON of `value` (see the module docstring for the number cases it covers)."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, int):
        if abs(value) > _MAX_SAFE:
            raise ValueError("integer_out_of_range")
        return str(value)
    if isinstance(value, float):
        return _number(value)
    if isinstance(value, Mapping):
        if not all(isinstance(k, str) for k in value):
            raise ValueError("key_not_a_string")
        items = sorted(value.items(), key=lambda kv: _utf16_key(kv[0]))
        return "{" + ",".join(f"{_string(k)}:{canonical(v)}" for k, v in items) + "}"
    if isinstance(value, Sequence) and not isinstance(value, bytes | bytearray):
        return "[" + ",".join(canonical(v) for v in value) + "]"
    raise ValueError("not_json")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalise_text(text: str) -> str:
    """NFC and LF line ends: the form an inline text part must have."""
    return unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n"))


# -- ids ---------------------------------------------------------------------------------------------------


def part_digest(part: Mapping[str, Any]) -> str:
    """The content digest of one part, as `sha256:<hex>`."""
    if "blob" in part:
        return part["blob"]["digest"]
    if "text" in part:
        return "sha256:" + _sha(normalise_text(part["text"]))
    return "sha256:" + _sha(canonical(part["json"]))


def observation_id(
    source: str, subject: str, revision: str, parts: Sequence[Mapping[str, Any]], channel: str
) -> str:
    key = {
        "channel": channel,
        "source": source,
        "subject": subject,
        "revision": revision,
        "parts": [part_digest(p) for p in parts],
    }
    return "sha256:" + _sha(canonical(key))


def segment_id(obs_id: str, part_id: str, selector: Any) -> str:
    """The stored id of a segment: hex sha256 of the canonical JSON of `[obs_id, part_id, selector]`."""
    return _sha(canonical([obs_id, part_id, selector]))


# -- problems ----------------------------------------------------------------------------------------------


@dataclass(frozen=True, order=True)
class Problem:
    """A code and a JSON Pointer into the observation. Never text from the observation."""

    code: str
    pointer: str

    def __str__(self) -> str:
        return f"{self.code} {self.pointer or '#'}"


def _esc(token: object) -> str:
    return str(token).replace("~", "~0").replace("/", "~1")


# -- selectors ---------------------------------------------------------------------------------------------

_NUM = r"(?:\d+(?:\.\d+)?)"
_NPT_TIME = rf"(?:{_NUM}|\d+:\d{{2}}:\d{{2}}(?:\.\d+)?)"
_T = re.compile(rf"^t=(?:npt:)?(?:({_NPT_TIME}),({_NPT_TIME})|({_NPT_TIME})|,({_NPT_TIME}))$")
_XYWH = re.compile(rf"^xywh=(?:(pixel|percent):)?({_NUM}),({_NUM}),({_NUM}),({_NUM})$")
_PAGE = re.compile(r"^page=[1-9][0-9]*$")
_POINTER = re.compile(r"^(/([^/~]|~[01])*)*$")
_INDEX = re.compile(r"^(0|[1-9][0-9]*)$")


def _seconds(text: str) -> float:
    if ":" in text:
        h, m, s = text.split(":")
        return int(h) * 3600 + int(m) * 60 + float(s)
    return float(text)


def _fragment_ok(conforms: str, value: str) -> bool:
    if conforms == PDF_FRAGMENT:
        return bool(_PAGE.match(value))
    if conforms == MEDIA_FRAGMENTS:
        if m := _T.match(value):
            if m.group(1) is not None:
                return _seconds(m.group(1)) < _seconds(m.group(2))
            return True
        if m := _XYWH.match(value):
            x, y, w, h = (float(g) for g in m.groups()[1:])
            if m.group(1) == "percent":
                return x + w <= 100 and y + h <= 100 and w > 0 and h > 0
            return w > 0 and h > 0 and all(g.isdigit() for g in m.groups()[1:])
        return False
    return bool(_POINTER.match(value))  # JSON Pointer; resolution is checked against the part


def _resolve_pointer(doc: Any, pointer: str) -> bool:
    node = doc
    for raw in pointer.split("/")[1:]:
        token = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, Mapping) and token in node:
            node = node[token]
        elif isinstance(node, list) and _INDEX.match(token) and int(token) < len(node):
            node = node[int(token)]
        else:
            return False
    return True


def _check_selector(
    sel: Mapping[str, Any],
    part: Mapping[str, Any],
    ptr: str,
    position: Mapping[str, Any] | None,
    out: list[Problem],
    *,
    refined: bool = False,
) -> None:
    kind = sel["type"]
    text = part.get("text")
    if kind in ("TextPositionSelector", "TextQuoteSelector") and not refined:
        if text is None:
            out.append(Problem("selector_part_kind", ptr))
            return
        if kind == "TextPositionSelector":
            if sel["start"] > sel["end"] or sel["end"] > len(text):
                out.append(Problem("selector_range", ptr))
        else:
            exact, pre, post = sel["exact"], sel.get("prefix", ""), sel.get("suffix", "")
            if position is not None and position["start"] <= position["end"] <= len(text):
                lo, hi = position["start"], position["end"]
                ok = text[lo:hi] == exact and text[:lo].endswith(pre) and text[hi:].startswith(post)
            else:
                ok = exact != "" and (pre + exact + post) in text
            if not ok:
                out.append(Problem("selector_quote_mismatch", ptr))
    elif kind == "DataPositionSelector" and not refined:
        if "blob" in part:
            size = part["blob"]["size"]
        elif text is not None:
            size = len(text.encode("utf-8"))
        else:
            out.append(Problem("selector_part_kind", ptr))
            return
        if sel["start"] > sel["end"] or sel["end"] > size:
            out.append(Problem("selector_range", ptr))
    elif kind == "FragmentSelector":
        conforms, value = sel["conformsTo"], sel["value"]
        if not _fragment_ok(conforms, value):
            out.append(Problem("selector_fragment", ptr))
        elif conforms == JSON_POINTER:
            if "json" not in part:
                out.append(Problem("selector_part_kind", ptr))
            elif not _resolve_pointer(part["json"], value):
                out.append(Problem("selector_fragment", ptr))
        elif "blob" not in part and not refined:
            out.append(Problem("selector_part_kind", ptr))
        if "refinedBy" in sel:
            _check_selector(sel["refinedBy"], part, f"{ptr}/refinedBy", None, out, refined=True)


def _check_segment_selectors(
    i: int, seg: Mapping[str, Any], part: Mapping[str, Any], out: list[Problem]
) -> None:
    base = f"/data/segments/{i}/selector"
    sel = seg["selector"]
    if isinstance(sel, Mapping):
        _check_selector(sel, part, base, None, out)
        return
    position = next((s for s in sel if s["type"] == "TextPositionSelector"), None)
    for j, one in enumerate(sel):
        _check_selector(one, part, f"{base}/{j}", position, out)


# -- validate ----------------------------------------------------------------------------------------------


def _unique(items: Sequence[Mapping[str, Any]], pointer: str, out: list[Problem]) -> set[str]:
    seen: set[str] = set()
    for i, item in enumerate(items):
        if item["id"] in seen:
            out.append(Problem("duplicate_id", f"{pointer}/{i}/id"))
        seen.add(item["id"])
    return seen


def _longest_days(span: object) -> int | None:
    """The fixed number of days of a span, or None when it has no fixed bound."""
    return span.days if isinstance(span, InDays) else None


def channel_class(catalog: Catalog, sense: str, channel: str) -> str | None:
    """The class the catalog gives `sense` arriving through `channel`, or None (the sense's own)."""
    for name, override in catalog.retention.channels.items():
        if name == channel:
            return override.classes.get(sense)
    return None


def _check_catalog(obs: Mapping[str, Any], catalog: Catalog, out: list[Problem]) -> None:
    data = obs["data"]
    sense: Sense | None = catalog.senses.get(data["sense"])
    if sense is None:
        out.append(Problem("sense_unknown", "/data/sense"))
    else:
        prefix = f"pisa.obs.{data['sense']}."
        rest = obs["type"][len(prefix) :]
        if not obs["type"].startswith(prefix):
            out.append(Problem("type_mismatch", "/type"))
        elif rest not in sense.source.records:
            out.append(Problem("record_unknown", "/type"))
        if data["channel"] not in sense.source.channels:
            out.append(Problem("channel_not_allowed", "/data/channel"))
        if data["account_class"] not in sense.source.account_classes:
            out.append(Problem("account_class_disabled", "/data/account_class"))
        forced = channel_class(catalog, data["sense"], data["channel"])
        if forced is not None and data["retention"]["class"] != forced:
            out.append(Problem("retention_class_channel", "/data/retention/class"))
        privacy = data["privacy"]
        if CLOUD_ORDER.index(privacy["cloud"]) > CLOUD_ORDER.index(sense.policy.cloud):
            out.append(Problem("cloud_above_ceiling", "/data/privacy/cloud"))
        if sense.policy.filter == "required" and "filter" not in privacy:
            out.append(Problem("filter_required", "/data/privacy"))
    ret = data["retention"]
    decl = catalog.retention.classes.get(ret["class"])
    if decl is None or decl.graph_only:
        out.append(Problem("retention_class_unknown", "/data/retention/class"))
    elif "until" in ret:
        days = [d for d in (_longest_days(decl.raw), _longest_days(decl.derived)) if d is not None]
        if days:  # a class with no fixed bound is shortened by any `until`
            limit = _parse_time(data["times"]["captured"]) + timedelta(days=max(days))
            if _parse_time(ret["until"]) > limit:
                out.append(Problem("retention_until_lengthens", "/data/retention/until"))


_TS = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[Tt](\d{2}):(\d{2}):(\d{2})(?:\.\d+)?(?:[Zz]|([+-])(\d{2}):(\d{2}))$"
)


def _parse_time(value: str) -> datetime:
    """An RFC 3339 timestamp the schema has accepted, in UTC, to the second (a leap second counts as :59)."""
    m = _TS.match(value)
    assert m is not None
    y, mo, d, h, mi, s = (int(g) for g in m.groups()[:6])
    moment = datetime(y, mo, d, h, mi, min(s, 59), tzinfo=UTC)
    if m.group(7):
        offset = timedelta(hours=int(m.group(8)), minutes=int(m.group(9)))
        moment = moment - offset if m.group(7) == "+" else moment + offset
    return moment


def validate(obs: Mapping[str, Any], catalog: Catalog) -> list[Problem]:
    """Every way `obs` breaks the schema or the format rules that need no store. Empty when it is whole."""
    found = schema_check(schema(), obs)
    if found:
        return sorted({Problem(code, ptr) for code, ptr in found})
    out: list[Problem] = []
    data = obs["data"]
    if obs["time"] != data["times"]["captured"]:
        out.append(Problem("time_mismatch", "/time"))
    if "ingested" in data["times"]:
        out.append(Problem("adapter_ingested", "/data/times/ingested"))
    if "level" in data["trust"]:
        out.append(Problem("adapter_trust_level", "/data/trust/level"))
    parts: list[Mapping[str, Any]] = data["parts"]
    segments: list[Mapping[str, Any]] = data["segments"]
    descriptions: list[Mapping[str, Any]] = data.get("descriptions", [])
    part_ids = _unique(parts, "/data/parts", out)
    segment_ids = _unique(segments, "/data/segments", out)
    _unique(descriptions, "/data/descriptions", out)
    by_id = {p["id"]: p for p in parts}
    loose: set[str] = set()  # parts whose text is not in stored form: a selector into it means nothing
    for i, part in enumerate(parts):
        for field in ("derived_from", "parent"):
            if field in part and part[field] not in part_ids:
                out.append(Problem("unresolved_ref", f"/data/parts/{i}/{field}"))
        if "text" in part and normalise_text(part["text"]) != part["text"]:
            out.append(Problem("text_not_normalised", f"/data/parts/{i}/text"))
            loose.add(part["id"])
    for i, seg in enumerate(segments):
        if seg["part"] not in part_ids:
            out.append(Problem("unresolved_ref", f"/data/segments/{i}/part"))
        elif seg["part"] not in loose:
            _check_segment_selectors(i, seg, by_id[seg["part"]], out)
    for i, desc in enumerate(descriptions):
        if desc["segment"] not in segment_ids:
            out.append(Problem("unresolved_ref", f"/data/descriptions/{i}/segment"))
    _check_catalog(obs, catalog, out)
    try:
        expected = observation_id(
            obs["source"], obs["subject"], data["ref"]["revision"], parts, data["channel"]
        )
    except ValueError:
        out.append(Problem("part_not_canonical", "/data/parts"))
    else:
        if obs["id"] != expected:
            out.append(Problem("id_mismatch", "/id"))
    return sorted(set(out))
