"""The key-facet guard (V7's structural part): a hard key must be one clean token, copied whole from the
source, and where a standard check exists for its type the value must pass it. Pure: no store, no model, no
clock. Structure and published algorithms only; no word of any language is known here.

`check_key(shown, pointer, facet, issuer, keys, text=...)` returns a refusal detail code, or None:

- `key_span_unresolved`: the pointer does not name words the segment showed.
- `key_span_sentences`: the span crosses a sentence boundary (a whole segment is one span only if it is one
  sentence, or a field value with no sentences).
- `key_whitespace`: whitespace inside the span. A key is one contiguous run of the source text.
- `key_no_alnum`: the span holds no letter and no digit.
- `key_invalid`: the facet has a standard check and the value fails it. The value is never repaired
  (no case change, no stripping of separators).
- `key_text_missing`: `text`, the segment's source text as the resolver reads it, was not passed. The seam
  fails closed: without the text nothing about the value can be checked.

`text` is the one parameter beyond the seam's five: `Shown` holds offsets, never text, so the value cannot be
read from it. It is keyword-only.

`validated(facet, issuer, keys)` says whether the facet has a standard validator; a key without one is
never stronger than `soft` until corroborated (that rule is the tool's). `verified(...)` is the same as
`check_key` returning None and a validator having run.

Validators, each the published algorithm (test vectors in tests/test_perception_keys.py):

- `gs1`: GS1 General Specifications, "Check digit calculation": GTIN-8, -12, -13 and -14, digits only; from
  the right, the digit before the check digit has weight 3, then 1, 3, 1, ...; the check digit makes the
  weighted sum a multiple of 10.
- `iban`: ISO 13616-1 (registry kept by SWIFT): the electronic format, upper case, no spaces: a country code
  of two letters, two check digits 02 to 98, a basic account number of letters and digits, 15 to 34
  characters in all; move the first four characters to the end, replace each letter by 10 to 35, and the
  number mod 97 must be 1 (ISO 7064 MOD 97-10). The registry's per-country length is NOT checked (the table
  is not confirmed here).
- `iso_date`: ISO 8601 calendar date, extended `YYYY-MM-DD` or basic `YYYYMMDD`, a real day of the Gregorian
  calendar, years 0001 to 9999. No catalog key facet uses it yet (dates are `when` pointers); it is here
  for a key facet that names a date.

Left out, because no primary source could be read to confirm the algorithm: the UPS `1Z` check digit, the
USPS IMpb check digit (Publication 199), and the UPU S10 check digit. A tracking number is therefore a key
without a validator.
"""

import calendar
import hashlib
import json
import re
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pisa.catalog.loader import BUILTIN_ROOT
from pisa.perception.tools import plan as planmod

KEYS_FILE = BUILTIN_ROOT / "keys.toml"
FORMAT = "keys-1"
DETAILS = (
    "key_span_unresolved",
    "key_span_sentences",
    "key_whitespace",
    "key_no_alnum",
    "key_invalid",
    "key_text_missing",
)


class KeysError(ValueError):
    pass


# -- the validators ----


def gs1(value: str) -> bool:
    """GS1 General Specifications: the check digit of a GTIN-8, -12, -13 or -14."""
    if len(value) not in (8, 12, 13, 14) or not (value.isascii() and value.isdigit()):
        return False
    body, check = value[:-1], int(value[-1])
    total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return (10 - total % 10) % 10 == check


_IBAN = re.compile(r"^[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}$")


def iban(value: str) -> bool:
    """ISO 13616-1: shape, check digits 02 to 98, and the ISO 7064 MOD 97-10 remainder of 1."""
    if _IBAN.match(value) is None or not 2 <= int(value[2:4]) <= 98:
        return False
    moved = value[4:] + value[:4]
    number = "".join(str(int(c, 36)) for c in moved)  # A = 10 ... Z = 35
    return int(number) % 97 == 1


_DATE = re.compile(r"^([0-9]{4})-?([0-9]{2})-?([0-9]{2})$")


def iso_date(value: str) -> bool:
    """ISO 8601 calendar date: `YYYY-MM-DD` or `YYYYMMDD` (never mixed), a day that exists."""
    m = _DATE.match(value)
    if m is None or ("-" in value) != (len(value) == 10):
        return False
    year, month, day = (int(g) for g in m.groups())
    if year < 1 or not 1 <= month <= 12:
        return False
    return 1 <= day <= calendar.monthrange(year, month)[1]


VALIDATORS: Mapping[str, Callable[[str], bool]] = {"gs1": gs1, "iban": iban, "iso_date": iso_date}


