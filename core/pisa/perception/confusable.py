"""Look-alike domains: the Unicode skeleton (UTS #39) and an edit distance, over registrable domains.

**The skeleton** (UTS #39 section 4, "Confusable Detection"): `skeleton(X)` converts X to NFD, replaces each
character by its prototype in `data/confusables.txt` (Unicode's data file, Unicode License v3; version and
source in `data/README.md`), and converts the result to NFD again. "X and Y are confusable if and only if
skeleton(X) = skeleton(Y)". The mapping is case-sensitive (DIGIT ZERO maps to LATIN CAPITAL LETTER O), and
domain names are compared case-insensitively, so a domain's key casefolds before and after the skeleton.

**What is compared:** the **registrable domain** (`domains.registrable`, the Public Suffix List) without its
public suffix, as Unicode (an `xn--` label decoded): the name an organization chose. `lumen-oak.example`
gives `lumen-oak`, `mail.lumen-oak.co.uk` gives `lumen-oak`. Two domains of one registrable domain are one
organization, never look-alikes; a name under another suffix (`lumen-oak.example` against `lumen-oak.test`)
compares equal, so it is one: an organization's own domain in another country is a look-alike until the
user's word says otherwise (fail closed).

**The rule:** two domains whose registrable domains differ are look-alikes when their keys are equal (a
homoglyph: `lumen-0ak`, or a CYRILLIC SMALL LETTER O for the `o`), or when the shorter key has at least
`MIN_LENGTH` characters and the Damerau-Levenshtein distance of the keys (one insertion, deletion,
substitution or swap of two neighbours counts 1) is at most `MAX_DISTANCE` (`lumenoak`, `lumen-oal`,
`lumne-oak`). Below `MIN_LENGTH` one edit
reaches too many honest names (`ikea` and `idea`), so a short name is a look-alike by its skeleton only.

Pure: the data file is read once per process; nothing here logs.
"""

import unicodedata
from functools import cache
from pathlib import Path

from rapidfuzz.distance import DamerauLevenshtein

from pisa.perception import domains

CONFUSABLES_FILE = Path(__file__).resolve().parent / "data" / "confusables.txt"
MAX_DISTANCE = 1  # edits between two keys that still make a look-alike
MIN_LENGTH = 5  # the shorter key's length from which one edit makes a look-alike


def parse(text: str) -> dict[str, str]:
    """`confusables.txt`: each line `source ; target ; type # comment`, code points in hex; the source is one
    code point, the target one or more."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        data = line.split("#", 1)[0].strip()
        if not data:
            continue
        fields = [f.strip() for f in data.split(";")]
        if len(fields) < 2 or not fields[0] or not fields[1]:
            continue
        source = fields[0].split()
        if len(source) != 1:
            continue
        out[chr(int(source[0], 16))] = "".join(chr(int(c, 16)) for c in fields[1].split())
    return out


@cache
def prototypes() -> dict[str, str]:
    """The bundled mapping, read once."""
    return parse(CONFUSABLES_FILE.read_text(encoding="utf-8-sig"))


def skeleton(text: str) -> str:
    """UTS #39's skeleton: NFD, each character to its prototype, NFD."""
    table = prototypes()
    mapped = "".join(table.get(ch, ch) for ch in unicodedata.normalize("NFD", text))
    return unicodedata.normalize("NFD", mapped)


def key(domain: str) -> str | None:
    """The name a domain's organization chose, as compared (the module docstring); None when the domain has
    no registrable domain (a public suffix, an empty name)."""
    reg = domains.registrable(domain)
    if reg is None:
        return None
    suffix = domains.public_suffix(reg)
    name = domains.unicode_label(reg[: -(len(suffix) + 1)])
    return skeleton(name.casefold()).casefold()


def lookalike(a: str, b: str) -> bool:
    """Two domains (or addresses) of different registrable domains that a reader could take for each other
    (the module docstring's rule)."""
    ra, rb = domains.registrable(a), domains.registrable(b)
    if ra is None or rb is None or ra == rb:
        return False
    ka, kb = key(ra), key(rb)
    if ka is None or kb is None:
        return False
    if ka == kb:
        return True
    return min(len(ka), len(kb)) >= MIN_LENGTH and DamerauLevenshtein.distance(ka, kb) <= MAX_DISTANCE


__all__ = [
    "CONFUSABLES_FILE",
    "MAX_DISTANCE",
    "MIN_LENGTH",
    "key",
    "lookalike",
    "parse",
    "prototypes",
    "skeleton",
]
