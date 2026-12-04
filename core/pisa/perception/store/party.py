"""The addresses of a matter's parties, from structure only (A1's ruling b): the source `party_key` reads.

A party of a matter is an entity a live `role` edge of the matter binds (its seller, its carrier, its
counterpart), never the user's own. This module writes an entity's `email` and `domain` facets (each only
where the entity's type declares it: a person has an address, an org a domain) from two sources, each a code
`structure` support of the facet that names its route (migration 0015) and rests on one observation:

- **(i) `recipient`, the strong source:** the user's own sent mail (an `owner_proven` observation: proof
  `account_sent` from a confirmed address of the user) was sent to this address: the mail adapter keeps its
  `To`, `Cc` and `Bcc` addr-specs in a `header` part, never a display name and never the user's own;
- **(ii) `authenticated`, trust on first contact:** a mail whose `From` the user's own receiving server
  authenticated with an **aligned** pass (DKIM `header.d`, or the SPF `mailfrom` domain, with the From's
  Organizational Domain: RFC 7489 3.1, relaxed; `adapters.authres` has the rule and reads RFC 8601's
  `Authentication-Results`, and the adapter writes it to `trust.proof_ref`) came from this address.

**Soft, then an anchor.** A facet is a **strong** anchor when a `recipient` support or the owner's yes (an
`owner` support from an `owner_proven` observation: the user's own address book card, `tools.importer`, or
M6's one-tap answer, the hook this leaves) holds it. It is a **first-contact** anchor when two
`authenticated` supports from two different mails hold it (two Message-IDs: one mail through two channels
counts once) and its entity's cluster holds no strong anchor of another address: the user's own word about
whom they deal with outranks what two mails from a stranger's domain say. One `authenticated` support alone
is **soft**: a first contact is trusted for nothing until a second aligned mail from the same address or
domain, the user's own mail to it, or the user's word. Nothing is stored as a flag: `ANCHORED` and `STRONG`
read the supports, so the erasure of the mail that made an anchor (spec 3.3) makes it soft or deletes it,
through the same supports. `party_key` (`store.copass`) reads anchors only.

**Never** from a display name, a word of the mail, or a model: the value comes from the header part or the
authenticated sender's own address, and the route from the observation's proof. A mail whose `proof_ref` is
`unaligned` (the user's server read it and found no aligned pass: a failure, `none`, or a pass for another
domain, as a forged `From` signed by someone else) gives no facet, and is no party's (`from_party`).

**Which party** a source names (per observation, per address; the spec is silent, so the smallest
structural rule, failing closed): the matter's role entities whose type declares an `email` or `domain`
facet, not the user's cluster, are the candidates. Then, in order:
1. a candidate whose cluster already holds a facet of this address from one of these routes (soft or
   anchor): that one;
2. else, among the candidates not taken by another address (a cluster that holds an anchor of another
   address or domain: for the strong source, a strong anchor only, so the user's own mail can still name a
   party a first-contact anchor took), the one bound in a role that a rule of the matter's playbook `binds`
   for the observation's own events in the matter (an `order_placed` mail names the seller, a `shipped` one
   the carrier), when exactly one;
3. else the only one left, when exactly one;
4. else none: nothing is written (two parties and no structure to tell them apart).
A model-made facet never decides (1): it says nothing about who sent a mail.

**One organization** is one registrable domain of the Public Suffix List (`perception.domains`, RFC 7489
3.2's Organizational Domain): a sender is from an anchored domain when their registrable domains are equal
(`news.shop.example` and an anchor of `shop.example` or `mail.shop.example`).

**Carriers of the catalog** (A1's ruling 5): `parties.toml`'s `carrier_domains` are anchors of catalog
provenance of every matter whose playbook declares a role of its `carrier_roles` (`GraphTypes.carriers_of`),
read beside the store's own (`carriers`, beside `addresses`). They are no row of the store: the file is the
user's to edit, and its digest is in the catalog's. A carrier the catalog lists is an anchored author for a
message only when that message passes the same anchoring function as any other party's: a sender
authenticated on the catalog's own domain for that carrier (an aligned pass the user's server wrote for that
organization, `from_party`). Catalog membership alone, a display name, or an unauthenticated or look-alike
address never anchors (the auditor's ruling on carrier anchors).

**Look-alikes** (A1's ruling 4). The party domains **known** are the registrable domains of the address
facets that a route here or the user's word holds (store-wide), the catalog's carrier domains, and the
recipients of the user's own sent mail in the matter at hand (`known_of`: known as a `recipient` anchor
is, from that mail's capture, even when the model bound no role entity to hold the address). Each is known as
strongly as its strongest witness: the user's word or the catalog (an `owner` support from an
`owner_proven` observation, or `parties.toml`), else the user's own sent mail (`recipient`), else an aligned
mail (`authenticated`); and from the earliest capture of such a support (the catalog's from before
everything). A domain is a **look-alike** when it is confusable (`perception.confusable`: the UTS #39
skeleton, or one edit, between two registrable domains) with a known domain known more strongly, or as
strongly and no later than it (two first known at one instant imitate each other: fail closed). What a mail
says of itself never counts as known before that mail. A domain the user's word or the catalog holds is
never a look-alike: the user's yes is the one anchor a look-alike may get (M6's hook), and the user's own
mail to a domain outranks two aligned mails from a confusable one, as for anchors. A look-alike **never
anchors**: its address is never written from a route here (no facet on the party it imitates), and an
address written before the stronger or earlier domain was known stops counting as an anchor (`addresses`,
`standing`). Each mail of a matter whose sender's domain is a look-alike raises a `surprise` of kind
`lookalike` (migration 0017: the matter, the mail, and the known facet with its earliest support, or none
for the catalog's), one per matter and pair of registrable domains, cleared when the pair no longer holds in
a pass over the matter. It changes no grade or state. The replay holds a step at `@new` from an
unanchored sender as a `proposal` only when that sender is in doubt (`Doubt`): a look-alike is in play for
the matter, or the matter already has an anchored party and this sender is not it.

`anchor(conn, matters, types)` runs this for every observation of each matter (one that supports a live
`part_of` edge into it, or the matter node), in order of capture, inside the caller's transaction, before
the corroboration pass (`copass.corroborate`), and writes each facet support once (a second pass writes
nothing). Nothing here logs or reads words.
"""

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import LiteralString
from uuid import UUID, uuid4