# -- the rules ----


@dataclass(frozen=True)
class KeyRules:
    """`rules`: (facet, issuer or None) -> validator name. `digest`: a version of the file, its own."""

    rules: Mapping[tuple[str, str | None], str]
    digest: str

    def validator(self, facet: str, issuer: str | None) -> str | None:
        """The validator for a facet: the issuer's own rule first, else the facet's."""
        if issuer:
            name = self.rules.get((facet, issuer))
            if name is not None:
                return name
        return self.rules.get((facet, None))


def load(path: Path = KEYS_FILE) -> KeyRules:
    """The rules file. Raises `KeysError` (a code, never a value) for a syntax error, an unknown field, an
    unknown validator or a repeated rule."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as error:
        raise KeysError("toml_syntax") from error
    if set(data) - {"rule"}:
        raise KeysError("unknown_key")
    rules: dict[tuple[str, str | None], str] = {}
    for row in data.get("rule", ()):
        if not isinstance(row, dict) or set(row) - {"facet", "issuer", "validator"}:
            raise KeysError("rule_shape")
        facet, issuer, name = row.get("facet"), row.get("issuer"), row.get("validator")
        if not (isinstance(facet, str) and facet and isinstance(name, str)):
            raise KeysError("rule_shape")
        if issuer is not None and not (isinstance(issuer, str) and issuer):
            raise KeysError("rule_shape")
        if name not in VALIDATORS:
            raise KeysError("unknown_validator")
        if (facet, issuer) in rules:
            raise KeysError("duplicate_rule")
        rules[facet, issuer] = name
    dumped = [[f, i, n] for (f, i), n in sorted(rules.items(), key=lambda kv: (kv[0][0], kv[0][1] or ""))]
    blob = json.dumps({"format": FORMAT, "rules": dumped}, sort_keys=True, separators=(",", ":"))
    return KeyRules(dict(rules), hashlib.sha256(blob.encode("utf-8")).hexdigest())


# -- the seam ----


def validated(facet: str, issuer: str | None, keys: KeyRules) -> bool:
    """True if a standard validator applies to this key facet."""
    return keys.validator(facet, issuer) is not None


def check_key(
    shown: planmod.Shown,
    pointer: Mapping[str, Any],
    facet: str,
    issuer: str | None,
    keys: KeyRules,
    *,
    text: str | None = None,
) -> str | None:
    """A refusal detail code for a key facet's span, or None. See the module's docstring."""
    found = planmod.span(shown, pointer)
    if isinstance(found, planmod.Refusal):
        return "key_span_unresolved"
    start, end = found
    if not _one_sentence(shown, start, end):
        return "key_span_sentences"
    if not _contiguous(shown, start, end):
        return "key_whitespace"
    if text is None:
        return "key_text_missing"
    value = text if start is None or end is None else text[start:end]
    if not value or any(c.isspace() for c in value):
        return "key_whitespace"
    if not any(c.isalnum() for c in value):
        return "key_no_alnum"
    name = keys.validator(facet, issuer)
    if name is not None and not VALIDATORS[name](value):
        return "key_invalid"
    return None


def _one_sentence(shown: planmod.Shown, start: int | None, end: int | None) -> bool:
    sentences: Sequence[Sequence[tuple[int, int]]] = shown.words or ()
    if start is None or end is None:  # the whole segment
        return len(sentences) <= 1
    return any(
        any(a == start for a, _ in s) and any(b == end for _, b in s) and start <= end for s in sentences
    )


def _contiguous(shown: planmod.Shown, start: int | None, end: int | None) -> bool:
    """No gap between the words of the span: words are every non-whitespace piece, so a gap is whitespace."""
    if start is None or end is None:
        return True  # the whole segment: the text is checked by the caller's `text`
    inside = sorted((a, b) for s in (shown.words or ()) for a, b in s if start <= a and b <= end)
    return all(inside[i][1] == inside[i + 1][0] for i in range(len(inside) - 1))


def verified(
    shown: planmod.Shown,
    pointer: Mapping[str, Any],
    facet: str,
    issuer: str | None,
    keys: KeyRules,
    *,
    text: str | None = None,
) -> bool:
    """The span is clean and a standard validator ran and passed on it."""
    return (
        validated(facet, issuer, keys) and check_key(shown, pointer, facet, issuer, keys, text=text) is None
    )


__all__ = [
    "DETAILS",
    "KEYS_FILE",
    "VALIDATORS",
    "KeyRules",
    "KeysError",
    "check_key",
    "gs1",
    "iban",
    "iso_date",
    "load",
    "validated",
    "verified",
]
