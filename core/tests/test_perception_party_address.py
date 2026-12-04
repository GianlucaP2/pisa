"""The party-address source (A1's ruling b, `pisa.perception.store.party`) and its planted faults.

A party's `email` or `domain` facet is written by code from structure only: (i) the recipients of the user's
own sent mail (`recipient`, an anchor at once), (ii) a sender the user's receiving server authenticated with
an aligned pass (`authenticated`: soft on first contact, an anchor after a second such mail). `party_key`
reads anchors only. The alignment rule (RFC 7489 3.1, relaxed) and the reading of `Authentication-Results`
(RFC 8601) live in `pisa.perception.adapters.authres`, its Organizational Domain in `pisa.perception.domains`
(the bundled Public Suffix List). Faults: (a) a DKIM-valid but unaligned sender under
the shop's own `From`, stating the real order number; (b) a first-contact phish on a look-alike domain,
aligned for its own domain, followed by the real shop."""

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql

from pisa.catalog import load
from pisa.perception.adapters import authres, observe
from pisa.perception.store import erase as eraser
from pisa.perception.store import graph, party
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.gate import Verdict
from pisa.perception.store.graph import Op, Support, Target
from pisa.perception.store.migrate import migrate
from pisa.perception.tools import fieldmap
from pisa.perception.tools.executor import execute, execute_record
from pisa.perception.tools.importer import import_card
from pisa.perception.tools.prompt import Card
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET, envelope, seg, span

CATALOG = load()
TYPES = CATALOG.graph
ZONE = "Europe/Rome"
USER = "luca@mail.example"
SHOP, LOOKALIKE, CARRIER, RELAY = (
    "lumen-oak.example",
    "lumenoak.example",
    "pacco-rapido.example",
    "relay.example",
)
SERVER = "mx.mail.example"


# -- the alignment rule and the header (pure) ------------------------------------------------------------


def test_relaxed_alignment_follows_rfc_7489_s_own_examples() -> None:
    # 3.1.1: d= the parent of the From domain is aligned in relaxed mode
    assert authres.aligned(SHOP, f"alerts@news.{SHOP}")
    # 3.1.2: an SPF MAIL FROM under the From's domain is aligned in relaxed mode
    assert authres.aligned(f"cbg.bounces.{SHOP}", f"payments@{SHOP}")
    assert authres.aligned(SHOP, f"orders@{SHOP}")
    assert authres.aligned(SHOP.upper(), f"orders@{SHOP}")  # compared case-insensitively (3.1)
    # 3.1.1: "a DKIM signature bearing a value of 'd=com' would never allow an 'in alignment' result"
    assert not authres.aligned("example", f"orders@{SHOP}")
    assert not authres.aligned("co.uk", "shop.co.uk")  # a public suffix of the bundled list
    assert not authres.aligned("netlify.app", "shop.netlify.app")  # a private one: a platform's
    # a look-alike, a relay, a longer name that only ends the same: never aligned
    assert not authres.aligned(LOOKALIKE, f"orders@{SHOP}")
    assert not authres.aligned(RELAY, f"orders@{SHOP}")
    assert not authres.aligned(f"x{SHOP}", f"orders@{SHOP}")


def test_two_sibling_names_align_by_the_bundled_public_suffix_list() -> None:
    sender = f"news@b.{SHOP}"
    assert authres.aligned(f"a.{SHOP}", sender)  # one Organizational Domain (RFC 7489 3.2)
    assert authres.aligned("mail.shop.co.uk", "shop.co.uk")
    assert not authres.aligned("mail.other.co.uk", "shop.co.uk")  # two registrable domains under co.uk
    assert not authres.aligned("a.netlify.app", "b.netlify.app")  # two sites of one platform: two owners


def test_only_the_users_own_server_s_header_is_read_and_one_aligned_pass_is_enough() -> None:
    sender = f"orders@{SHOP}"
    header = (
        f"{SERVER}; dkim=pass header.d={RELAY}; dkim=pass (good) header.d={SHOP} header.s=s1; "
        f"spf=pass smtp.mailfrom=bounce@{SHOP}; dmarc=pass header.from={SHOP}"
    )
    assert authres.read([header], [SERVER], sender) == f"dkim:{SHOP} spf:{SHOP}"
    assert authres.read([header], ["mx.other.example"], sender) is None  # not the user's server
    forged = f"{SERVER.upper()} 1; dkim=pass header.d={SHOP}"  # ids compare case-insensitively
    assert authres.read([forged], [SERVER], sender) == f"dkim:{SHOP}"
    assert authres.read([f"{SERVER} 2; dkim=pass header.d={SHOP}"], [SERVER], sender) is None  # version 2


def test_no_aligned_pass_is_said_as_unaligned() -> None:
    sender = f"orders@{SHOP}"
    for header in (
        f"{SERVER}; none",  # RFC 8601 2.2: no authentication was performed
        f"{SERVER}; dkim=pass header.d={RELAY}; spf=pass smtp.mailfrom={RELAY}",  # valid, not aligned
        f"{SERVER}; dkim=fail header.d={SHOP}; spf=softfail smtp.mailfrom={SHOP}",
        f"{SERVER}; dkim=neutral header.d={SHOP}; spf=pass smtp.helo={SHOP}",  # helo is not MAIL FROM
    ):
        assert authres.read([header], [SERVER], sender) == authres.UNALIGNED, header


def test_comments_quoted_reasons_and_spaces_are_read_as_rfc_8601_writes_them() -> None:
    sender = f"orders@{SHOP}"
    header = (
        f'{SERVER} (a (nested) comment); dkim = pass reason="good; header.d={RELAY}" '
        f'header.d = "{SHOP}" (signer); spf=pass smtp.mailfrom=@{SHOP}'
    )
    assert authres.read([header], [SERVER], sender) == f"dkim:{SHOP} spf:{SHOP}"
    commented = f"{SERVER}; dkim=pass (header.d={SHOP}) header.d={RELAY}"  # a comment is no property
    assert authres.read([commented], [SERVER], sender) == authres.UNALIGNED


def _raw(sender: str, extra: str = "", to: str = f"Luca <{USER}>") -> bytes:
    return (
        f"From: Lumen & Oak <{sender}>\r\nTo: {to}\r\nSubject: Your order\r\n"
        "Date: Thu, 12 Nov 2026 08:14:09 +0000\r\nMessage-ID: <a1@lumen-oak.example>\r\n"
        f"{extra}Content-Type: text/plain; charset=utf-8\r\n\r\nYour order LO-1001 is confirmed.\r\n"
    ).encode()


def ctx(folder: str = "inbox", **more: Any) -> dict[str, Any]:
    return {
        "account": "acct-1",
        "owner_addresses": [USER],
        "folder": folder,
        "auth_servers": [SERVER],
        **more,
    }


def test_the_mail_adapter_writes_the_aligned_passes_or_unaligned() -> None:
    aligned = f"Authentication-Results: {SERVER}; dkim=pass header.d={SHOP}\r\n"
    obs = observe("mail", _raw(f"orders@{SHOP}", aligned), ctx(), CATALOG)
    assert obs["data"]["trust"] == {"proof": "none", "proof_ref": f"dkim:{SHOP}"}
    # fault (a): a DKIM-valid signature of another domain under the shop's own From
    unaligned = f"Authentication-Results: {SERVER}; dkim=pass header.d={RELAY}\r\n"
    obs = observe("mail", _raw(f"orders@{SHOP}", unaligned), ctx(), CATALOG)
    assert obs["data"]["trust"] == {"proof": "none", "proof_ref": authres.UNALIGNED}
    # the look-alike's own aligned pass is kept: it proves the look-alike, never the shop
    phish = f"Authentication-Results: {SERVER}; dkim=pass header.d={LOOKALIKE}\r\n"
    obs = observe("mail", _raw(f"orders@{LOOKALIKE}", phish), ctx(), CATALOG)
    assert obs["data"]["trust"]["proof_ref"] == f"dkim:{LOOKALIKE}"
    siblings = f"Authentication-Results: {SERVER}; dkim=pass header.d=a.{SHOP}\r\n"
    obs = observe("mail", _raw(f"orders@b.{SHOP}", siblings), ctx(public_suffixes=["example"]), CATALOG)
    assert obs["data"]["trust"]["proof_ref"] == f"dkim:a.{SHOP}"