import psycopg

from pisa.catalog.graph import GraphTypes
from pisa.perception import confusable, domains
from pisa.perception.observation import canonical
from pisa.perception.store import graph, identity
from pisa.perception.store.graph import FacetSpec, Op, Support, Write
from pisa.perception.tools.run import normalize

RECIPIENT, AUTHENTICATED = graph.FACET_ROUTES
ADDRESS = ("email", "domain")  # the facets that say where a party writes from
AGENT = "party.anchor"
UNALIGNED = "unaligned"  # `adapters.authres.UNALIGNED`: the user's server found no aligned pass
HEADER = "header"  # the part of the user's sent mail that holds its recipients
FIELDS = ("to", "cc", "bcc")
LOOKALIKE = "lookalike"  # the surprise kind (migration 0017)


def _strong(f: LiteralString) -> LiteralString:
    """Whether the live facet aliased `f` is a strong anchor: the user's own sent mail or word holds it."""
    return f"""EXISTS (
        SELECT 1 FROM perception.support a JOIN perception.observation ao ON ao.id = a.observation_id
        WHERE a.target_kind = 'facet' AND a.target_id = {f}.id AND a.state = 'resolved'
          AND ao.trust = 'owner_proven'
          AND ((a.kind = 'owner' AND a.verdict IS DISTINCT FROM 'no')
               OR (a.kind = 'structure' AND a.route = 'recipient')))"""  # noqa: S608


def _within(x: LiteralString, parent: LiteralString) -> LiteralString:
    return f"({x} = {parent} OR right({x}, length({parent}) + 1) = '.' || {parent})"


def _same(f: LiteralString, g: LiteralString) -> LiteralString:
    """Whether two address facets name one party: one address; one domain within the other; an address in
    the domain."""
    fv, gv = f + ".value_norm", g + ".value_norm"
    fd, gd = "split_part(" + fv + ", '@', 2)", "split_part(" + gv + ", '@', 2)"
    return (
        f"(({f}.name = 'email' AND {g}.name = 'email' AND {fv} = {gv})"
        f" OR ({f}.name = 'domain' AND {g}.name = 'domain' AND ({_within(fv, gv)} OR {_within(gv, fv)}))"
        f" OR ({f}.name = 'email' AND {g}.name = 'domain' AND {_within(fd, gv)})"
        f" OR ({f}.name = 'domain' AND {g}.name = 'email' AND {_within(gd, fv)}))"
    )


def _anchored(f: LiteralString) -> LiteralString:
    """Whether the live facet aliased `f` is an anchor (the module docstring)."""
    return f"""({_strong(f)}
    OR ((SELECT count(DISTINCT ao.subject) FROM perception.support a
         JOIN perception.observation ao ON ao.id = a.observation_id
         WHERE a.target_kind = 'facet' AND a.target_id = {f}.id AND a.state = 'resolved'
           AND a.kind = 'structure' AND a.route = 'authenticated') >= 2
        AND NOT EXISTS (
            SELECT 1 FROM perception.node fn JOIN perception.node gn ON gn.canonical_id = fn.canonical_id
            JOIN perception.facet g ON g.node_id = gn.id AND upper_inf(g.sys)
            WHERE fn.id = {f}.node_id AND g.id <> {f}.id AND g.name IN ('email', 'domain')
              AND NOT {_same(f, "g")} AND {_strong("g")})))"""  # noqa: S608


