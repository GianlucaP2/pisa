"""A1's ruling (b) (`pisa.perception.store.copass`, route `party_key`): the same soft key of a matter stated
whole in two independent mails, both from the matter's own party or carrier by structure (the sender's
authenticated domain, else its address, against a role entity's `email` or `domain` facet), gives each
`part_of` edge a code `structure` support that corroborates and never confirms. A look-alike sender is an
unknown author and ends no fact. Also the mail adapter's `Authentication-Results` (RFC 8601) as structure.

Since W6-3 a party's address is read from its **anchored** facets only (`store.party`): the shop's and the
carrier's domains anchor here by two mails each that the user's server authenticated with an aligned pass;
`test_perception_party_address.py` holds the sources, the alignment rule and the planted faults."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import UUID

import psycopg
import pytest
from psycopg import sql

from pisa.catalog import load
from pisa.perception.adapters import observe
from pisa.perception.store import party
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.gate import Verdict
from pisa.perception.store.migrate import migrate
from pisa.perception.tools import fieldmap
from pisa.perception.tools.executor import execute
from pisa.perception.tools.prompt import Card
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET, envelope, seg, span

CATALOG = load()
TYPES = CATALOG.graph
SHOP, CARRIER, LOOKALIKE = "lumen-oak.example", "pacco-rapido.example", "lumenoak.example"


# -- pure ------------------------------------------------------------------------------------------------


def ids(address: str) -> list[dict[str, str]]:
    return [{"scheme": "mailto", "value": address}, {"scheme": "domain", "value": address.rpartition("@")[2]}]


def test_a_sender_is_a_party_by_its_address_or_domain_never_by_a_look_alike() -> None:
    domains = frozenset({SHOP, CARRIER})
    assert party.from_party(ids("orders@lumen-oak.example"), None, frozenset(), domains)
    assert party.from_party(ids("news@mail.lumen-oak.example"), None, frozenset(), domains)  # a subdomain
    assert not party.from_party(ids("orders@lumenoak.example"), None, frozenset(), domains)
    assert not party.from_party(ids("orders@lumen-oak.example.net"), None, frozenset(), domains)
    assert party.from_party(ids("anna@mail.example"), None, frozenset({"anna@mail.example"}), frozenset())


def test_an_authenticated_domain_decides_when_the_server_gave_one() -> None:
    domains = frozenset({SHOP})
    forged = ids("orders@lumen-oak.example")  # the From says the shop
    # a pass for another domain than the From's: the adapter writes `unaligned`, and it is nobody's
    assert not party.from_party(forged, "unaligned", frozenset(), domains)
    assert not party.from_party(forged, f"dkim:{LOOKALIKE}", frozenset(), domains)
    # a pass for the shop does not make a look-alike From the shop's (W6-3: only an aligned pass counts)
    assert not party.from_party(ids("orders@lumenoak.example"), f"spf:{SHOP}", frozenset(), domains)
    assert party.from_party(forged, f"dkim:{SHOP} spf:{SHOP}", frozenset(), domains)
    assert party.proof(f"dkim:{SHOP} spf:{SHOP} other:x") == (frozenset({SHOP}), False)


def _raw(extra: str) -> bytes:
    return (
        "From: Lumen & Oak <orders@lumen-oak.example>\r\nTo: Luca <luca@mail.example>\r\n"
        "Subject: Your order\r\nDate: Thu, 12 Nov 2026 08:14:09 +0000\r\n"
        "Message-ID: <a1@lumen-oak.example>\r\n"
        f"{extra}Content-Type: text/plain; charset=utf-8\r\n\r\nYour order LO-1001 is confirmed.\r\n"
    ).encode()


def test_the_mail_adapter_keeps_the_receiving_server_s_passing_results_only() -> None:
    header = (
        "Authentication-Results: mx.mail.example; dkim=pass (good) header.d=lumen-oak.example;\r\n"
        " spf=pass smtp.mailfrom=bounce@lumen-oak.example; dmarc=pass header.from=lumen-oak.example\r\n"
        "Authentication-Results: forged.example; dkim=pass header.d=lumenoak.example\r\n"
    )
    context = {"account": "acct-1", "owner_addresses": ["luca@mail.example"], "folder": "inbox"}
    trusted = observe("mail", _raw(header), {**context, "auth_servers": ["mx.mail.example"]}, CATALOG)
    assert trusted["data"]["trust"] == {"proof": "none", "proof_ref": f"dkim:{SHOP} spf:{SHOP}"}
    unread = observe("mail", _raw(header), context, CATALOG)  # no server named: nothing is read
    assert unread["data"]["trust"] == {"proof": "none"}
    failed = header.replace("dkim=pass (good)", "dkim=fail").replace("spf=pass", "spf=softfail")
    none = observe("mail", _raw(failed), {**context, "auth_servers": ["mx.mail.example"]}, CATALOG)
    # the server's header was read and holds no aligned pass (W6-3): said, so no address stands for it
    assert none["data"]["trust"] == {"proof": "none", "proof_ref": "unaligned"}


# -- the store -------------------------------------------------------------------------------------------


def passes(_obs: Any) -> Verdict:
    return Verdict(True, (), {}, ())


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_partykey"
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


def mail(
    subject: str, sender: str, role: str, lines: list[str], when: str, auth: str | None = None
) -> dict[str, Any]:
    """A mail; `auth`: the `proof_ref` the adapter would write (`dkim:<d>`: an aligned pass)."""
    body = "\n".join(lines)
    return envelope(
        "pisa:mail/acct-1",
        "pisa.obs.mail.message",
        subject,
        when,
        {
            "sense": "mail",
            "channel": "imap_owned",
            "account_class": "personal",
            "ref": {"revision": ""},
            "times": {"valid": {"start": when}, "captured": when, "clock": {"basis": "header"}},
            "actor": {"role": role, "ids": ids(sender)},
            "trust": {"proof": "none", **({"proof_ref": auth} if auth else {})},
            "parts": [{"id": "p1", "role": "body", "fidelity": "source", "lang": "en", "text": body}],
            "segments": [
                seg(i, "p1", "sentence", span(body, line), role, "new", True)
                for i, line in enumerate(lines, 1)
            ],
            "privacy": {"people": "none_possible", "cloud": "allowed"},
            "retention": {"class": "text_30d"},
            "adapter": {"name": "test.mail", "version": 1},
        },
    )


def step(ref: str, tool: str, **arguments: Any) -> dict[str, Any]:
    return {"ref": ref, "tool": tool, "arguments": {**arguments, "reason": "test"}}


def run(
    conn: psycopg.Connection,
    blobs: BlobStore,
    obs: dict[str, Any],
    plan: list[dict[str, Any]],
    cards: list[Card] | None = None,
) -> dict[str, UUID]:
    ex = execute(
        conn, obs, plan, types=TYPES, gate=passes, blobs=blobs, owner_zone="Europe/Rome", cards=cards or [],
        actor="model", field_maps=fieldmap.load(TYPES, CATALOG.senses),
    )  # fmt: skip
    assert ex.ingest.status == "inserted", ex.ingest
    assert not ex.refusals, ex.refusals
    return dict(ex.made)


def joins(matter: UUID, event: str, segment: str, org: str, label: str) -> list[dict[str, Any]]:
    """An event of the matter, and the org the mail names (its domain line) bound in role `label`."""
    return [
        step("n1", "graph.create_node", type=f"event.{event}", evidence=[{"segment": segment}],
             attrs={"relation": "advances"}),
        step("n2", "graph.create_edge", **{"from": "$n1", "to": str(matter), "type": "part_of",
             "evidence": [{"segment": segment}]}),
        step("n3", "graph.create_node", type="org", evidence=[{"segment": org}],
             facets=[{"name": "domain", "value": {"segment": org, "slot": "key"}}]),
        step("n4", "graph.create_edge", **{"from": str(matter), "to": "$n3", "type": "role", "label": label,
             "evidence": [{"segment": org}]}),
    ]  # fmt: skip


def party_routes(conn: psycopg.Connection, event: UUID) -> list[tuple[str, str]]:
    return conn.execute(
        "SELECT s.kind, e.grade FROM perception.edge e JOIN perception.support s ON s.target_kind = 'edge' "
        "AND s.target_id = e.edge_id WHERE e.from_id = %s AND e.type = 'part_of' AND upper_inf(e.sys) "
        "AND s.route = 'party_key' ORDER BY 1",
        (event,),
    ).fetchall()


def test_the_shop_and_the_carrier_stating_the_order_number_corroborate_and_a_look_alike_does_not(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    shop = mail("<a1@lumen-oak.example>", f"orders@{SHOP}", "counterpart",
                ["Your order LO-1001 is confirmed.", "LO-1001", SHOP], "2026-11-12T08:00:00Z",
                f"dkim:{SHOP}")  # fmt: skip
    made = run(conn, blobs, shop, [
        step("n1", "graph.create_node", type="matter.purchase", evidence=[{"segment": "s1", "slot": "kind"}]),
        step("n2", "graph.create_node", type="order", evidence=[{"segment": "s2"}],
             facets=[{"name": "order_number", "value": {"segment": "s2", "slot": "key"}}]),
        step("n3", "graph.create_edge", **{"from": "$n1", "to": "$n2", "type": "role", "label": "order",
             "evidence": [{"segment": "s2"}]}),
    ])  # fmt: skip
    matter = made["n1"]
    cards = [Card(str(matter), "matter.purchase")]
    shop_event = run(
        conn, blobs,
        mail("<a2@lumen-oak.example>", f"orders@{SHOP}", "counterpart",
             ["We have packed order LO-1001.", SHOP], "2026-11-13T08:00:00Z", f"dkim:{SHOP}"),
        joins(matter, "order_placed", "s1", "s2", "seller"), cards,
    )["n1"]  # fmt: skip
    spoof_event = run(
        conn, blobs,
        mail("<a3@lumenoak.example>", f"orders@{LOOKALIKE}", "counterpart",
             ["Your order LO-1001 has shipped.", LOOKALIKE], "2026-11-13T12:00:00Z", f"dkim:{LOOKALIKE}"),
        joins(matter, "shipped", "s1", "s2", "seller")[:2], cards,
    )["n1"]  # fmt: skip
    carrier_event = run(
        conn, blobs,
        mail("<a4@pacco-rapido.example>", f"tracking@{CARRIER}", "third_party",
             ["Parcel for order LO-1001 has shipped.", CARRIER], "2026-11-14T08:00:00Z", f"spf:{CARRIER}"),
        joins(matter, "shipped", "s1", "s2", "carrier"), cards,
    )["n1"]  # fmt: skip
    # the carrier's second authenticated mail anchors its domain (one first contact is only soft)
    run(
        conn, blobs,
        mail("<a5@pacco-rapido.example>", f"tracking@{CARRIER}", "third_party",
             ["Your parcel is on its way.", CARRIER], "2026-11-14T09:00:00Z", f"dkim:{CARRIER}"),
        joins(matter, "shipped", "s1", "s2", "carrier")[:2], cards,
    )  # fmt: skip
    # the shop's and the carrier's mails: two parties' independent statements of the order number
    assert party_routes(conn, shop_event) == [("structure", "corroborated")]
    assert party_routes(conn, carrier_event) == [("structure", "corroborated")]
    # never a confirmation on this route; the look-alike sender is nobody's and ends no fact
    assert not conn.execute(
        "SELECT 1 FROM perception.support WHERE route = 'party_key' AND kind = 'key_match'"
    ).fetchone()
    assert party_routes(conn, spoof_event) == []
    # it moves no state at all: a hypothesis past @new, outside text alone
    reasons = dict(
        conn.execute(
            "SELECT event_id, reasons[1] FROM perception.matter_state WHERE matter_id = %s", (matter,)
        ).fetchall()
    )
    assert reasons[spoof_event] in ("hypothesis", "again")
