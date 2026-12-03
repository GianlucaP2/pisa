"""Domain names by structure: the Public Suffix List, and the organizational domain it gives.

**The list.** `data/public_suffix_list.dat` is the Public Suffix List (publicsuffix.org, MPL-2.0; the version
and source are in `data/README.md`), bundled unchanged. Both of its sections are read, the ICANN domains and
the private ones (a hosting service's `github.io`, a shop platform's subdomains): a name under a private
suffix belongs to whoever registered it there, never to the platform, so two shops on one platform are two
organizations. Reading only the ICANN section would join them (a false "same organization"); reading both
fails closed.

**The algorithm** (publicsuffix.org/list, "Formal algorithm"): a domain matches a rule when the rule's labels
equal the domain's rightmost labels, `*` matching any one label. An exception rule (`!`) prevails over every
other match and stands for the rule without its leftmost label; otherwise the matching rule with the most
labels prevails; with no match the rule is `*` (the top-level label is the public suffix). The public suffix
is the domain's labels the prevailing rule matches; the **registrable domain** is the public suffix plus the
next label to its left, and there is none when the domain is itself a public suffix.

**The organizational domain** of DMARC (RFC 7489 3.2) is this registrable domain: "the longest name of a
public suffix list that the domain ends with, plus the next label to its left". Two names belong to one
organization (relaxed identifier alignment, 3.1) when their organizational domains are equal.

**Names as compared:** lower case, with no trailing dot, and each label that is not ASCII in its IDNA A-label
form (`xn--` and its Punycode, RFC 3492): a mail header carries A-labels, and the list's Unicode rules are
compared in that form too. This is a casefold and Punycode only, never the full IDNA2008 mapping: a label
that IDNA would refuse is compared as written, and so belongs to no organization the list would join it to.

Pure: the list is read once per process from the package; nothing here logs or reaches the network.
"""

import codecs
import unicodedata
from dataclasses import dataclass
from functools import cache
from pathlib import Path

DATA = Path(__file__).resolve().parent / "data"
PSL_FILE = DATA / "public_suffix_list.dat"


def ascii_label(label: str) -> str:
    """A label as compared: NFC, lower case, and Punycode with the `xn--` prefix when it is not ASCII."""
    label = unicodedata.normalize("NFC", label).lower()
    if label.isascii():
        return label
    return "xn--" + label.encode("punycode").decode("ascii")


def unicode_label(label: str) -> str:
    """A label for reading: an `xn--` label decoded from Punycode (kept as it is when it does not decode)."""
    if label.startswith("xn--"):
        try:
            return codecs.decode(label[4:].encode("ascii"), "punycode")
        except (UnicodeError, ValueError):
            return label
    return label


def normalize(domain: str) -> str:
    """A domain as compared (the module docstring): the part after the last `@`, no surrounding space or
    dots, each label in its A-label form."""
    name = domain.rpartition("@")[2].strip().strip(".")
    if not name:
        return ""
    return ".".join(ascii_label(x) for x in name.split("."))


@dataclass(frozen=True)
class SuffixList:
    """The rules of a public suffix list, as compared: plain rules, wildcard rules (without their `*.`),
    and exception rules (without their `!`)."""

    rules: frozenset[str]
    wildcards: frozenset[str]
    exceptions: frozenset[str]

    def public_suffix(self, domain: str) -> str:
        """The public suffix of a normalized domain (the module docstring's algorithm)."""
        labels = domain.split(".")
        for i in range(len(labels)):
            if ".".join(labels[i:]) in self.exceptions:
                return ".".join(labels[i + 1 :])
        for i in range(len(labels)):
            name = ".".join(labels[i:])
            if name in self.rules or (i + 1 < len(labels) and ".".join(labels[i + 1 :]) in self.wildcards):
                return name
        return labels[-1]

    def registrable(self, domain: str) -> str | None:
        """The registrable domain (the organizational domain of RFC 7489 3.2); None for a public suffix or
        an empty name."""
        name = normalize(domain)
        if not name or "" in name.split("."):
            return None
        suffix = self.public_suffix(name)
        if suffix == name:
            return None
        labels = name.split(".")
        return ".".join(labels[-(suffix.count(".") + 2) :])


def parse(text: str) -> SuffixList:
    """The rules of a list in the publicsuffix.org format: one rule per line, up to the first white space;
    `//` starts a comment line."""
    rules: set[str] = set()
    wildcards: set[str] = set()
    exceptions: set[str] = set()
    for line in text.splitlines():
        words = line.split()
        if not words or words[0].startswith("//"):
            continue
        rule = words[0]
        if rule.startswith("!"):
            exceptions.add(normalize(rule[1:]))
        elif rule.startswith("*."):
            wildcards.add(normalize(rule[2:]))
        else:
            rules.add(normalize(rule))
    return SuffixList(frozenset(rules), frozenset(wildcards), frozenset(exceptions))


@cache
def suffix_list() -> SuffixList:
    """The bundled Public Suffix List, read once."""
    return parse(PSL_FILE.read_text(encoding="utf-8"))


def registrable(domain: str) -> str | None:
    """The registrable (organizational) domain of a domain or an address, by the bundled list."""
    return suffix_list().registrable(domain)


def public_suffix(domain: str) -> str:
    """The public suffix of a domain or an address, by the bundled list ("" for an empty name)."""
    name = normalize(domain)
    return suffix_list().public_suffix(name) if name else ""


def same_organization(a: str, b: str) -> bool:
    """Two domains (or addresses) whose registrable domains are equal (RFC 7489 3.1, relaxed)."""
    ra = registrable(a)
    return ra is not None and ra == registrable(b)


__all__ = [
    "PSL_FILE",
    "SuffixList",
    "ascii_label",
    "normalize",
    "parse",
    "public_suffix",
    "registrable",
    "same_organization",
    "suffix_list",
    "unicode_label",
]