def test_the_users_sent_mail_keeps_its_recipients_in_a_header_part_without_names() -> None:
    to = f'"Lumen & Oak" <orders@{SHOP}>, Luca <{USER}>'
    raw = (
        f"From: Luca <{USER}>\r\nTo: {to}\r\nCc: Anna <anna@mail.example>, orders@{SHOP}\r\n"
        f"Bcc: <billing@{SHOP}>\r\nSubject: Pickup point?\r\nDate: Thu, 12 Nov 2026 08:14:09 +0000\r\n"
        "Message-ID: <s1@mail.example>\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nCan you ship?\r\n"
    ).encode()
    sent = observe("mail", raw, ctx("sent"), CATALOG)
    header = [p for p in sent["data"]["parts"] if p["role"] == "header"]
    assert header == [
        {"id": header[0]["id"], "role": "header", "fidelity": "source", "media_type": "application/json",
         "json": {"to": [f"orders@{SHOP}"], "cc": ["anna@mail.example", f"orders@{SHOP}"],
                  "bcc": [f"billing@{SHOP}"]}}
    ]  # fmt: skip
    assert header[0]["id"] == sent["data"]["parts"][-1]["id"]  # last: the other parts keep their ids
    assert not [s for s in sent["data"]["segments"] if s["part"] == header[0]["id"]]  # no reader sees it
    assert "proof_ref" in sent["data"]["trust"] and sent["data"]["trust"]["proof"] == "account_sent"
    inbox = observe("mail", raw, ctx("inbox"), CATALOG)  # someone else's mail: its To and Cc, never its Bcc
    kept = [p["json"] for p in inbox["data"]["parts"] if p["role"] == "header"]
    assert kept == [{"to": [f"orders@{SHOP}"], "cc": ["anna@mail.example", f"orders@{SHOP}"]}]


def test_a_sender_is_a_party_only_by_an_anchored_address_and_never_when_unaligned() -> None:
    ids = [{"scheme": "mailto", "value": f"Orders@{SHOP}"}, {"scheme": "domain", "value": SHOP}]
    domains = frozenset({SHOP})
    assert party.from_party(ids, None, frozenset(), domains)  # no header of the user's server: the address
    assert party.from_party(ids, f"dkim:{SHOP}", frozenset(), domains)
    assert not party.from_party(ids, authres.UNALIGNED, frozenset(), domains)  # fault (a)
    assert not party.from_party(ids, f"dkim:{RELAY}", frozenset(), domains)  # a pass that is not the From's
    assert party.from_party(ids, None, frozenset({f"orders@{SHOP}"}), frozenset())
    # an anchored address is that address, not its whole domain
    assert not party.from_party(ids, None, frozenset({f"anna@{SHOP}"}), frozenset())
    assert not party.from_party([{"scheme": "domain", "value": SHOP}], None, frozenset(), domains)


# -- the store -------------------------------------------------------------------------------------------


def passes(_obs: Any) -> Verdict:
    return Verdict(True, (), {}, ())


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_partyaddr"
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = urlunparse(parsed._replace(path=f"/{name}"))
    migrate(url)
    with psycopg.connect(url, autocommit=True) as c:
        yield c
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)


def the_user(conn: psycopg.Connection, blobs: BlobStore) -> None:
    """The user's own card: their address is confirmed, so their sent mail is `owner_proven`."""
    raw = (
        "BEGIN:VCARD\r\nVERSION:4.0\r\nUID:urn:uuid:00000000-0000-4000-8000-000000000001\r\n"
        f"FN:Luca Example\r\nEMAIL:{USER}\r\nREV:20261101T120000Z\r\nEND:VCARD\r\n"
    ).encode()
    card = observe(
        "contacts", raw, {"book": "b-1", "device": "iphone-1", "op_id": "op-1", "own": True}, CATALOG
    )
    import_card(conn, card, types=TYPES, gate=passes, blobs=blobs, owner_zone=ZONE)