# Whether the live facet `f` is an anchor, and a strong one (the module docstring): predicates over supports.
ANCHORED = _anchored("f")
STRONG = _strong("f")

# the role entities of a matter that may hold an address, with every live address facet of their cluster
# that a route of this module supports, and whether it is an anchor
_CANDIDATES = """
    SELECT e.label, b.id, b.type, b.canonical_id FROM perception.edge e
    JOIN perception.node b ON b.id = e.to_id
    WHERE e.from_id = %s AND e.type = 'role' AND e.status = 'live' AND upper_inf(e.sys) AND b.class = 'entity'
    ORDER BY e.label, b.id
"""
_ROUTED_HEAD = "SELECT n.canonical_id, f.name, f.value_norm, "
_ROUTED = (
    _ROUTED_HEAD  # noqa: S608 (constants only)
    + ANCHORED
    + ", "
    + STRONG
    + """, f.id FROM perception.facet f JOIN perception.node n ON n.id = f.node_id
    WHERE n.canonical_id = ANY(%s) AND upper_inf(f.sys) AND f.name IN ('email', 'domain')
      AND EXISTS (SELECT 1 FROM perception.support r WHERE r.target_kind = 'facet' AND r.target_id = f.id
                  AND r.route IN ('recipient', 'authenticated'))
    ORDER BY 1, 2, 3
"""
)
_STANDING = (
    "SELECT f.id, f.value_norm, "  # noqa: S608 (constants only)
    + STRONG
    + ", "
    + ANCHORED
    + " FROM perception.facet f WHERE f.id = ANY(%s)"
)
# the anchored addresses of a matter's parties (its role entities' clusters, never a node the user's word
# marks as the user's)
_ADDRESSES_HEAD = """
    SELECT f.name, f.value_norm, f.id FROM perception.edge e
    JOIN perception.node b ON b.id = e.to_id
    JOIN perception.node n ON n.canonical_id = b.canonical_id
    JOIN perception.facet f ON f.node_id = n.id AND upper_inf(f.sys)
    WHERE e.from_id = %s AND e.type = 'role' AND e.status = 'live' AND upper_inf(e.sys)
      AND n.class = 'entity' AND f.name IN ('email', 'domain')
      AND NOT EXISTS (SELECT 1 FROM perception.support o WHERE o.target_kind = 'node'
                      AND o.target_id = n.id AND o.kind = 'owner')
      AND """
_ADDRESSES = _ADDRESSES_HEAD + ANCHORED
# the mails of a matter: an observation with a support of a live part_of edge into it or of the matter, with
# the event types its own part_of edges carry into the matter
_MAILS = """
    WITH linked AS (
        SELECT s.observation_id, n.type FROM perception.edge e
        JOIN perception.node n ON n.id = e.from_id
        JOIN perception.support s ON s.target_kind = 'edge' AND s.target_id = e.edge_id
        WHERE e.to_id = %s AND e.type = 'part_of' AND e.status = 'live' AND upper_inf(e.sys)
        UNION ALL
        SELECT s.observation_id, NULL FROM perception.support s
        WHERE s.target_kind = 'node' AND s.target_id = %s
    )
    SELECT o.id, o.trust, o.actor_ids, o.proof_ref, array_remove(array_agg(DISTINCT l.type), NULL),
           (SELECT p.body FROM perception.part p WHERE p.observation_id = o.id AND p.role = 'header'
            ORDER BY p.part_id LIMIT 1),
           o.t_captured
    FROM linked l JOIN perception.observation o ON o.id = l.observation_id
    WHERE o.sense = 'mail'
    GROUP BY o.id ORDER BY o.t_captured, o.id
"""
# every live address facet a route here or the user's word holds, with each such support, oldest first
_KNOWN = """
    SELECT f.id, f.node_id, f.name, f.value_norm, a.id, a.observation_id, o.t_captured,
           CASE WHEN a.kind = 'owner' THEN 'owner' ELSE a.route END
    FROM perception.facet f
    JOIN perception.support a ON a.target_kind = 'facet' AND a.target_id = f.id AND a.state = 'resolved'
    JOIN perception.observation o ON o.id = a.observation_id
    WHERE upper_inf(f.sys) AND f.name IN ('email', 'domain')
      AND ((a.kind = 'structure' AND a.route IN ('recipient', 'authenticated'))
           OR (a.kind = 'owner' AND a.added_by = 'owner' AND o.trust = 'owner_proven'))
    ORDER BY o.t_captured, a.id
"""


def proof(proof_ref: str | None) -> tuple[frozenset[str], bool]:
    """The domains of the aligned passes in a mail's `proof_ref` (`dkim:<d>`, `spf:<d>`), and whether the
    user's server found none (`unaligned`)."""
    tokens = (proof_ref or "").split()
    domains = frozenset(
        d.lower() for t in tokens for m, _, d in [t.partition(":")] if m in ("dkim", "spf") and d
    )
    return domains, UNALIGNED in tokens


