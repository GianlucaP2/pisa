"""The shared mail providers (the auditor's W9 R1 ruling): a domain many people write from anchors nobody.

Gold and product read one list, `parties.toml`'s `shared_providers`. Writing to someone at a shared provider's
domain anchors that address only, never the provider's domain: the party route reads no anchored domain of the
list (`party.addresses`), so a stranger at the same provider is nobody's sender (`party.from_party`)."""

from dataclasses import replace
from uuid import UUID

import psycopg

from pisa.catalog import load
from pisa.domain.mail import FREEMAIL_DOMAINS
from pisa.perception import domains
from pisa.perception.store import party
from pisa.perception.store.blobs import BlobStore
from tests import test_perception_party_address as pa
from tests.test_perception_party_address import SHOP, TYPES, bind, event, mail, opener, run, the_user

conn = pa.conn  # the party-address tests' fixtures: a database of its own, a blob store
blobs = pa.blobs

FREE = "freemail.example"


def test_the_catalog_lists_the_shared_providers_once_for_gold_and_product() -> None:
    listed = load().graph.shared_providers
    assert {"gmail.com", "outlook.com", "icloud.com", "proton.me"} <= listed
    assert FREEMAIL_DOMAINS <= listed  # the older list of the main track is part of this one
    assert all(domains.normalize(d) == d and domains.registrable(d) == d for d in listed)


def test_a_root_of_the_catalog_directories_adds_to_the_list() -> None:
    from pisa.catalog.graph import Parties

    assert Parties(shared_providers=("freemail.example",)).shared_providers == ("freemail.example",)


def user_writes_to(conn: psycopg.Connection, blobs: BlobStore, address: str) -> UUID:
    """The user's own mail to `address`, then that address's reply naming the seller of the order: the seller
    is anchored at once (`recipient`) by the address's domain."""
    the_user(conn, blobs)
    note = mail(
        "<s1@mail.example>", "luca@mail.example", ["Can you ship order LO-1001?", "LO-1001"],
        "2026-11-11T08:00:00Z", sent_to=[address],
    )  # fmt: skip
    matter = run(conn, blobs, note, opener())["n1"]
    reply = mail("<a1@lumen-oak.example>", address, ["Order LO-1001.", "Lumen"], "2026-11-12T08:00:00Z")
    run(conn, blobs, reply, event(matter, "order_placed") + bind(matter, "seller", "s2"), matter)
    return matter


def test_writing_to_someone_at_a_shared_provider_anchors_no_domain_of_the_provider(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = user_writes_to(conn, blobs, f"anna@{FREE}")
    shared = replace(TYPES, shared_providers=frozenset({FREE}))
    assert party.addresses(conn, matter, TYPES)[1] == frozenset(
        {FREE}
    )  # without the list, the domain anchors
    assert party.addresses(conn, matter, shared)[1] == frozenset()


def test_a_shop_s_own_domain_still_anchors_with_the_list_given(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = user_writes_to(conn, blobs, f"orders@{SHOP}")
    shared = replace(TYPES, shared_providers=frozenset({FREE}))
    assert party.addresses(conn, matter, shared)[1] == frozenset({SHOP})


def test_a_stranger_at_a_shared_provider_is_not_the_anchored_party(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = user_writes_to(conn, blobs, f"anna@{FREE}")
    shared = replace(TYPES, shared_providers=frozenset({FREE}))
    stranger = [{"scheme": "mailto", "value": f"mallory@{FREE}"}]
    plain = party.addresses(conn, matter, TYPES)
    assert party.from_party(stranger, f"dkim:{FREE}", *plain)  # the defect: the whole provider anchored
    assert not party.from_party(stranger, f"dkim:{FREE}", *party.addresses(conn, matter, shared))


def test_the_provider_s_own_subdomain_is_the_provider_too(conn: psycopg.Connection, blobs: BlobStore) -> None:
    matter = user_writes_to(conn, blobs, f"anna@mail.{FREE}")
    shared = replace(TYPES, shared_providers=frozenset({FREE}))
    assert party.addresses(conn, matter, TYPES)[1] == frozenset({f"mail.{FREE}"})
    assert party.addresses(conn, matter, shared)[1] == frozenset()


def test_the_question_manager_s_doubt_reads_the_same_list(conn: psycopg.Connection, blobs: BlobStore) -> None:
    matter = user_writes_to(conn, blobs, f"anna@{FREE}")
    shared = replace(TYPES, shared_providers=frozenset({FREE}))
    assert party.doubt(conn, matter, TYPES).anchored == frozenset({FREE})
    assert party.doubt(conn, matter, shared).anchored == frozenset()