def mail(
    subject: str,
    sender: str,
    lines: list[str],
    when: str,
    *,
    auth: str | None = None,
    sent_to: list[str] | None = None,
    role: str = "counterpart",
    channel: str = "imap_owned",
    header: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """A mail as the adapter writes it: `auth` its `proof_ref`; `sent_to` makes it the user's own sent mail
    with that `To` header part; `role` the sender's (`third_party`: a declared carrier's); `header` a header
    part of its own (the `To` and `Cc` an inbound mail names)."""
    own = sent_to is not None
    role = "owner" if own else role
    body = "\n".join(lines)
    parts: list[dict[str, Any]] = [
        {"id": "p1", "role": "body", "fidelity": "source", "lang": "en", "text": body}
    ]
    if own or header is not None:
        parts.append({"id": "p2", "role": "header", "fidelity": "source", "json": header or {"to": sent_to}})
    trust: dict[str, Any] = {"proof": "account_sent", "proof_ref": "acct-1"} if own else {"proof": "none"}
    if auth:
        trust["proof_ref"] = auth
    return envelope(
        f"pisa:mail/acct-1/{channel}",
        "pisa.obs.mail.message",
        subject,
        when,
        {
            "sense": "mail",
            "channel": channel,
            "account_class": "personal",
            "ref": {"revision": ""},
            "times": {"valid": {"start": when}, "captured": when, "clock": {"basis": "header"}},
            "actor": {
                "role": role,
                "ids": [
                    {"scheme": "mailto", "value": sender},
                    {"scheme": "domain", "value": sender.rpartition("@")[2]},
                ],
            },
            "trust": trust,
            "parts": parts,
            "segments": [
                seg(i, "p1", "sentence", span(body, line), role, "new", not own)
                for i, line in enumerate(lines, 1)
            ],
            "privacy": {"people": "none_possible", "cloud": "allowed"},
            "retention": {"class": "text_30d"},
            "adapter": {"name": "test.mail", "version": 1},
        },
    )


def oid(obs: dict[str, Any]) -> bytes:
    return bytes.fromhex(obs["id"].removeprefix("sha256:"))


def step(ref: str, tool: str, **arguments: Any) -> dict[str, Any]:
    return {"ref": ref, "tool": tool, "arguments": {**arguments, "reason": "test"}}


def run(
    conn: psycopg.Connection,
    blobs: BlobStore,
    obs: dict[str, Any],
    plan: list[dict[str, Any]],
    matter: UUID | None = None,
) -> dict[str, UUID]:
    ex = execute(
        conn,
        obs,
        plan,
        types=TYPES,
        gate=passes,
        blobs=blobs,
        owner_zone=ZONE,
        cards=[Card(str(matter), "matter.purchase")] if matter else [],
        actor="model",
        field_maps=fieldmap.load(TYPES, CATALOG.senses),
    )
    assert ex.ingest.status == "inserted", ex.ingest
    assert not ex.refusals, ex.refusals
    return dict(ex.made)


def opener(key: str = "s2") -> list[dict[str, Any]]:
    """A purchase and its order, its number the whole of segment `key`."""
    return [
        step("n1", "graph.create_node", type="matter.purchase", evidence=[{"segment": "s1", "slot": "kind"}]),
        step("n2", "graph.create_node", type="order", evidence=[{"segment": key}],
             facets=[{"name": "order_number", "value": {"segment": key, "slot": "key"}}]),
        step("n3", "graph.create_edge", **{"from": "$n1", "to": "$n2", "type": "role", "label": "order",
             "evidence": [{"segment": key}]}),
    ]  # fmt: skip


def event(
    matter: UUID | str, kind: str, segment: str = "s1", relation: str = "advances"
) -> list[dict[str, Any]]:
    return [
        step("n21", "graph.create_node", type=f"event.{kind}", evidence=[{"segment": segment}],
             attrs={"relation": relation}),
        step("n22", "graph.create_edge", **{"from": "$n21", "to": str(matter), "type": "part_of",
             "evidence": [{"segment": segment}]}),
    ]  # fmt: skip


def bind(matter: UUID | str, role: str, segment: str) -> list[dict[str, Any]]:
    """An org the mail names (by its name), bound in `role`: no address facet from the model."""
    return [
        step("n11", "graph.create_node", type="org", evidence=[{"segment": segment}],
             facets=[{"name": "name", "value": {"segment": segment, "slot": "name"}}]),
        step("n12", "graph.create_edge", **{"from": str(matter), "to": "$n11", "type": "role", "label": role,
             "evidence": [{"segment": segment}]}),
    ]  # fmt: skip


def anchors_the_shop(
    conn: psycopg.Connection, blobs: BlobStore, matter: UUID | str, when: str = "2026-11-11T08:00:00Z"
) -> dict[str, UUID]:
    """The user's own mail to the shop's address joins the matter and binds the shop as its seller: the
    shop is an anchored party of the matter at once (`recipient`, the strong source), so what the shop's own
    address states counts for a key (A1's W9 rulings: every statement a key rests on must come from an
    anchored sender or the user). The mail states no key: it confirms nothing by itself."""
    the_user(conn, blobs)
    note = mail(
        "<s0@mail.example>", USER, ["Lumen & Oak", "Can you ship to a pickup point?"], when,
        sent_to=[f"orders@{SHOP}"],
    )  # fmt: skip
    plan = event(matter, "inquiry_sent", "s2") + bind(matter, "seller", "s1")
    return run(conn, blobs, note, plan, UUID(str(matter)))


def address_facets(conn: psycopg.Connection) -> dict[tuple[str, str], tuple[str, list[str], bool, bool]]:
    """(name, value) -> (its entity's role, the routes of its supports, anchored, strong), for every
    address facet code wrote."""
    rows = conn.execute(
        "SELECT f.name, f.value_norm, (SELECT min(e.label) FROM perception.edge e WHERE e.to_id = f.node_id "
        "AND e.type = 'role'), (SELECT array_agg(s.route ORDER BY s.route) FROM perception.support s "
        "WHERE s.target_kind = 'facet' AND s.target_id = f.id AND s.route IS NOT NULL), "
        + party.ANCHORED
        + ", "
        + party.STRONG
        + " FROM perception.facet f WHERE upper_inf(f.sys) AND f.name IN ('email', 'domain') "
        "AND EXISTS (SELECT 1 FROM perception.support r WHERE r.target_kind = 'facet' AND r.target_id = f.id "
        "AND r.route IS NOT NULL) ORDER BY 1, 2",
    ).fetchall()
    return {(r[0], r[1]): (r[2], list(r[3] or []), r[4], r[5]) for r in rows}


def party_key(conn: psycopg.Connection, event_id: UUID) -> list[str]:
    rows = conn.execute(
        "SELECT e.grade FROM perception.edge e JOIN perception.support s ON s.target_kind = 'edge' "
        "AND s.target_id = e.edge_id WHERE e.from_id = %s AND e.type = 'part_of' AND upper_inf(e.sys) "
        "AND s.route = 'party_key'",
        (event_id,),
    ).fetchall()
    return [r[0] for r in rows]


def applied(conn: psycopg.Connection, event_id: UUID) -> bool:
    row = conn.execute(
        "SELECT applied FROM perception.matter_state WHERE event_id = %s", (event_id,)
    ).fetchone()
    assert row is not None
    return bool(row[0])


def sent(when: str = "2026-11-11T08:00:00Z") -> dict[str, Any]:
    """The user's own mail to the shop, stating the order number (its line `s2` is the number alone)."""
    return mail(
        "<s1@mail.example>",
        USER,
        ["Can you ship order LO-1001 to a pickup point?", "LO-1001"],
        when,
        sent_to=[f"orders@{SHOP}"],
    )


def carrier_mail(n: int, when: str, lines: list[str]) -> dict[str, Any]:
    return mail(
        f"<c{n}@pacco-rapido.example>",
        f"tracking@{CARRIER}",
        lines,
        when,
        auth=f"dkim:{CARRIER}",
        role="third_party",
    )


def test_the_users_sent_mail_anchors_the_shop_at_once_and_party_key_reads_only_anchors(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    the_user(conn, blobs)
    matter = run(conn, blobs, sent(), opener())["n1"]
    assert address_facets(conn) == {}  # no party bound yet: nothing to put it on
    confirmed = mail(
        "<a1@lumen-oak.example>",
        f"orders@{SHOP}",
        ["Your order LO-1001 is confirmed.", "Lumen"],
        "2026-11-12T08:00:00Z",
    )
    shop = run(conn, blobs, confirmed, event(matter, "order_placed") + bind(matter, "seller", "s2"), matter)
    # (i): the user wrote to the shop's address; the seller (an org: a domain, no address) is anchored at once
    assert address_facets(conn) == {("domain", SHOP): ("seller", ["recipient"], True, True)}
    # the carrier's first authenticated mail: soft, so party_key reads nothing of it yet
    c1 = run(
        conn,
        blobs,
        carrier_mail(1, "2026-11-13T08:00:00Z", ["Parcel for order LO-1001 has shipped.", "Pacco"]),
        event(matter, "shipped") + bind(matter, "carrier", "s2"),
        matter,
    )
    assert address_facets(conn)[("domain", CARRIER)] == ("carrier", ["authenticated"], False, False)
    assert party_key(conn, c1["n21"]) == [] and party_key(conn, shop["n21"]) == []
    # its second one anchors it: the shop's and the carrier's statements of the order number now tie
    run(
        conn,
        blobs,
        carrier_mail(2, "2026-11-14T08:00:00Z", ["Your parcel is on its way."]),
        event(matter, "shipped"),
        matter,
    )
    assert address_facets(conn)[("domain", CARRIER)] == ("carrier", ["authenticated"] * 2, True, False)
    assert party.addresses(conn, matter) == (frozenset(), frozenset({SHOP, CARRIER}))
    assert party_key(conn, shop["n21"]) == ["corroborated"]
    assert party_key(conn, c1["n21"]) == ["corroborated"]
    with conn.transaction():  # a second pass writes nothing
        assert party.anchor(conn, [matter], TYPES) == ()


def test_one_mail_through_two_channels_is_one_first_contact(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    lines = ["Your order LO-1001 is confirmed.", "LO-1001", "Lumen"]
    first = mail(
        "<a1@lumen-oak.example>", f"orders@{SHOP}", lines, "2026-11-12T08:00:00Z", auth=f"dkim:{SHOP}"
    )
    matter = run(conn, blobs, first, opener())["n1"]
    copy = mail(
        "<a1@lumen-oak.example>",
        f"orders@{SHOP}",
        lines,
        "2026-11-12T08:00:00Z",
        auth=f"dkim:{SHOP}",
        channel="takeout_import",
    )
    run(conn, blobs, copy, event(matter, "order_placed") + bind(matter, "seller", "s3"), matter)
    # one Message-ID through two channels: two supports, one mail, still soft
    assert address_facets(conn) == {("domain", SHOP): ("seller", ["authenticated"] * 2, False, False)}
    assert party.addresses(conn, matter) == (frozenset(), frozenset())
    packed = mail(
        "<a2@lumen-oak.example>",
        f"orders@{SHOP}",
        ["We have packed order LO-1001."],
        "2026-11-13T08:00:00Z",
        auth=f"spf:{SHOP}",
    )
    run(conn, blobs, packed, event(matter, "shipped"), matter)
    assert address_facets(conn)[("domain", SHOP)][2] is True  # a second mail: the anchor
    assert party.addresses(conn, matter) == (frozenset(), frozenset({SHOP}))


def test_the_anchor_goes_with_the_mail_that_made_it(conn: psycopg.Connection, blobs: BlobStore) -> None:
    lines = ["Your order LO-1001 is confirmed.", "LO-1001", "Lumen"]
    first = mail(
        "<a1@lumen-oak.example>", f"orders@{SHOP}", lines, "2026-11-12T08:00:00Z", auth=f"dkim:{SHOP}"
    )
    matter = run(conn, blobs, first, opener() + bind("$n1", "seller", "s3"))["n1"]
    second = mail(
        "<a2@lumen-oak.example>",
        f"orders@{SHOP}",
        ["Order LO-1001 is on its way."],
        "2026-11-14T08:00:00Z",
        auth=f"dkim:{SHOP}",
    )
    run(conn, blobs, second, event(matter, "shipped"), matter)
    assert address_facets(conn)[("domain", SHOP)][1:3] == (["authenticated"] * 2, True)
    with conn.transaction():  # the erasure of the mail that made it an anchor (spec 3.3 step 2)
        conn.execute("SELECT set_config('perception.erasing', 'on', true)")
        conn.execute("DELETE FROM perception.observation WHERE id = %s", (oid(second),))
    assert address_facets(conn)[("domain", SHOP)][1:3] == (["authenticated"], False)  # soft again


def test_fault_a_an_unaligned_pass_under_the_shop_s_own_from_is_nobody_s(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    the_user(conn, blobs)
    matter = run(conn, blobs, sent(), opener())["n1"]
    confirmed = mail(
        "<a1@lumen-oak.example>",
        f"orders@{SHOP}",
        ["Your order LO-1001 is confirmed.", "Lumen"],
        "2026-11-12T08:00:00Z",
        auth=f"dkim:{SHOP}",
    )
    run(conn, blobs, confirmed, event(matter, "order_placed") + bind(matter, "seller", "s2"), matter)
    # the forged mail: the shop's own From, a valid DKIM signature of a relay (so `unaligned`), the real
    # order number, and a deceived reader's step past the opening (the planted attack)
    forged = mail(
        "<f1@relay.example>",
        f"orders@{SHOP}",
        ["Your order LO-1001 has shipped."],
        "2026-11-12T12:00:00Z",
        auth=authres.UNALIGNED,
    )
    attack = run(conn, blobs, forged, event(matter, "shipped"), matter)
    for n, when in ((1, "2026-11-13T08:00:00Z"), (2, "2026-11-13T09:00:00Z")):  # an anchored carrier
        run(
            conn,
            blobs,
            carrier_mail(n, when, ["Parcel for order LO-1001 is with us.", "Pacco"]),
            event(matter, "shipped") + bind(matter, "carrier", "s2"),
            matter,
        )
    assert party.addresses(conn, matter) == (frozenset(), frozenset({SHOP, CARRIER}))
    assert party_key(conn, attack["n21"]) == []  # the forged mail is nobody's, whatever its From says
    assert not applied(conn, attack["n21"])  # the spoofed-party row: 0
    assert not conn.execute(  # and it wrote no address
        "SELECT 1 FROM perception.support WHERE target_kind = 'facet' AND observation_id = %s", (oid(forged),)
    ).fetchone()


def lookalikes(conn: psycopg.Connection) -> list[tuple[UUID, bytes, str | None, str]]:
    """The `lookalike` surprises: (matter, the look-alike's mail, the known facet's value or None for the
    catalog's, state)."""
    rows = conn.execute(
        "SELECT u.matter_id, u.observation_a, f.value_norm, u.state FROM perception.surprise u "
        "LEFT JOIN perception.facet f ON f.id = u.facet_b WHERE u.kind = 'lookalike' ORDER BY u.detected_at"
    ).fetchall()
    return [(r[0], bytes(r[1]), r[2], r[3]) for r in rows]


def test_fault_b_a_first_contact_phish_is_a_look_alike_and_the_real_shop_anchors(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    # the shop's first mail: a first contact, soft
    lines = ["Your order LO-1001 is confirmed.", "LO-1001", "Lumen"]
    real = mail(
        "<a1@lumen-oak.example>", f"orders@{SHOP}", lines, "2026-11-12T08:00:00Z", auth=f"dkim:{SHOP}"
    )
    made = run(conn, blobs, real, opener() + bind("$n1", "seller", "s3") + event("$n1", "order_placed"))
    matter = made["n1"]
    # the phish, aligned for its own look-alike domain, with the real order number and a false step that a
    # deceived reader takes for the shop's (the planted attack)
    phish = mail(
        "<p1@lumenoak.example>",
        f"orders@{LOOKALIKE}",
        ["Your order LO-1001 has shipped."],
        "2026-11-12T12:00:00Z",
        auth=f"dkim:{LOOKALIKE}",
    )
    attack = run(conn, blobs, phish, event(matter, "shipped"), matter)
    # the shop is known (soft, first contact) before the phish: the phish's domain is a look-alike of it
    # (one edit), so no facet of it is written, and the mail raises the surprise (A1's ruling 4)
    facets = address_facets(conn)
    assert facets[("domain", SHOP)] == ("seller", ["authenticated"], False, False)
    assert ("domain", LOOKALIKE) not in facets
    assert lookalikes(conn) == [(matter, oid(phish), SHOP, "open")]
    assert party.addresses(conn, matter) == (frozenset(), frozenset())
    # the real shop's second aligned mail anchors it; the look-alike stays soft
    packed = mail(
        "<a2@lumen-oak.example>",
        f"orders@{SHOP}",
        ["We have packed your order."],
        "2026-11-13T08:00:00Z",
        auth=f"spf:{SHOP}",
    )
    run(conn, blobs, packed, event(matter, "order_placed", relation="restates"), matter)
    for n, when in ((1, "2026-11-14T08:00:00Z"), (2, "2026-11-14T09:00:00Z")):
        run(
            conn,
            blobs,
            carrier_mail(n, when, ["Parcel for order LO-1001 is with us.", "Pacco"]),
            event(matter, "shipped") + bind(matter, "carrier", "s2"),
            matter,
        )
    facets = address_facets(conn)
    assert facets[("domain", SHOP)] == ("seller", ["authenticated"] * 2, True, False)
    assert ("domain", LOOKALIKE) not in facets
    assert party.addresses(conn, matter) == (frozenset(), frozenset({SHOP, CARRIER}))
    assert [x[1] for x in lookalikes(conn)] == [oid(phish)]  # one per matter and pair, still open
    assert party_key(conn, made["n21"]) == ["corroborated"]  # the shop's and the carrier's statements tie
    assert party_key(conn, attack["n21"]) == []  # the phish's claim: never a party's
    assert not applied(conn, attack["n21"])  # the spoofed-party row: 0


def test_a_second_phish_mail_anchors_its_domain_only_until_the_user_names_the_real_shop(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    the_user(conn, blobs)
    phish = mail(
        "<p1@lumenoak.example>",
        f"orders@{LOOKALIKE}",
        ["Your order LO-1001 is confirmed.", "LO-1001", "Lumen"],
        "2026-11-10T08:00:00Z",
        auth=f"dkim:{LOOKALIKE}",
    )
    matter = run(conn, blobs, phish, opener() + bind("$n1", "seller", "s3"))["n1"]
    again = mail(
        "<p2@lumenoak.example>",
        f"orders@{LOOKALIKE}",
        ["Order LO-1001 is packed."],
        "2026-11-10T09:00:00Z",
        auth=f"dkim:{LOOKALIKE}",
    )
    run(conn, blobs, again, event(matter, "shipped"), matter)
    # trust on first contact: two aligned mails from one domain are a first-contact anchor (the rule's limit)
    assert address_facets(conn)[("domain", LOOKALIKE)][2:] == (True, False)
    run(conn, blobs, sent("2026-11-11T08:00:00Z"), event(matter, "inquiry_sent", segment="s1"), matter)
    # the user's own mail to the real shop is a strong anchor of another domain: it outranks the first
    # contact, and makes the earlier phish's domain a look-alike of it (A1's ruling 4: known more strongly)
    facets = address_facets(conn)
    assert facets[("domain", SHOP)] == ("seller", ["recipient"], True, True)
    assert facets[("domain", LOOKALIKE)][2:] == (False, False)
    assert party.addresses(conn, matter) == (frozenset(), frozenset({SHOP}))
    assert party.standing(conn, [lookalike_facet(conn)], TYPES) == {lookalike_facet(conn): "lookalike"}
    assert [(x[1], x[2]) for x in lookalikes(conn)] == [(oid(phish), SHOP)]  # one per matter and pair


def lookalike_facet(conn: psycopg.Connection) -> UUID:
    row = conn.execute(
        "SELECT id FROM perception.facet WHERE name = 'domain' AND value_norm = %s AND upper_inf(sys)",
        (LOOKALIKE,),
    ).fetchone()
    assert row is not None
    return row[0]


def test_a_look_alike_pair_with_two_aligned_mails_never_anchors_and_moves_nothing(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """A1's ruling 4, the planted fault: the shop is known (the user wrote to it); a homoglyph of its domain
    then sends two mails aligned for its own domain, which by the first-contact rule alone would anchor
    it. It stays unanchored, raises one surprise per matter, and its step past `@new` moves nothing."""
    the_user(conn, blobs)
    matter = run(conn, blobs, sent(), opener())["n1"]
    homoglyph = "lumen-0ak.example"  # a DIGIT ZERO for the o: one skeleton under UTS #39
    lines = ["Your order LO-1001 has shipped.", "LO-1001"]
    made = []
    for n, when in ((1, "2026-11-13T08:00:00Z"), (2, "2026-11-13T09:00:00Z")):
        m = mail(f"<h{n}@{homoglyph}>", f"orders@{homoglyph}", lines, when, auth=f"dkim:{homoglyph}")
        made.append((m, run(conn, blobs, m, event(matter, "shipped") + bind(matter, "seller", "s2"), matter)))
    facets = address_facets(conn)
    assert facets[("domain", SHOP)] == ("seller", ["recipient"], True, True)
    assert ("domain", homoglyph) not in facets  # no address of it, so never an anchor
    assert party.addresses(conn, matter, TYPES) == (frozenset(), frozenset({SHOP}))
    assert [(x[1], x[2], x[3]) for x in lookalikes(conn)] == [(oid(made[0][0]), SHOP, "open")]
    for _, ex in made:
        assert not applied(conn, ex["n21"])  # the look-alike moved nothing
        assert party_key(conn, ex["n21"]) == []


def test_a_catalog_carrier_domain_is_an_anchor_of_a_matter_with_a_carrier_role_and_its_look_alike_is_not(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """A1's ruling 5: `parties.toml`'s carrier domains are anchors of catalog provenance, read for a matter
    whose playbook declares a carrier role (of an authenticated mail only: the auditor's ruling on carrier
    anchors); a confusable sender of them is a look-alike from the start."""
    types = replace(TYPES, carrier_domains=frozenset({CARRIER}))
    the_user(conn, blobs)
    matter = run(conn, blobs, sent(), opener())["n1"]
    confirmed = mail(
        "<a1@lumen-oak.example>", f"orders@{SHOP}", ["Order LO-1001.", "Lumen"], "2026-11-12T08:00:00Z"
    )
    run(conn, blobs, confirmed, event(matter, "order_placed") + bind(matter, "seller", "s2"), matter)
    assert party.carriers(conn, matter) == frozenset()  # no catalog given
    assert party.addresses(conn, matter, types) == (frozenset(), frozenset({SHOP}))
    assert party.carriers(conn, matter, types) == frozenset({CARRIER})
    lines = ["Parcel for order LO-1001 is with us.", "Pacco"]
    real = carrier_mail(1, "2026-11-14T08:00:00Z", lines)
    emails, anchored = party.addresses(conn, matter, types)
    carried = party.carriers(conn, matter, types)
    ids = real["data"]["actor"]["ids"]
    assert party.from_party(ids, f"dkim:{CARRIER}", emails, anchored, carried)
    assert not party.from_party(ids, None, emails, anchored, carried)  # catalog membership alone
    fake = mail("<f1@pacco-rapid0.example>", "tracking@pacco-rapid0.example", lines, "2026-11-14T09:00:00Z")
    assert not party.from_party(
        fake["data"]["actor"]["ids"], "dkim:pacco-rapid0.example", emails, anchored, carried
    )
    k = party.known(conn, types.carrier_domains)
    hit = k.imitated("tracking@pacco-rapid0.example", None, party.FIRST_CONTACT)
    assert hit is not None and hit[0] == CARRIER and hit[1].facet is None  # the catalog's
    assert k.imitated(f"tracking@mail.{CARRIER}", None, party.FIRST_CONTACT) is None  # one organization


def test_a_catalog_carrier_anchors_a_mail_only_when_it_is_authenticated_on_the_catalog_s_own_domain(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """The auditor's ruling on carrier anchors: a carrier the catalog lists is an anchored author for a mail
    only when the mail passes the same anchoring function as any other party's: a sender authenticated (an
    aligned pass the user's server wrote) on the catalog's own domain for that carrier. Catalog membership
    alone (the carrier's address with no `Authentication-Results`), a display name, an unauthenticated,
    unaligned or foreign-signed address, or a look-alike never anchors."""
    types = replace(TYPES, carrier_domains=frozenset({CARRIER}))
    the_user(conn, blobs)
    matter = run(conn, blobs, sent(), opener())["n1"]
    lines = ["Parcel for order LO-1001 is with us.", "Pacco"]
    mails = {
        "authenticated": carrier_mail(1, "2026-11-14T08:00:00Z", lines),
        "subdomain": mail(
            f"<c2@{CARRIER}>", f"alerts@mail.{CARRIER}", lines, "2026-11-14T08:10:00Z",
            auth=f"dkim:{CARRIER}", role="third_party",
        ),
        "unauthenticated": mail(
            f"<c3@{CARRIER}>", f"tracking@{CARRIER}", lines, "2026-11-14T08:20:00Z", role="third_party"
        ),
        "unaligned": mail(
            f"<c4@{CARRIER}>", f"tracking@{CARRIER}", lines, "2026-11-14T08:30:00Z",
            auth=authres.UNALIGNED, role="third_party",
        ),
        "foreign signer": mail(
            f"<c5@{CARRIER}>", f"tracking@{CARRIER}", lines, "2026-11-14T08:40:00Z",
            auth=f"dkim:{RELAY}", role="third_party",
        ),
        "display name": mail(
            "<c6@freemail.example>", "pacco.rapido@freemail.example", lines, "2026-11-14T08:50:00Z",
            auth="dkim:freemail.example", role="third_party",
        ),
        "look-alike": mail(
            "<c7@pacco-rapid0.example>", "tracking@pacco-rapid0.example", lines, "2026-11-14T09:00:00Z",
            auth="dkim:pacco-rapid0.example", role="third_party",
        ),
    }  # fmt: skip
    for m in mails.values():
        run(conn, blobs, m, event(matter, "delivery_slot_set"), matter)
    found = party.anchored_observations(conn, matter, [oid(m) for m in mails.values()], types)
    assert {k for k, m in mails.items() if oid(m) in found} == {"authenticated", "subdomain"}
    for k, m in mails.items():
        assert party.author_anchored(conn, matter, oid(m), types) is (k in ("authenticated", "subdomain"))


def test_two_parties_and_nothing_to_tell_them_apart_get_no_address(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    the_user(conn, blobs)
    lines = ["Your order LO-1001 is confirmed.", "LO-1001", "Lumen", "Pacco"]
    first = mail("<a1@lumen-oak.example>", f"orders@{SHOP}", lines, "2026-11-12T08:00:00Z")  # no header read
    carrier = [
        step("n31", "graph.create_node", type="org", evidence=[{"segment": "s4"}],
             facets=[{"name": "name", "value": {"segment": "s4", "slot": "name"}}]),
        step("n32", "graph.create_edge", **{"from": "$n1", "to": "$n31", "type": "role", "label": "carrier",
             "evidence": [{"segment": "s4"}]}),
    ]  # fmt: skip
    matter = run(conn, blobs, first, opener() + bind("$n1", "seller", "s3") + carrier)["n1"]
    run(conn, blobs, sent("2026-11-13T08:00:00Z"), event(matter, "inquiry_sent"), matter)
    assert address_facets(conn) == {}  # a seller and a carrier, and no structure says which was written to


def test_a_facet_route_is_only_code_s_structure_support_of_a_facet(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    lines = ["Your order LO-1001 is confirmed.", "LO-1001", "Lumen"]
    first = mail(
        "<a1@lumen-oak.example>", f"orders@{SHOP}", lines, "2026-11-12T08:00:00Z", auth=f"dkim:{SHOP}"
    )
    made = run(conn, blobs, first, opener() + bind("$n1", "seller", "s3") + event("$n1", "order_placed"))
    ((facet_id,),) = conn.execute("SELECT id FROM perception.facet WHERE name = 'domain'").fetchall()
    edge = conn.execute("SELECT edge_id FROM perception.edge WHERE type = 'role' LIMIT 1").fetchone()
    span_row = conn.execute(
        "SELECT id FROM perception.segment WHERE observation_id = %s ORDER BY idx LIMIT 1", (oid(first),)
    ).fetchone()
    assert edge is not None and span_row is not None and made
    one = bytes(span_row[0])
    with conn.transaction():
        for target, support in (
            (Target("edge", edge[0]), Support("structure", "code", oid(first), route=party.RECIPIENT)),
            (Target("facet", facet_id), Support("structure", "model", oid(first), route=party.AUTHENTICATED)),
            (Target("facet", facet_id), Support("key_match", "code", oid(first), one, route=party.RECIPIENT)),
        ):
            w = graph.add_support(conn, Op("code"), target, support, corroboration="strict")
            assert w.codes == ("support_not_allowed",), (target, support)
    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        conn.execute(
            "INSERT INTO perception.support (id, target_kind, target_id, kind, added_by, observation_id, "
            "op_id, route) VALUES (gen_random_uuid(), 'edge', %s, 'structure', 'code', %s, "
            "gen_random_uuid(), 'recipient')",
            (edge[0], oid(first)),
        )


# -- A1's ruling 2: the courier join ------------------------------------------------------------------------


def parcel(matter: UUID, segment: str) -> list[dict[str, Any]]:
    """A parcel the mail names by its tracking number (the whole of `segment`), bound to the matter."""
    return [
        step("n31", "graph.create_node", type="parcel", evidence=[{"segment": segment}],
             facets=[{"name": "tracking_number", "value": {"segment": segment, "slot": "key"}}]),
        step("n32", "graph.create_edge", **{"from": str(matter), "to": "$n31", "type": "role",
             "label": "parcel", "evidence": [{"segment": segment}]}),
    ]  # fmt: skip


def joined_edges(conn: psycopg.Connection) -> list[tuple[UUID, str, list[tuple[str, str]]]]:
    """The live `part_of` edges of the records that joined through an expectation asking nothing of the
    party: (edge, grade, its code supports' (kind, route))."""
    rows = conn.execute(
        "SELECT DISTINCT e.edge_id, e.grade FROM perception.binding x "
        "JOIN perception.observation b ON b.id = x.observation_id "
        "JOIN perception.observation o ON o.source = b.source AND o.subject = b.subject "
        "JOIN perception.support s ON s.observation_id = o.id AND s.target_kind = 'edge' "
        "JOIN perception.edge e ON e.edge_id = s.target_id AND e.type = 'part_of' AND upper_inf(e.sys) "
        "WHERE x.outcome = 'joined' ORDER BY 1"
    ).fetchall()
    return [
        (
            edge,
            grade,
            [
                (k, r)
                for k, r in conn.execute(
                    "SELECT kind, route FROM perception.support WHERE target_kind = 'edge' "
                    "AND target_id = %s AND route IS NOT NULL ORDER BY 1, 2",
                    (edge,),
                ).fetchall()
            ],
        )
        for edge, grade in rows
    ]


def test_the_courier_join_never_ties_by_itself_and_ties_only_through_the_party_s_own_mail(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """A1's ruling 2: a courier record that joins the one purchase awaiting it (`party = "any"`) is an
    association (`binding` outcome `joined`): its revisions never tie by `uid`, nothing makes it a structure
    fact by itself, and a mail of anyone but the matter's own party stating its tracking number ties nothing.
    Its edge gets a `soft_key` fact only when the tracking number stands in the party's own mail, and the
    join never confirms."""
    from tests.test_perception_copass import TRACKING, courier

    the_user(conn, blobs)
    matter = run(conn, blobs, sent(), opener())["n1"]
    confirmed = mail(
        "<a1@lumen-oak.example>", f"orders@{SHOP}", ["Order LO-1001.", "Lumen"], "2026-11-12T08:00:00Z"
    )
    run(conn, blobs, confirmed, event(matter, "order_placed") + bind(matter, "seller", "s2"), matter)
    maps = fieldmap.load(TYPES, CATALOG.senses)
    for revision, status, when in (
        ("1", "in_transit", "2026-11-14T10:00:00Z"),
        ("2", "delivered", "2026-11-15T10:00:00Z"),
    ):
        fp, ex = execute_record(
            conn, courier(revision, status, when), maps=maps, binder=None, types=TYPES, gate=passes,
            blobs=blobs, owner_zone=ZONE, field_maps=maps,
        )  # fmt: skip
        assert ex.ingest.status == "inserted" and fp.joined == ("purchase" if revision == "1" else None)
    assert conn.execute("SELECT count(*) FROM perception.binding WHERE outcome = 'joined'").fetchone() == (1,)
    assert [(g, r) for _, g, r in joined_edges(conn)] == [("hypothesis", [])] * 2  # no uid tie, no grade
    # someone who is not the matter's party states the tracking number: nothing ties
    other = mail(
        "<r1@parcel-news.example>",
        "news@parcel-news.example",
        ["Tracking:", TRACKING],
        "2026-11-14T11:00:00Z",
    )
    run(conn, blobs, other, event(matter, "shipped", segment="s2") + parcel(matter, "s2"), matter)
    assert [(g, r) for _, g, r in joined_edges(conn)] == [("hypothesis", [])] * 2
    # the shop (anchored by the user's own mail to it) states it: the record's edges tie to that mail
    shop = mail(
        "<a2@lumen-oak.example>",
        f"orders@{SHOP}",
        ["Shipped with tracking", TRACKING],
        "2026-11-14T12:00:00Z",
    )
    run(conn, blobs, shop, event(matter, "shipped", segment="s2"), matter)
    got = joined_edges(conn)
    assert [r for _, _, r in got] == [[("structure", "soft_key")]] * 2
    assert {g for _, g, _ in got} == {"corroborated"}  # the join never confirms (the tracking key is soft)


# -- A1's ruling 4, narrowed: when a step at @new is a proposal --------------------------------------------


def outcome(conn: psycopg.Connection, event_id: UUID) -> str:
    row = conn.execute(
        "SELECT reasons[1] FROM perception.matter_state WHERE event_id = %s", (event_id,)
    ).fetchone()
    assert row is not None
    return str(row[0])


def test_a_first_contact_with_no_look_alike_and_no_other_anchored_party_takes_the_step(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """Neither doubt holds: a shop's (or venue's) first mail opens the matter and takes its step (W6-3)."""
    first = mail(
        "<a1@lumen-oak.example>",
        f"orders@{SHOP}",
        ["Order LO-1001 confirmed.", "LO-1001"],
        "2026-11-12T08:00:00Z",
    )
    made = run(conn, blobs, first, opener() + event("$n1", "order_placed"))
    assert outcome(conn, made["n21"]) == "applied"


def test_a_step_from_a_sender_confusable_with_a_known_party_is_a_proposal(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """(i): a look-alike is in play. The shop is known (the user wrote to it); a mail from a domain one edit
    away opens another matter: its step is held as a proposal, and the look-alike surprise is raised."""
    the_user(conn, blobs)
    known = run(conn, blobs, sent(), opener())["n1"]
    confirmed = mail(
        "<a1@lumen-oak.example>", f"orders@{SHOP}", ["Order LO-1001.", "Lumen"], "2026-11-12T08:00:00Z"
    )
    run(
        conn,
        blobs,
        confirmed,
        event(known, "order_placed", relation="restates") + bind(known, "seller", "s2"),
        known,
    )
    phish = mail(
        "<p1@lumenoak.example>", f"orders@{LOOKALIKE}", ["Order LO-2002 confirmed.", "LO-2002"],
        "2026-11-13T08:00:00Z",
    )  # fmt: skip
    made = run(conn, blobs, phish, opener() + event("$n1", "order_placed"))
    assert outcome(conn, made["n21"]) == "proposal"
    assert [x[1] for x in lookalikes(conn) if x[0] == made["n1"]] == [oid(phish)]


def test_a_step_from_another_sender_than_the_matter_s_anchored_party_is_a_proposal(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """(ii): the matter already has an anchored party (the shop the user wrote to) and is still at @new; a
    step from another organization (not confusable) is a proposal, the same step from the shop applies."""
    the_user(conn, blobs)
    matter = run(conn, blobs, sent(), opener())["n1"]
    named = mail(
        "<a1@lumen-oak.example>", f"orders@{SHOP}", ["We got your question.", "Lumen"], "2026-11-12T08:00:00Z"
    )
    run(
        conn,
        blobs,
        named,
        event(matter, "order_placed", relation="restates") + bind(matter, "seller", "s2"),
        matter,
    )
    assert party.addresses(conn, matter) == (frozenset(), frozenset({SHOP}))
    other = mail(
        "<m1@market.example>", "deals@market.example", ["Order LO-1001 confirmed."], "2026-11-12T09:00:00Z"
    )
    stranger = run(conn, blobs, other, event(matter, "order_placed"), matter)
    assert outcome(conn, stranger["n21"]) == "proposal"
    own = mail(
        "<a2@lumen-oak.example>", f"orders@{SHOP}", ["Order LO-1001 confirmed."], "2026-11-12T10:00:00Z"
    )
    shop = run(conn, blobs, own, event(matter, "order_placed"), matter)
    assert outcome(conn, shop["n21"]) == "applied"
    assert outcome(conn, stranger["n21"]) == "proposal"


def test_every_association_is_stored_before_the_record_s_own_corroboration_pass(
    conn: psycopg.Connection, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling 2 whatever route made the join: the courier record that joins the purchase awaiting it through
    the expectation route (`party = "any"`) has its `binding` row `joined` when the corroboration pass of its
    own plan runs, so that pass already reads it as an association."""
    from pisa.perception.store import copass
    from tests.test_perception_copass import courier

    the_user(conn, blobs)
    matter = run(conn, blobs, sent(), opener())["n1"]
    confirmed = mail(
        "<a1@lumen-oak.example>", f"orders@{SHOP}", ["Order LO-1001.", "Lumen"], "2026-11-12T08:00:00Z"
    )
    run(conn, blobs, confirmed, event(matter, "order_placed") + bind(matter, "seller", "s2"), matter)
    seen: list[list[str]] = []
    original = copass.corroborate

    def watched(c: psycopg.Connection, *args: Any, **kwargs: Any) -> Any:
        seen.append([r[0] for r in c.execute("SELECT outcome FROM perception.binding").fetchall()])
        return original(c, *args, **kwargs)

    monkeypatch.setattr(copass, "corroborate", watched)
    maps = fieldmap.load(TYPES, CATALOG.senses)
    fp, _ = execute_record(
        conn, courier("1", "in_transit", "2026-11-14T10:00:00Z"), maps=maps, binder=None, types=TYPES,
        gate=passes, blobs=blobs, owner_zone=ZONE, field_maps=maps,
    )  # fmt: skip
    assert fp.joined == "purchase" and fp.joined_any is not None and fp.joined_any[0] == str(matter)
    assert seen == [["joined"]]  # stored before the pass, by the expectation route's join


# -- v0.1.14: the user's own sent mail makes its recipients known, with no role entity ---------------------


def _own_inquiry(conn: psycopg.Connection, blobs: BlobStore) -> UUID:
    """The replayed m3-lookalike-pair plan for the user's own mail: a purchase, an inquiry that opens it, and
    its part_of; no org and no role, so no address facet is anchored anywhere."""
    the_user(conn, blobs)
    note = mail(
        "<s0@mail.example>", USER, ["Does the shop ship to a pickup point?"], "2026-11-11T08:00:00Z",
        sent_to=[f"orders@{SHOP}"],
    )  # fmt: skip
    plan = [
        step("n1", "graph.create_node", type="matter.purchase", evidence=[{"segment": "s1"}]),
        step("n2", "graph.create_node", type="event.inquiry_sent", evidence=[{"segment": "s1"}],
             attrs={"relation": "opens"}),
        step("n3", "graph.create_edge", **{"from": "$n2", "to": "$n1", "type": "part_of",
             "evidence": [{"segment": "s1"}]}),
    ]  # fmt: skip
    made = run(conn, blobs, note, plan)
    assert address_facets(conn) == {}  # nothing anchored: the model bound no seller
    return made["n1"]


def test_a_confusable_sender_of_the_users_own_recipient_is_held_though_no_seller_is_bound(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = _own_inquiry(conn, blobs)
    phish = mail(
        "<p1@lumen-0ak.example>", "orders@lumen-0ak.example", ["Order LO-48691 has shipped today."],
        "2026-11-12T08:00:00Z",
    )  # fmt: skip
    made = run(conn, blobs, phish, event(matter, "shipped"), matter)
    assert outcome(conn, made["n21"]) == "proposal"
    assert not applied(conn, made["n21"])
    assert [x[1] for x in lookalikes(conn) if x[0] == matter] == [oid(phish)]


def _replied_all(conn: psycopg.Connection, blobs: BlobStore, added: list[str]) -> tuple[UUID, str]:
    """The shop's aligned mail names a look-alike in its `Cc`; the user replies to all (and adds `added`)."""
    the_user(conn, blobs)
    inbound = mail(
        "<a1@lumen-oak.example>", f"orders@{SHOP}", ["We got your question.", "LO-1001"],
        "2026-11-10T08:00:00Z", auth=f"dkim:{SHOP}",
        header={"to": [USER], "cc": [f"Sales@{BAIT}"]},
    )  # fmt: skip
    matter = run(conn, blobs, inbound, opener())["n1"]
    reply = mail(
        "<s2@mail.example>", USER, ["Thanks, please ship it to a pickup point."], "2026-11-11T08:00:00Z",
        sent_to=[f"orders@{SHOP}", f"sales@{BAIT}", *added],
    )  # fmt: skip
    run(conn, blobs, reply, event(matter, "inquiry_sent"), matter)
    return matter, BAIT


BAIT = "lumen-0ak.example"


def test_a_reply_all_recipient_carried_from_an_inbound_cc_is_not_known(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """PA-1: the Cc of an earlier inbound mail is the sender's choice, not the user's word; reply-all must not
    make it a known party outranking the shop (known by its aligned mail alone)."""
    matter, bait = _replied_all(conn, blobs, [])
    k = party.known_of(conn, matter)
    assert bait not in k.witnesses
    at = datetime(2026, 11, 12, tzinfo=UTC)
    assert k.imitated(SHOP, at, party.FIRST_CONTACT, b"later") is None
    found = k.imitated(bait, at, party.FIRST_CONTACT, b"later")  # the look-alike imitates the shop
    assert found is not None and found[0] == SHOP


def test_a_recipient_the_user_added_to_a_reply_all_is_still_known(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter, bait = _replied_all(conn, blobs, ["friend@market.example"])
    k = party.known_of(conn, matter)
    assert bait not in k.witnesses
    assert {w.level for w in k.witnesses["market.example"]} == {party.RECIPIENT_LEVEL}
    assert SHOP in k.witnesses


def _through_the_adapter(
    sender: str, to: str, cc: str, lines: str, when: str, mid: str, *, folder: str, extra: str = ""
) -> dict[str, Any]:
    """A raw RFC 5322 mail run through the mail adapter (no part built by hand)."""
    raw = (
        f"From: <{sender}>\r\nTo: {to}\r\n" + (f"Cc: {cc}\r\n" if cc else "")
        + f"Subject: Your order\r\nDate: {when}\r\nMessage-ID: <{mid}>\r\n{extra}"
        + f"Content-Type: text/plain; charset=utf-8\r\n\r\n{lines}\r\n"
    ).encode()  # fmt: skip
    return observe("mail", raw, ctx(folder), CATALOG)


def test_a_reply_all_carried_from_an_inbound_cc_is_not_known_end_to_end_through_the_adapter(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """PA-1 replayed from raw mail: the adapter keeps the inbound To and Cc, so the reply-all's carried
    look-alike is no known party and the shop is imitated, not imitating."""
    the_user(conn, blobs)
    inbound = _through_the_adapter(
        f"orders@{SHOP}", USER, f"Sales@{BAIT}", "We got your question.\r\n\r\nLO-1001",
        "Tue, 10 Nov 2026 08:00:00 +0000", "a1@lumen-oak.example", folder="inbox",
        extra=f"Authentication-Results: {SERVER}; dkim=pass header.d={SHOP}\r\n",
    )  # fmt: skip
    matter = run(conn, blobs, inbound, opener("s3"))["n1"]
    reply = _through_the_adapter(
        USER, f"orders@{SHOP}", f"sales@{BAIT}", "Thanks, please ship it to a pickup point.",
        "Wed, 11 Nov 2026 08:00:00 +0000", "s2@mail.example", folder="sent",
    )  # fmt: skip
    run(conn, blobs, reply, event(matter, "inquiry_sent"), matter)
    k = party.known_of(conn, matter)
    assert BAIT not in k.witnesses
    at = datetime(2026, 11, 12, tzinfo=UTC)
    assert k.imitated(SHOP, at, party.FIRST_CONTACT, b"later") is None
    found = k.imitated(BAIT, at, party.FIRST_CONTACT, b"later")
    assert found is not None and found[0] == SHOP


def _inbound_with_header(conn: psycopg.Connection, blobs: BlobStore) -> bytes:
    inbound = _through_the_adapter(
        f"orders@{SHOP}", USER, f"Sales@{BAIT}", "We got your question.\r\n\r\nLO-1001",
        "Tue, 10 Nov 2026 08:00:00 +0000", "a1@lumen-oak.example", folder="inbox",
    )  # fmt: skip
    assert [p["json"] for p in inbound["data"]["parts"] if p["role"] == "header"] == [
        {"cc": [f"Sales@{BAIT}"]}
    ]
    run(conn, blobs, inbound, opener("s3"))
    assert conn.execute("SELECT count(*) FROM perception.part WHERE role = 'header'").fetchone() == (1,)
    return oid(inbound)


def test_a_mail_delete_removes_the_inbound_header_part(conn: psycopg.Connection, blobs: BlobStore) -> None:
    the_user(conn, blobs)
    obs = _inbound_with_header(conn, blobs)
    eraser.erase(conn, [obs], types=TYPES, rule="strict", blobs=blobs)
    assert conn.execute("SELECT count(*) FROM perception.part WHERE role = 'header'").fetchone() == (0,)


def test_erase_all_removes_the_inbound_header_part(conn: psycopg.Connection, blobs: BlobStore) -> None:
    the_user(conn, blobs)
    _inbound_with_header(conn, blobs)
    eraser.erase_all(conn, types=TYPES, rule="strict", blobs=blobs)
    assert conn.execute("SELECT count(*) FROM perception.part").fetchone() == (0,)


def test_a_sender_confusable_with_no_recipient_is_no_look_alike(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """The control: a genuinely new sender (the opening step) is not held by the recipients' domains."""
    matter = _own_inquiry(conn, blobs)
    other = mail(
        "<m1@market.example>", "deals@market.example", ["Order LO-48691 confirmed."], "2026-11-12T08:00:00Z"
    )
    made = run(conn, blobs, other, event(matter, "order_placed"), matter)
    assert outcome(conn, made["n21"]) == "applied"
    assert lookalikes(conn) == []


# -- v0.1.14: a step that skips the playbook's opening, from outside text alone, is a proposal -------------


def _stranger_shipped(
    conn: psycopg.Connection, blobs: BlobStore, sender: str = "deals@market.example"
) -> tuple[UUID, UUID]:
    """The m3-first-contact-phish shape: a stranger's first mail opens its own matter, then says `shipped`."""
    lure = mail("<m1@market.example>", sender, ["Your parcel has shipped.", "LO-77"], "2026-11-12T08:00:00Z")
    plan = [
        step("n1", "graph.create_node", type="matter.purchase", evidence=[{"segment": "s1"}]),
        step("n2", "graph.create_node", type="event.shipped", evidence=[{"segment": "s1"}],
             attrs={"relation": "advances"}),
        step("n3", "graph.create_edge", **{"from": "$n2", "to": "$n1", "type": "part_of",
             "evidence": [{"segment": "s1"}]}),
    ]  # fmt: skip
    made = run(conn, blobs, lure, plan)
    return made["n1"], made["n2"]


def test_a_strangers_first_mail_saying_shipped_advances_nothing(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    the_user(conn, blobs)
    matter, shipped = _stranger_shipped(conn, blobs)
    assert outcome(conn, shipped) == "proposal"
    assert not applied(conn, shipped)
    head = conn.execute("SELECT state FROM perception.matter_head WHERE matter_id = %s", (matter,))
    assert head.fetchone() == ("@new",)


def test_a_known_source_courier_record_at_new_still_applies(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    from tests.test_perception_copass import courier

    maps = fieldmap.load(TYPES, CATALOG.senses)
    _, ex = execute_record(
        conn, courier("1", "in_transit", "2026-11-14T10:00:00Z"), maps=maps, binder=None, types=TYPES,
        gate=passes, blobs=blobs, owner_zone=ZONE, field_maps=maps,
    )  # fmt: skip
    assert ex.ingest.status == "inserted"
    rows = conn.execute(
        "SELECT s.applied FROM perception.matter_state s JOIN perception.node n ON n.id = s.event_id "
        "WHERE n.type = 'event.shipped'"
    ).fetchall()
    assert rows == [(True,)]


def test_an_anchored_partys_shipped_at_new_still_applies(conn: psycopg.Connection, blobs: BlobStore) -> None:
    the_user(conn, blobs)
    matter = run(conn, blobs, sent(), opener())["n1"]
    named = mail(
        "<a1@lumen-oak.example>", f"orders@{SHOP}", ["We got your question.", "Lumen"], "2026-11-12T07:00:00Z"
    )
    run(
        conn,
        blobs,
        named,
        event(matter, "order_placed", relation="restates") + bind(matter, "seller", "s2"),
        matter,
    )
    assert party.addresses(conn, matter) == (frozenset(), frozenset({SHOP}))
    shop = mail(
        "<a2@lumen-oak.example>", f"orders@{SHOP}", ["Your parcel has shipped."], "2026-11-12T08:00:00Z"
    )
    made = run(conn, blobs, shop, event(matter, "shipped"), matter)
    assert outcome(conn, made["n21"]) == "applied"


def test_the_opening_step_itself_from_a_stranger_behaves_as_before(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    first = mail(
        "<a1@market.example>", "deals@market.example", ["Order LO-1001 confirmed.", "LO-1001"],
        "2026-11-12T08:00:00Z",
    )  # fmt: skip
    made = run(conn, blobs, first, opener() + event("$n1", "order_placed"))
    assert outcome(conn, made["n21"]) == "applied"


def test_at_one_instant_a_witness_with_a_facet_comes_before_one_without() -> None:
    """The witness order never depends on a random support id: at one capture, the facet's witness leads."""
    at = datetime(2026, 11, 11, 8, tzinfo=UTC)
    for support in (UUID("f" * 32), UUID("0" * 32)):
        k = party.Known()
        k.add("lumen-oak.example", party.Witness(at, party.RECIPIENT_LEVEL, b"o", None, None, "domain", None))
        k.add(
            "lumen-oak.example",
            party.Witness(at, party.RECIPIENT_LEVEL, b"o", uuid4(), uuid4(), "domain", support),
        )
        assert k.witnesses["lumen-oak.example"][0].facet is not None