def domain_of(address: str) -> str:
    return address.rpartition("@")[2].strip().strip(".").lower()


def within(domain: str, parent: str) -> bool:
    """`domain` is `parent` or a subdomain of it."""
    return bool(parent) and (domain == parent or domain.endswith("." + parent))


def _aligned_with(aligned: frozenset[str], sender: str) -> bool:
    """An aligned domain the adapter kept agrees with the sender's domain: one organization (a check on what
    the adapter wrote, never a looser one)."""
    return any(domains.same_organization(sender, d) for d in aligned)


def sender_of(actor_ids: Sequence[Mapping[str, str]]) -> str | None:
    """The sender's address (the `mailto` id), normalized; None without one."""
    for i in actor_ids:
        if i.get("scheme") == "mailto" and "@" in str(i.get("value", "")):
            return normalize(str(i["value"]))
    return None


def from_party(
    actor_ids: Sequence[Mapping[str, str]],
    proof_ref: str | None,
    emails: frozenset[str],
    anchored: frozenset[str],
    carriers: frozenset[str] = frozenset(),
) -> bool:
    """Whether an observation comes from a party whose anchored addresses are `emails` and anchored domains
    `anchored`, or from one of the catalog's `carriers` (`carriers`), by structure only: the sender's
    address is one of `emails`, or its domain is of one organization with one of `anchored` (one registrable
    domain), or with one of `carriers` **and** the user's server wrote an aligned pass for that organization
    (the auditor's ruling on carrier anchors: a carrier the catalog lists anchors a mail only when the mail is
    authenticated on the catalog's own domain for it; catalog membership alone, with no pass, never does).
    A mail the user's server found `unaligned` is nobody's; a mail with aligned passes must have one that
    agrees with its sender. Never by a display name, never by a model."""
    aligned, unaligned = proof(proof_ref)
    if unaligned:
        return False
    sender = sender_of(actor_ids)
    if sender is None:
        return False
    domain = domain_of(sender)
    if aligned and not _aligned_with(aligned, domain):
        return False
    if sender in emails or any(domains.same_organization(domain, d) for d in anchored):
        return True
    return any(domains.same_organization(domain, c) and _aligned_with(aligned, c) for c in carriers)


# -- look-alikes -------------------------------------------------------------------------------------------


# how strongly a witness knows a domain: the user's word or catalog, the user's own sent mail, an aligned mail
WORD, RECIPIENT_LEVEL, FIRST_CONTACT = 2, 1, 0
_LEVEL = {"owner": WORD, RECIPIENT: RECIPIENT_LEVEL, AUTHENTICATED: FIRST_CONTACT}


@dataclass(frozen=True)
class Witness:
    """What makes a registrable domain known: a facet and one of its supports (both None for the catalog),
    at the capture time of the support's observation (None: the catalog, known before everything), and how
    strongly (`WORD`, `RECIPIENT_LEVEL`, `FIRST_CONTACT`)."""

    at: datetime | None
    level: int = WORD
    observation: bytes | None = None
    facet: UUID | None = None
    node: UUID | None = None
    name: str = "domain"
    support: UUID | None = None


def _order(w: Witness) -> tuple[bool, datetime, bool, str]:
    """Oldest first; at one instant a witness with a facet before one without (a recipient of the user's own
    mail that no role entity holds), so the surprise names the facet whenever one exists; then the support."""
    return (w.at is not None, w.at or datetime.min, w.facet is None, str(w.support))


@dataclass
class Known:
    """The party domains the store and the catalog know (the module docstring), by registrable domain, with
    their witnesses, oldest first."""

    witnesses: dict[str, list[Witness]] = field(default_factory=dict)

    def add(self, domain: str, w: Witness) -> None:
        reg = domains.registrable(domain)
        if reg is not None:
            found = self.witnesses.setdefault(reg, [])
            found.append(w)
            found.sort(key=_order)

    def imitated(
        self, domain: str, at: datetime | None, level: int, observation: bytes | None = None
    ) -> tuple[str, Witness] | None:
        """The known party domain that `domain` imitates, with its earliest witness from another observation;
        None when it imitates none. `domain` stands with its own witnesses plus `level` at `at` (the source at
        hand, in `observation`; `at` None: none). It imitates a confusable domain known more strongly, or as
        strongly and no later (the module docstring); the user's word (and the catalog) is imitated by
        nothing it states."""
        reg = domains.registrable(domain)
        if reg is None:
            return None
        own = [
            w for w in self.witnesses.get(reg, ()) if w.observation is None or w.observation != observation
        ]
        mine = max([level, *(w.level for w in own)])
        if mine == WORD:
            return None
        times = [w.at for w in own if w.at is not None] + ([at] if at is not None else [])
        start = min(times) if times else None
        best: tuple[tuple[int, bool, datetime, str], str, Witness] | None = None
        for other, ws in self.witnesses.items():
            if other == reg or not confusable.lookalike(reg, other):
                continue
            seen = [x for x in ws if x.observation is None or x.observation != observation]
            if not seen:
                continue
            theirs = max(x.level for x in seen)
            w = seen[0]
            if theirs < mine or (theirs == mine and start is not None and w.at is not None and w.at > start):
                continue
            rank = (-theirs, *_order(w)[:2], other)
            if best is None or rank < best[0]:
                best = (rank, other, w)
        return (best[1], best[2]) if best is not None else None


