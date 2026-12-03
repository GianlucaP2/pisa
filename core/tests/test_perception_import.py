"""The importer of people, places, organisations and the user's own identity (perception spec 7, M4's T4.5):
the vCard 4.0 adapter, the importer's code-made plan, the user's confirmed addresses, and what they change:
the proof `account_sent` holds only for them, so mail authorship and V8 follow the imported identity, and
identity keys meet them (V7). Synthetic data only, `example` hosts."""

from collections.abc import Iterator
from email import policy
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import UUID

import psycopg
import pytest
from psycopg import sql

from pisa.catalog import load
from pisa.perception.adapters import observe
from pisa.perception.adapters.contacts import parse, split
from pisa.perception.observation import validate
from pisa.perception.store import identity
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.gate import Verdict
from pisa.perception.store.migrate import migrate
from pisa.perception.tools.executor import execute
from pisa.perception.tools.importer import FACETS_MAX, import_card, plan_for
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET

CATALOG = load()
TYPES = CATALOG.graph
ZONE = "Europe/Rome"
USER = "luca@mail.example"
SHOP = "orders@shop.example"
FRIEND = "marta@mail.example"


def card(*lines: str, uid: str = "urn:uuid:00000000-0000-4000-8000-000000000001") -> bytes:
    body = ["BEGIN:VCARD", "VERSION:4.0", f"UID:{uid}", *lines, "REV:20261101T120000Z", "END:VCARD"]
    return ("\r\n".join(body) + "\r\n").encode()


def ctx(own: bool = False, **more: Any) -> dict[str, Any]:
    return {"book": "book-1", "device": "iphone-1", "op_id": "op-1", "own": own, **more}


def user_card() -> bytes:
    return card("FN:Luca Example", f"EMAIL;TYPE=home:{USER}", "TEL;VALUE=uri:tel:+39-06-0000-0100")


def friend_card() -> bytes:
    return card("FN:Marta", f"EMAIL:{FRIEND}", uid="urn:uuid:00000000-0000-4000-8000-000000000002")


# -- the adapter: vCard 4.0 (RFC 6350) to a JSContact card -------------------------------------------------


def test_a_card_is_unfolded_unescaped_and_only_the_read_properties_are_kept() -> None:
    raw = (
        "BEGIN:VCARD\r\nVERSION:4.0\r\nUID:urn:uuid:00000000-0000-4000-8000-00000000000a\r\n"
        'item1.FN:Anna\r\n  Example\r\nEMAIL;TYPE="work,pref":anna@work.example\r\n'
        'ADR;LABEL="Via Example 9^n00100 Roma":;;Via Example 9;Roma;;00100;\r\n'
        "ADR:;;Corso Example 3\\, int. 2;Torino;;10100;Italia\r\nORG:Example\\; Sons;Shop\r\n"
        "PHOTO:data:image/png;base64,iVBORw0KGgo=\r\nSOUND:data:audio/ogg;base64,T2dnUw==\r\n"
        "BDAY:19900101\r\nNOTE:call\\nafter 6\r\nX-SOMETHING:x\r\nKIND:individual\r\n"
        "REV:2026-11-01T12:00:00Z\r\n"
        "END:VCARD\r\n"
    )
    got = parse(raw)
    assert got == {
        "@type": "Card",
        "version": "1.0",
        "uid": "urn:uuid:00000000-0000-4000-8000-00000000000a",
        "kind": "individual",
        "name": {"full": "Anna Example"},
        "emails": {"e1": {"address": "anna@work.example"}},
        "addresses": {
            "a1": {"full": "Via Example 9\n00100 Roma"},
            "a2": {"full": "Corso Example 3, int. 2, Torino, 10100, Italia"},
        },
        "organizations": {"o1": {"name": "Example; Sons"}},
        "updated": "2026-11-01T12:00:00Z",
    }
    flat = repr(got)
    assert "iVBOR" not in flat and "T2dn" not in flat and "1990" not in flat and "after 6" not in flat


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("BEGIN:VCARD\r\nVERSION:3.0\r\nUID:x\r\nFN:A\r\nEND:VCARD\r\n", "card_version_unsupported"),
        ("BEGIN:VCARD\r\nVERSION:4.0\r\nFN:A\r\nEND:VCARD\r\n", "card_uid_missing"),
        ("BEGIN:VCARD\r\nFN:A\r\nVERSION:4.0\r\nUID:x\r\nEND:VCARD\r\n", "card_invalid"),
        ("BEGIN:VCARD\r\nVERSION:4.0\r\nUID:x\r\nno colon here\r\nEND:VCARD\r\n", "card_invalid"),
        ("BEGIN:VCARD\r\nVERSION:4.0\r\nUID:x\r\nREV:yesterday\r\nEND:VCARD\r\n", "card_time_invalid"),
    ],
)
def test_a_bad_card_is_refused_with_a_code(raw: str, code: str) -> None:
    with pytest.raises(ValueError, match=f"^{code}$"):
        observe("contacts", raw.encode(), ctx(), CATALOG)


