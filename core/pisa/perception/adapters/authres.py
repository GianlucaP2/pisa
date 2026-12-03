"""Sender authentication, read from a mail's `Authentication-Results` (RFC 8601) and judged by the
identifier alignment of DMARC (RFC 7489 section 3.1). Structure only: header names, method, result and
property names, and domains; never a comment, a reason or any word of the mail.

**Which headers.** Only those whose authentication service identifier (RFC 8601 2.5, the first element of
the field) is one of `servers`: the receiving servers of the user's own mailbox. 2.5: "MUAs or downstream
filters SHOULD use this identifier to determine whether or not the data contained in an
Authentication-Results header field ought to be used or ignored". Such a server deletes any instance that
bears its own identifier and did not come from a trusted MTA (section 5, "MUST delete"), which is what makes
its own header worth reading; a sender can write any other. A header that states a version other than `1`
is not read (section 5: an MTA "SHOULD remove any instance of this header field bearing a version (express
or implied) that it does not support"; the absence of a version means 1, 2.2).

**What is read** (RFC 8601 2.2's grammar: `authserv-id [version] ( "; none" / 1*( ";" method "=" result
[reason] *propspec ) )`, comments (CFWS) removed): each `dkim` result with its `header.d` (2.7.1: "the
content of the 'd' (signing domain) tag"), and each `spf` result with its `smtp.mailfrom` (2.7.2; DMARC
"uses the result of SPF authentication of the MAIL FROM identity", RFC 7489 4.1). A `mailfrom` value may be
an address or a bare domain: its domain is the part after the last `@`. Only the result `pass` counts.

**Alignment** (RFC 7489 3.1.1 and 3.1.2, relaxed mode): "the Organizational Domains of both the
[DKIM]-authenticated signing domain ... and that of the RFC5322.From domain must be equal"; for SPF, "the
[SPF]-authenticated domain and RFC5322.From domain must have the same Organizational Domain". Domain names
are compared case-insensitively (3.1). The Organizational Domain (3.2) is the longest name of a public
suffix list that the domain ends with, plus the next label to its left: `perception.domains` reads the
bundled Public Suffix List (both sections), so two sibling names of one organization
(`mail.shop.example` signing for `news.shop.example`) align, and a public suffix (`com`, `co.uk`, a
platform's `github.io`) is no Organizational Domain and aligns with nothing (3.1.1: it "cannot be an
Organizational Domain"). "a single email can contain multiple DKIM signatures, and it is considered to be a
DMARC 'pass' if any DKIM signature is aligned and verifies" (3.1.1); so one aligned pass is enough.

`read(values, servers, sender_domain)` returns `None` when no header of `servers` was read, else the
aligned passes as `dkim:<domain>` and `spf:<domain>` (sorted, no repeats), or the one token `unaligned` when
the server's header holds no aligned pass (a failure, `none`, or a pass for another domain). The mail
adapter writes that into `trust.proof_ref`.
"""

import re
from collections.abc import Iterable

from pisa.perception import domains

UNALIGNED = "unaligned"  # a header of the user's own server was read, and it holds no aligned pass
_METHODS = {"dkim": ("header", "d"), "spf": ("smtp", "mailfrom")}
_QUOTED = r'"(?:[^"\\]|\\.)*"'
_BARE = r"[^\s;=\"()]+"
_METHOD = re.compile(r"\s*([A-Za-z0-9_-]+)\s*(?:/\s*\d+\s*)?=\s*([A-Za-z0-9_-]+)")
_REASON = re.compile(rf"\breason\s*=\s*(?:{_QUOTED}|{_BARE})", re.IGNORECASE)
_PROP = re.compile(rf"([A-Za-z0-9_-]+)\s*\.\s*([A-Za-z0-9_-]+)\s*=\s*({_QUOTED}|{_BARE})")


def _uncomment(value: str) -> str:
    """The value with its RFC 5322 comments (nested parentheses, quoted pairs) replaced by a space; a
    parenthesis inside a quoted string is text."""
    out: list[str] = []
    depth, quoted, escaped = 0, False, False
    for ch in value:
        if escaped:
            escaped = False
            if depth == 0:
                out.append(ch)
            continue
        if ch == "\\":
            escaped = True
            if depth == 0:
                out.append(ch)
            continue
        if depth == 0 and ch == '"':
            quoted = not quoted
        elif not quoted and ch == "(":
            depth += 1
            continue
        elif not quoted and ch == ")" and depth:
            depth -= 1
            if depth == 0:
                out.append(" ")
            continue
        if depth == 0:
            out.append(ch)
    return "".join(out)


def _split(value: str) -> list[str]:
    """The payload cut at each `;` outside a quoted string."""
    parts, cur, quoted, escaped = [], [], False, False
    for ch in value:
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == '"':
            quoted = not quoted
        elif ch == ";" and not quoted:
            parts.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    parts.append("".join(cur))
    return parts


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return re.sub(r"\\(.)", r"\1", value[1:-1])
    return value


def domain_of(value: str) -> str:
    """A domain as compared: the part after the last `@`, lower case, no trailing dot."""
    return value.rpartition("@")[2].strip().strip(".").casefold()


def aligned(authenticated: str, sender: str) -> bool:
    """Relaxed identifier alignment of an authenticated domain with the From domain: one Organizational
    Domain (the module docstring)."""
    return domains.same_organization(domain_of(authenticated), domain_of(sender))


def _results(payload: str) -> Iterable[tuple[str, str, str]]:
    """(method, result, authenticated domain) for each `dkim` and `spf` result of one header's results."""
    for resinfo in _split(payload)[1:]:
        found = _METHOD.match(resinfo)
        if found is None:
            continue
        method, result = found.group(1).casefold(), found.group(2).casefold()
        if method not in _METHODS:
            continue
        ptype, prop = _METHODS[method]
        rest = _REASON.sub(" ", resinfo[found.end() :])
        for p in _PROP.finditer(rest):
            if p.group(1).casefold() == ptype and p.group(2).casefold() == prop:
                domain = domain_of(_unquote(p.group(3)))
                if domain:
                    yield method, result, domain


def read(values: Iterable[str], servers: Iterable[str], sender_domain: str) -> str | None:
    """`trust.proof_ref` from a mail's `Authentication-Results` values (see the module docstring)."""
    trusted = {s.strip().casefold() for s in servers if s.strip()}
    seen = False
    out: set[str] = set()
    for value in values:
        payload = _uncomment(" ".join(str(value).split()))
        head = _split(payload)[0].split()
        if not head or _unquote(head[0]).casefold() not in trusted:
            continue
        if len(head) > 1 and head[1] != "1":
            continue
        seen = True
        for method, result, domain in _results(payload):
            if result == "pass" and aligned(domain, sender_domain):
                out.add(f"{method}:{domain}")
    if not seen:
        return None
    return " ".join(sorted(out)) if out else UNALIGNED


__all__ = ["UNALIGNED", "aligned", "domain_of", "read"]