def known(conn: psycopg.Connection, carriers: Iterable[str] = ()) -> Known:
    """Every party domain the store knows (store-wide) and the catalog's carrier domains."""
    out = Known()
    for d in sorted(set(carriers)):
        out.add(d, Witness(None))
    for facet, node, name, value, support, observation, at, route in conn.execute(_KNOWN).fetchall():
        out.add(value, Witness(at, _LEVEL[route], bytes(observation), facet, node, name, support))
    return out


def known_of(conn: psycopg.Connection, matter: UUID, carriers: Iterable[str] = ()) -> Known:
    """`known`, and the recipients of the user's own sent mail in the matter: each is a party domain known
    as strongly as a `recipient` anchor, from that mail's capture, even when the model bound no role entity
    to hold the address (the user wrote to it: that is whom they deal with). Only an address the user added
    counts: one an earlier inbound mail of the matter named in its `To` or `Cc` was carried over by a
    reply-all, the sender's choice and not the user's word."""
    out = known(conn, carriers)
    own = frozenset(identity.user_addresses(conn))
    carried: set[str] = set()  # the To and Cc addresses of the inbound mails seen so far (oldest first)
    for obs_id, trust, actor_ids, proof_ref, _, header, at in conn.execute(
        _MAILS, (matter, matter)
    ).fetchall():
        if trust != "owner_proven" and header is not None:
            doc = json.loads(header)
            carried.update(normalize(str(a)) for f in FIELDS[:2] for a in (doc.get(f) or []) if "@" in str(a))
        route, found = _sources(trust, actor_ids or [], proof_ref, header, own)
        if route == RECIPIENT:
            for address in found:
                if address not in carried:
                    out.add(address, Witness(at, RECIPIENT_LEVEL, bytes(obs_id), None, None, "domain", None))
    return out


def lookalike_facets(conn: psycopg.Connection, k: Known, facets: Sequence[tuple[UUID, str]]) -> set[UUID]:
    """Of these address facets (id, value), the ones whose domain is a look-alike (the module docstring):
    they never anchor, whatever their supports."""
    out: set[UUID] = set()
    for facet, value in facets:
        if k.imitated(value, None, FIRST_CONTACT) is not None:
            out.add(facet)
    return out


def _idem(matter: UUID, lookalike: str, imitated: str) -> bytes:
    return hashlib.sha256(canonical([LOOKALIKE, str(matter), lookalike, imitated]).encode()).digest()


def _raise(
    conn: psycopg.Connection,
    op: Op,
    matter: UUID,
    observation: bytes,
    lookalike: str,
    imitated: str,
    w: Witness,
) -> bytes:
    """The `lookalike` surprise of one matter and pair (new, or reopened); returns its `idem`. A witness with
    no facet (the catalog's, or a recipient of the user's own mail that no role entity holds) names no known
    facet, support or observation."""
    idem = _idem(matter, lookalike, imitated)
    row = conn.execute(
        "INSERT INTO perception.surprise (id, kind, scope, scope_key, matter_id, slot, node_a, node_b, "
        "facet_b, support_b, observation_a, observation_b, idem, op_id) "
        "VALUES (%s, %s, 'matter', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (idem) DO UPDATE SET state = 'open', cleared_at = NULL "
        "WHERE perception.surprise.state = 'cleared' RETURNING id",
        (
            uuid4(), LOOKALIKE, hashlib.sha256(matter.bytes).digest(), matter, w.name, matter, w.node,
            w.facet, w.support, observation, w.observation if w.facet is not None else None, idem, op.op_id,
        ),
    ).fetchone()  # fmt: skip
    if row is not None:
        _journal(conn, op, row[0], [LOOKALIKE, w.name])
    return idem


def _clear(conn: psycopg.Connection, op: Op, matters: Sequence[UUID], kept: Sequence[bytes]) -> None:
    """Clear the open `lookalike` surprises of these matters that this pass did not raise."""
    for (sid,) in conn.execute(
        "UPDATE perception.surprise SET state = 'cleared', cleared_at = clock_timestamp() "
        "WHERE kind = %s AND state = 'open' AND matter_id = ANY(%s) AND NOT (idem = ANY(%s)) RETURNING id",
        (LOOKALIKE, list(matters), list(kept)),
    ).fetchall():
        _journal(conn, op, sid, [LOOKALIKE, "cleared"])