def test_a_card_with_no_rev_needs_the_export_time() -> None:
    raw = b"BEGIN:VCARD\r\nVERSION:4.0\r\nUID:x\r\nFN:A\r\nEND:VCARD\r\n"
    with pytest.raises(ValueError, match=r"^card_time_missing$"):
        observe("contacts", raw, ctx(), CATALOG)
    obs = observe("contacts", raw, ctx(exported="2026-11-02T08:00:00Z"), CATALOG)
    assert obs["time"] == "2026-11-02T08:00:00Z" and obs["data"]["ref"]["revision"] == ""


def test_split_cuts_a_file_into_its_cards() -> None:
    both = user_card() + b"\r\n" + friend_card()
    cards = split(both)
    assert len(cards) == 2
    assert [parse(c)["uid"] for c in cards] == [
        parse(user_card().decode())["uid"],
        parse(friend_card().decode())["uid"],
    ]


def test_the_observation_validates_and_names_the_users_own_card_by_its_record() -> None:
    own = observe("contacts", user_card(), ctx(own=True), CATALOG)
    other = observe("contacts", friend_card(), ctx(), CATALOG)
    assert validate(own, CATALOG) == [] and validate(other, CATALOG) == []
    assert own["type"] == "pisa.obs.contacts.self" and other["type"] == "pisa.obs.contacts.card"
    assert own["data"]["trust"] == {"proof": "device_signature", "proof_ref": "op-1"}
    assert own["data"]["parts"][0]["fidelity"] == "rendition"
    assert all(s["outside"] and s["origin"] == "structured" for s in own["data"]["segments"])
    assert {s["selector"]["value"] for s in own["data"]["segments"]} == {
        "/uid", "/name/full", "/emails/e1/address", "/phones/p1/number"
    }  # fmt: skip
    assert observe("contacts", user_card(), ctx(own=True), CATALOG)["id"] == own["id"]  # stable


# -- the plan, by code ---------------------------------------------------------------------------------------


def _tools(plan: Any) -> list[tuple[str, str]]:
    return [(s["tool"], s["arguments"]["type"]) for s in plan.plan]


def test_the_plan_by_kind() -> None:
    person = plan_for(
        observe(
            "contacts",
            card("FN:A", f"EMAIL:{FRIEND}", "ORG:Shop", "ADR:;;Via Example 1;Roma;;;"),
            ctx(),
            CATALOG,
        )
    )
    assert _tools(person) == [
        ("graph.create_node", "person"),
        ("graph.create_node", "org"),
        ("graph.create_node", "place"),
        ("graph.create_edge", "located_at"),
    ]
    assert [f["name"] for f in person.plan[0]["arguments"]["facets"]] == ["name", "email"]
    org = plan_for(observe("contacts", card("KIND:org", "FN:Shop"), ctx(), CATALOG))
    assert _tools(org) == [("graph.create_node", "org")]
    place = plan_for(
        observe("contacts", card("KIND:location", "FN:Studio", "ADR:;;Via Example 2;;;;"), ctx(), CATALOG)
    )
    assert _tools(place) == [("graph.create_node", "place")]
    group = plan_for(observe("contacts", card("KIND:group", "FN:Friends"), ctx(), CATALOG))
    assert group.plan == () and group.skipped == "group"
    many = plan_for(
        observe("contacts", card("FN:A", *(f"EMAIL:a{i}@mail.example" for i in range(12))), ctx(), CATALOG)
    )
    assert len(many.plan[0]["arguments"]["facets"]) == FACETS_MAX


# -- the store ----------------------------------------------------------------------------------------------


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_import"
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


def passes(_obs: Any) -> Verdict:
    return Verdict(True, (), {}, ())


def imp(conn: psycopg.Connection, blobs: BlobStore, raw: bytes, own: bool = False, **kw: Any) -> Any:
    obs = observe("contacts", raw, ctx(own=own), CATALOG)
    return import_card(conn, obs, types=TYPES, gate=passes, blobs=blobs, owner_zone=ZONE, **kw)


def facets(conn: psycopg.Connection, node: UUID) -> dict[str, str]:
    rows = conn.execute(
        "SELECT name, strength FROM perception.facet WHERE node_id = %s AND upper_inf(sys)", (node,)
    ).fetchall()
    return {r[0]: r[1] for r in rows}


def user(conn: psycopg.Connection) -> tuple[list[UUID], tuple[str, ...]]:
    with conn.transaction():
        return identity.user_nodes(conn), identity.user_addresses(conn)


def test_the_users_own_card_makes_the_user_node_with_hard_keys_on_the_users_word(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    got = imp(conn, blobs, user_card(), own=True)
    assert got.status == "inserted" and got.created and got.raised == 2 and got.refusals == ()
    (node,) = got.nodes
    assert facets(conn, node) == {"name": "name", "email": "key", "phone": "key"}
    assert user(conn) == ([node], (USER,))
    owner = conn.execute(
        "SELECT count(*) FROM perception.support WHERE kind = 'owner' AND added_by = 'owner'"
    ).fetchone()
    assert owner is not None and owner[0] == 3  # the node and its two keys
    again = imp(conn, blobs, user_card(), own=True)  # the same card again: nothing new
    assert again.status == "duplicate" and again.nodes == (node,) and not again.created
    assert conn.execute("SELECT count(*) FROM perception.node").fetchone() == (1,)


def test_another_card_is_never_the_user_and_its_keys_stay_soft_unless_the_user_says_all(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    (friend,) = imp(conn, blobs, friend_card()).nodes
    assert facets(conn, friend) == {"name": "name", "email": "soft"}
    assert user(conn) == ([], ())
    other = card("FN:Tom", "EMAIL:tom@mail.example", uid="urn:uuid:00000000-0000-4000-8000-000000000003")
    (tom,) = imp(conn, blobs, other, hard="all").nodes
    assert facets(conn, tom)["email"] == "key"
    assert user(conn) == ([], ())  # hard keys, but no card of the user's own


def test_an_erased_card_takes_the_identity_with_it(conn: psycopg.Connection, blobs: BlobStore) -> None:
    got = imp(conn, blobs, user_card(), own=True)
    with conn.transaction():
        conn.execute("SET LOCAL perception.erasing = on")
        conn.execute(
            "DELETE FROM perception.observation WHERE type = 'pisa.obs.contacts.self'",
        )
    assert got.nodes and user(conn) == ([], ())


# -- what the identity changes: authorship and V8 ----------------------------------------------------------


def _mail(sender: str, text: str, mid: str, to: str = SHOP) -> bytes:
    msg = EmailMessage()
    msg["From"] = f"Someone <{sender}>"
    msg["To"] = f"Other <{to}>"
    msg["Subject"] = "About the lamp"
    msg["Date"] = "Thu, 12 Nov 2026 08:14:09 +0000"
    msg["Message-ID"] = f"<{mid}@mail.example>"
    msg.set_content(text)
    return msg.as_bytes(policy=policy.SMTP)


def sent(sender: str = USER, mid: str = "s1") -> dict[str, Any]:
    raw = _mail(sender, "Can you ship the lamp to a pickup point?\n", mid)
    return observe("mail", raw, {"account": "acct-1", "owner_addresses": [sender], "folder": "sent"}, CATALOG)


def stored(conn: psycopg.Connection, obs: dict[str, Any]) -> tuple[str, list[bool]]:
    oid = bytes.fromhex(obs["id"].removeprefix("sha256:"))
    trust = conn.execute("SELECT trust FROM perception.observation WHERE id = %s", (oid,)).fetchone()
    outside = conn.execute(
        "SELECT outside FROM perception.segment WHERE observation_id = %s ORDER BY idx", (oid,)
    ).fetchall()
    assert trust is not None
    return trust[0], [r[0] for r in outside]


INQUIRY = [
    {
        "ref": "n1",
        "tool": "graph.create_node",
        "arguments": {
            "type": "event.inquiry_sent",
            "evidence": [{"segment": "s2", "slot": "kind"}],
            "attrs": {"relation": "opens"},
            "reason": "the user asks",
        },
    }
]


def run(conn: psycopg.Connection, blobs: BlobStore, obs: dict[str, Any], plan: Any = ()) -> Any:
    return execute(
        conn, obs, list(plan), types=TYPES, gate=passes, blobs=blobs, owner_zone=ZONE, actor="model"
    )


def test_without_the_users_identity_their_sent_mail_proves_nothing(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    obs = sent()
    ex = run(conn, blobs, obs, INQUIRY)
    assert stored(conn, obs) == ("outside", [True, True])
    assert [s.result.code for s in ex.steps] == ["wrong_author"]  # V8 reads the store's level


def test_with_the_users_identity_their_sent_mail_is_theirs_and_opens_what_they_say(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    imp(conn, blobs, user_card(), own=True)
    obs = sent()
    ex = run(conn, blobs, obs, INQUIRY)
    assert stored(conn, obs) == ("owner_proven", [False, False])
    assert [s.result.is_error for s in ex.steps] == [False]


def test_a_sent_mail_from_an_address_the_user_never_confirmed_proves_nothing(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    imp(conn, blobs, user_card(), own=True)
    imp(conn, blobs, friend_card(), hard="all")  # a confirmed key, but not the user's
    obs = sent(FRIEND, "s2")
    assert obs["data"]["trust"]["proof"] == "account_sent"
    ex = run(conn, blobs, obs, INQUIRY)
    assert stored(conn, obs) == ("outside", [True, True])
    assert [s.result.code for s in ex.steps] == ["wrong_author"]


def test_a_mail_stating_the_users_address_meets_the_users_hard_key_and_asks_before_any_merge(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    (me,) = imp(conn, blobs, user_card(), own=True).nodes
    raw = _mail(SHOP, f"Hello, we will write to {USER} when it ships.\n", "i1", to=USER)
    obs = observe("mail", raw, {"account": "acct-1", "owner_addresses": [USER], "folder": "inbox"}, CATALOG)
    body = next(s for s in obs["data"]["segments"] if s["part"] == "p2")
    plan = [
        {
            "ref": "n1",
            "tool": "graph.create_node",
            "arguments": {
                "type": "person",
                "evidence": [{"segment": body["id"]}],
                "facets": [{"name": "email", "value": {"segment": body["id"], "from": f"{body['id']}.1.7",
                                                         "to": f"{body['id']}.1.9"}}],
                "reason": "the user named",
            },
        }
    ]  # fmt: skip
    ex = run(conn, blobs, obs, plan)
    (step,) = ex.steps
    assert not step.result.is_error
    assert [r.code for r in step.result.refusals] == ["key_soft", "key_conflict"]
    row = conn.execute(
        "SELECT status, from_id, to_id FROM perception.edge WHERE type = 'same_as' AND upper_inf(sys)"
    ).fetchone()
    assert row is not None and row[0] == "proposed" and me in (row[1], row[2])  # a question, no merge
    assert user(conn)[0] == [me]