def _journal(conn: psycopg.Connection, op: Op, surprise: UUID, codes: Sequence[str]) -> None:
    conn.execute(
        "INSERT INTO perception.change_log (op_id, actor, agent, op, target_kind, target_id, codes) "
        "VALUES (%s, 'code', %s, 'surprise', 'surprise', %s, %s)",
        (op.op_id, op.agent, surprise, list(codes)),
    )


@dataclass(frozen=True)
class _Candidate:
    role: str
    node: UUID
    type: str
    cluster: UUID


def _sources(trust: str, actor_ids: Sequence[Mapping[str, str]], proof_ref: str | None, header: str | None,
             own: frozenset[str]) -> tuple[str | None, list[str]]:  # fmt: skip
    """(route, addresses) an observation is a source of: (i) the recipients of the user's own sent mail,
    (ii) the authenticated sender of a mail with an aligned pass; (None, []) for any other."""
    if trust == "owner_proven":
        if header is None:
            return None, []
        doc = json.loads(header)
        found = [normalize(str(a)) for f in FIELDS for a in (doc.get(f) or []) if "@" in str(a)]
        return RECIPIENT, sorted({a for a in found if a not in own})
    aligned, unaligned = proof(proof_ref)
    sender = sender_of(actor_ids)
    if unaligned or not aligned or sender is None or not _aligned_with(aligned, domain_of(sender)):
        return None, []
    return AUTHENTICATED, [sender]


def _matches(name: str, value: str, address: str) -> bool:
    return value == address if name == "email" else within(domain_of(address), value)


def _choose(
    candidates: Sequence[_Candidate],
    routed: Mapping[UUID, Sequence[tuple[str, str, bool, bool]]],
    address: str,
    binds: frozenset[str],
    strong: bool,
) -> list[_Candidate]:
    """The party an address belongs to (the module docstring's steps 1 to 4); `strong`: the source is the
    user's own sent mail."""
    holders = [
        c for c in candidates if any(_matches(n, v, address) for n, v, _, _ in routed.get(c.cluster, ()))
    ]
    if holders:
        return holders
    free = [
        c
        for c in candidates
        if not any(
            (s if strong else a) and not _matches(n, v, address) for n, v, a, s in routed.get(c.cluster, ())
        )
    ]
    bound = [c for c in free if c.role in binds]
    if len(bound) == 1:
        return bound
    return free if len(free) == 1 else []


def _write(
    conn: psycopg.Connection, op: Op, c: _Candidate, name: str, value: str, support: Support
) -> Write | None:
    """One facet support, unless the entity's facet of this value already holds it."""
    held = conn.execute(
        "SELECT 1 FROM perception.facet f JOIN perception.support s ON s.target_kind = 'facet' "
        "AND s.target_id = f.id WHERE f.node_id = %s AND f.name = %s AND f.issuer = '' AND f.value_norm = %s "
        "AND upper_inf(f.sys) AND s.kind = 'structure' AND s.route = %s AND s.observation_id = %s",
        (c.node, name, value, support.route, support.observation_id),
    ).fetchone()
    if held:
        return None
    return graph.add_facet(conn, op, c.node, FacetSpec(name, value, "structure", supports=(support,)))


def anchor(conn: psycopg.Connection, matters: Iterable[UUID], types: GraphTypes) -> tuple[Write, ...]:
    """Write the address facets the matters' mails show, and raise or clear their `lookalike` surprises
    (see the module docstring); returns the writes."""
    op = Op("code", agent=AGENT)
    own = frozenset(identity.user_addresses(conn))
    user = identity.user_nodes(conn)
    out: list[Write] = []
    user_clusters = {
        r[0]
        for r in conn.execute("SELECT canonical_id FROM perception.node WHERE id = ANY(%s)", (list(user),))
    }
    done: list[UUID] = []
    raised: list[bytes] = []
    for matter in sorted(set(matters)):
        row = conn.execute("SELECT type FROM perception.node WHERE id = %s", (matter,)).fetchone()
        playbook = types.matter_of(row[0]) if row is not None else None
        if row is None or playbook is None:
            continue
        done.append(matter)
        k = known_of(conn, matter, types.carrier_domains)
        candidates = [
            _Candidate(*r)
            for r in conn.execute(_CANDIDATES, (matter,)).fetchall()
            if r[3] not in user_clusters and set(ADDRESS) & set(types.facets_of(r[2]))
        ]
        mails = conn.execute(_MAILS, (matter, matter)).fetchall()
        for obs_id, trust, actor_ids, proof_ref, events, header, at in mails:
            route, found = _sources(trust, actor_ids or [], proof_ref, header, own)
            if route is None or not candidates:
                continue
            obs = bytes(obs_id)
            kinds = {t.partition(".")[2] for t in events if t.startswith("event.")}
            binds = frozenset(r for rule in playbook.rules if rule.event in kinds for r in rule.binds)
            level = RECIPIENT_LEVEL if route == RECIPIENT else FIRST_CONTACT
            for address in found:
                if k.imitated(address, at, level, obs) is not None:  # a look-alike never anchors
                    continue
                rows = conn.execute(_ROUTED, (sorted({c.cluster for c in candidates}),)).fetchall()
                masked = lookalike_facets(conn, k, [(r[5], r[2]) for r in rows])
                routed: dict[UUID, list[tuple[str, str, bool, bool]]] = defaultdict(list)
                for cluster, name, value, anchored, strong, facet in rows:
                    held = facet not in masked
                    routed[cluster].append((name, value, anchored and held, strong and held))
                support = Support("structure", "code", obs, route=route)
                wrote = False
                for c in _choose(candidates, routed, address, binds, route == RECIPIENT):
                    facets = types.facets_of(c.type)
                    for name, value in (("email", address), ("domain", domain_of(address))):
                        if name in facets and value:
                            w = _write(conn, op, c, name, value, support)
                            if w is not None:
                                out.append(w)
                                wrote = True
                if wrote:
                    k = known_of(conn, matter, types.carrier_domains)
        # the surprises, once every address of the matter's mails is known: each mail from a look-alike
        # sender, and each look-alike the user wrote to
        for obs_id, trust, actor_ids, proof_ref, _, header, at in mails:
            obs = bytes(obs_id)
            route, found = _sources(trust, actor_ids or [], proof_ref, header, own)
            sender = sender_of(actor_ids or [])
            looked = (
                found if route == RECIPIENT else [] if trust == "owner_proven" or sender is None else [sender]
            )
            level = RECIPIENT_LEVEL if route == RECIPIENT else FIRST_CONTACT
            for address in looked:
                if (hit := k.imitated(address, at, level, obs)) is not None:
                    raised.append(_raise(conn, op, matter, obs, domains.registrable(address) or "", *hit))
    if done:
        _clear(conn, op, done, raised)
    return tuple(out)


def carriers(conn: psycopg.Connection, matter: UUID, types: GraphTypes | None = None) -> frozenset[str]:
    """With `types`, the catalog's carrier domains when the matter's playbook declares a carrier role (A1's
    ruling 5): what `from_party` reads as its `carriers`, anchors only of an authenticated mail."""
    if types is None:
        return frozenset()
    row = conn.execute("SELECT type FROM perception.node WHERE id = %s", (matter,)).fetchone()
    return types.carriers_of(row[0]) if row is not None else frozenset()


def addresses(
    conn: psycopg.Connection, matter: UUID, types: GraphTypes | None = None
) -> tuple[frozenset[str], frozenset[str]]:
    """The anchored `email` and `domain` facets of the matter's parties (its role entities' clusters, never
    the user's own), but a look-alike's (with `types`, the catalog's carriers count among the known
    domains): what `from_party` compares a sender with. The catalog's carriers are not among them
    (`carriers`): they anchor only an authenticated mail."""
    rows = conn.execute(_ADDRESSES, (matter,)).fetchall()
    if rows:
        masked = lookalike_facets(
            conn, known_of(conn, matter, types.carrier_domains if types else ()), [(r[2], r[1]) for r in rows]
        )
        rows = [r for r in rows if r[2] not in masked]
    emails = frozenset(v.lower() for n, v, _ in rows if n == "email")
    shared = types.shared_providers if types is not None else frozenset()
    anchored = frozenset(
        d
        for n, v, _ in rows
        if n == "domain"
        and (d := v.strip(".").lower())
        and not any(domains.same_organization(d, p) for p in shared)
    )
    return emails, anchored


def anchored_observations(
    conn: psycopg.Connection, matter: UUID, observations: Iterable[bytes], types: GraphTypes | None = None
) -> frozenset[bytes]:
    """The observations among `observations` whose sender is an anchored party of the matter: `from_party`
    against `addresses` (with `types`, the catalog's carriers too; a look-alike's address never counts). The
    one anchoring the replay's expectations (`replay.anchored_outside`) and the question manager
    (`author_anchored`) read."""
    wanted = sorted({bytes(o) for o in observations})
    if not wanted:
        return frozenset()
    emails, anchored = addresses(conn, matter, types)
    carried = carriers(conn, matter, types)
    if not emails and not anchored and not carried:
        return frozenset()
    rows = conn.execute(
        "SELECT id, actor_ids, proof_ref FROM perception.observation WHERE id = ANY(%s)", (wanted,)
    ).fetchall()
    return frozenset(bytes(r[0]) for r in rows if from_party(r[1] or [], r[2], emails, anchored, carried))


@dataclass(frozen=True)
class Doubt:
    """What puts a sender of a matter in doubt (A1's ruling on the proposal, narrowed): a live `lookalike`
    surprise on the matter, the known party domains (store-wide, and the catalog's), and the matter's own
    anchors in the store (the catalog's carriers are no party the store found: they never make (ii))."""

    lookalike_live: bool
    known: frozenset[str]  # registrable domains
    emails: frozenset[str]
    anchored: frozenset[str]

    def of(self, actor_ids: Sequence[Mapping[str, str]], proof_ref: str | None) -> bool:
        """Whether a step whose evidence this sender wrote is in doubt: (i) a look-alike is in play (a live
        surprise on the matter, or the sender's domain is confusable with a known party domain of another
        organization); (ii) the matter has an anchored party in the store and this sender is not it."""
        if self.lookalike_live:
            return True
        sender = sender_of(actor_ids)
        reg = domains.registrable(sender) if sender is not None else None
        if reg is not None and any(k != reg and confusable.lookalike(reg, k) for k in self.known):
            return True
        if self.emails or self.anchored:
            return not from_party(actor_ids, proof_ref, self.emails, self.anchored)
        return False


def doubt(conn: psycopg.Connection, matter: UUID, types: GraphTypes | None = None) -> Doubt:
    """The matter's `Doubt` from the current view."""
    live = conn.execute(
        "SELECT 1 FROM perception.surprise WHERE kind = %s AND state = 'open' AND matter_id = %s LIMIT 1",
        (LOOKALIKE, matter),
    ).fetchone()
    k = known_of(conn, matter, types.carrier_domains if types is not None else ())
    emails, anchored = addresses(conn, matter, types)
    return Doubt(live is not None, frozenset(k.witnesses), emails, anchored)


def standing(
    conn: psycopg.Connection, facets: Sequence[UUID], types: GraphTypes | None = None
) -> dict[UUID, str]:
    """Each live address facet's standing, for a report: `strong`, `anchor` (first contact), `lookalike` (an
    anchor by its supports that never counts), or `soft`."""
    if not facets:
        return {}
    rows = conn.execute(_STANDING, (list(facets),)).fetchall()
    masked = lookalike_facets(
        conn, known(conn, types.carrier_domains if types else ()), [(r[0], r[1]) for r in rows]
    )
    out: dict[UUID, str] = {}
    for facet, _, strong, anchored in rows:
        if facet in masked:
            out[facet] = "lookalike"
        else:
            out[facet] = "strong" if strong else "anchor" if anchored else "soft"
    return out


OUTSIDE_TRUST = ("outside", "lookalike")  # text anyone could send


def author_anchored(
    conn: psycopg.Connection, matter: UUID, observation: bytes, types: GraphTypes | None = None
) -> bool:
    """Whether the author of an observation is one the user's word may be asked about (M6, A1's ruling): not
    outside text (the user's own capture, `owner_proven`; a source the user connected, `known`), or outside
    text from one of the matter's parties by structure (`anchored_observations`: the user's own sent mail
    to it, the user's word, a first-contact anchor, with `types` the catalog's carriers; a look-alike never).
    The one place the question manager reads anchoring from."""
    row = conn.execute("SELECT trust FROM perception.observation WHERE id = %s", (observation,)).fetchone()
    if row is None:
        return False
    if row[0] not in OUTSIDE_TRUST:
        return True
    return bytes(observation) in anchored_observations(conn, matter, [observation], types)


def key_anchored(
    conn: psycopg.Connection, matter: UUID, observations: Iterable[bytes], types: GraphTypes | None = None
) -> frozenset[bytes]:
    """The observations among `observations` whose key statements count for the matter (A1's W9 ruling (b),
    W8-4's principle: keys count only from anchored senders or the user): not outside text (the user's own
    capture, a source the user connected), or outside text from one of the matter's anchored parties
    (`anchored_observations`; a look-alike never). A key fact with an end anywhere else never raises a
    grade (`store.copass` holds it) and is a key claim, whether the state takes its step or not
    (`store.keyclaim`). `author_anchored` for many observations at once."""
    wanted = sorted({bytes(o) for o in observations})
    if not wanted:
        return frozenset()
    rows = conn.execute(
        "SELECT id, trust FROM perception.observation WHERE id = ANY(%s)", (wanted,)
    ).fetchall()
    inside = {bytes(r[0]) for r in rows if r[1] not in OUTSIDE_TRUST}
    outside = [bytes(r[0]) for r in rows if r[1] in OUTSIDE_TRUST]
    return frozenset(inside | anchored_observations(conn, matter, outside, types))


__all__ = [
    "ADDRESS",
    "AGENT",
    "ANCHORED",
    "AUTHENTICATED",
    "LOOKALIKE",
    "OUTSIDE_TRUST",
    "RECIPIENT",
    "STRONG",
    "Doubt",
    "Known",
    "Witness",
    "addresses",
    "anchor",
    "anchored_observations",
    "author_anchored",
    "carriers",
    "domain_of",
    "doubt",
    "from_party",
    "key_anchored",
    "known",
    "lookalike_facets",
    "proof",
    "standing",
    "within",
]
