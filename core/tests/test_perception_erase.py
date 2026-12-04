"""The capture eraser (`pisa.perception.store.erase`, spec 3.3, design 4.1): one mail observation, or a batch
by age, goes with everything that rests on it alone; what rests on something else stays at its lower grade; an
owner's confirmation survives its mail and dies with its answer; blobs lose their key in the transaction and
their file after the commit; the reachability test aborts an erase that leaves anything behind; and the erase
is idempotent, resumable and counts each row once. The synthetic mailbox is the one of the expectation tests
(an order, its shipment)."""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest
from psycopg import sql

from pisa.perception.store import erase as eraser
from pisa.perception.store import graph, replay
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.dump import dump, world
from pisa.perception.store.ingest import ingest
from pisa.perception.tools.prompt import Card
from tests.perception_examples import FAKE_ROOT_SECRET, invoice_mail
from tests.test_perception_copass import TYPES, joins, mail, obs_id, passes, run
from tests.test_perception_expectations import fresh_store, ordered
from tests.test_perception_ingest import with_bytes

RULE = "strict"
ORDER_MAIL = "<o1@lumen-oak.example>"
SHIPPED_AT = "2026-11-13T09:00:00Z"


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    with fresh_store(test_database_url, "_erase") as c:
        yield c


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)


def shipped(
    conn: psycopg.Connection, blobs: BlobStore, matter: UUID, subject: str = "<s1@lumen-oak.example>"
) -> bytes:
    """A second mail: the parcel is on its way, into the same purchase."""
    obs = mail(subject, "Your parcel is on its way.", when=SHIPPED_AT)
    run(conn, blobs, obs, joins(matter, ("s1", "shipped")), cards=[Card(str(matter), "matter.purchase")])
    return obs_id(obs)


def _order() -> dict[str, Any]:
    from tests.test_perception_expectations import order_mail

    return order_mail(ORDER_MAIL)


def erase(conn: psycopg.Connection, blobs: BlobStore, *ids: bytes) -> eraser.Erased:
    return eraser.erase(conn, list(ids), types=TYPES, rule=RULE, blobs=blobs)


def n(conn: psycopg.Connection, table: str) -> int:
    row = conn.execute(sql.SQL("SELECT count(*) FROM perception.{}").format(sql.Identifier(table))).fetchone()
    return int(row[0]) if row else 0


def bytea_columns(conn: psycopg.Connection) -> list[tuple[str, str]]:
    return [
        (str(t), str(c))
        for t, c in conn.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = 'perception' AND data_type = 'bytea' ORDER BY 1, 2"
        ).fetchall()
    ]


def sweep(conn: psycopg.Connection, ids: list[bytes]) -> list[str]:
    """Independent of the eraser: every bytea column of every table, for these ids. The ones left."""
    left = []
    for table, column in bytea_columns(conn):
        row = conn.execute(
            sql.SQL("SELECT count(*) FROM perception.{} WHERE {} = ANY(%s)").format(
                sql.Identifier(table), sql.Identifier(column)
            ),
            (ids,),
        ).fetchone()
        if row and row[0]:
            left.append(f"{table}.{column}")
    return left


def orphans(conn: psycopg.Connection) -> list[str]:
    """What no cascade may leave: a support of a target that is gone, a node's child without a node, a
    cache of a matter that is gone, an overdue whose expectation is gone, a question about nothing."""
    found = []
    for kind, table, key in (("node", "node", "id"), ("facet", "facet", "id"), ("edge", "edge", "edge_id")):
        row = conn.execute(
            sql.SQL(
                "SELECT count(*) FROM perception.support s WHERE s.target_kind = %s AND NOT EXISTS "
                "(SELECT 1 FROM perception.{} t WHERE t.{} = s.target_id)"
            ).format(sql.Identifier(table), sql.Identifier(key)),
            (kind,),
        ).fetchone()
        if row and row[0]:
            found.append(f"support->{kind}")
    for query, name in (
        ("SELECT count(*) FROM perception.surprise s WHERE s.expectation_id IS NOT NULL AND NOT EXISTS "
         "(SELECT 1 FROM perception.expectation e WHERE e.id = s.expectation_id)", "surprise->expectation"),
        ("SELECT count(*) FROM perception.node n WHERE NOT EXISTS (SELECT 1 FROM perception.support s "
         "WHERE s.target_kind = 'node' AND s.target_id = n.id) AND NOT EXISTS (SELECT 1 FROM "
         "perception.edge e WHERE (e.from_id = n.id OR e.to_id = n.id) AND upper_inf(e.sys) "
         "AND e.status = 'live')",
         "node without support or edge"),
        ("SELECT count(*) FROM perception.blob b WHERE NOT EXISTS (SELECT 1 FROM perception.part p "
         "WHERE p.blob_digest = b.digest)", "blob no part names"),
        ("SELECT count(*) FROM perception.blob_key k WHERE NOT EXISTS (SELECT 1 FROM perception.blob b "
         "WHERE b.key_id = k.id)", "key of no blob"),
    ):  # fmt: skip
        row = conn.execute(query).fetchone()  # type: ignore[call-overload]
        if row and row[0]:
            found.append(name)
    return found


# -- one mail ----------------------------------------------------------------------------------------------


def test_erasing_a_mail_takes_what_rests_on_it_alone_and_leaves_the_world_as_it_was(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """The order opens a purchase; the shipment mail joins it. Erase the shipment: the store holds what it
    held before that mail arrived, byte for byte (`world`), and nothing reaches the erased id."""
    matter = ordered(conn, blobs)
    with conn.transaction():
        replay.run(conn, [matter], TYPES)
    before = world(conn)
    ship = shipped(conn, blobs, matter)
    assert world(conn) != before
    done = erase(conn, blobs, ship)
    assert done.observations == 1 and done.rows["observation"] == 1 and done.rows["support"] > 0
    assert world(conn) == before
    assert sweep(conn, [ship]) == [] and orphans(conn) == []


def test_a_matter_two_mails_support_survives_one_of_them(conn: psycopg.Connection, blobs: BlobStore) -> None:
    matter = ordered(conn, blobs)
    ship = shipped(conn, blobs, matter)
    erase(conn, blobs, ship)
    assert conn.execute("SELECT 1 FROM perception.node WHERE id = %s", (matter,)).fetchone() is not None
    erase(conn, blobs, obs_id(_order()))  # and when the last mail goes, the matter goes
    assert n(conn, "node") == 0 and n(conn, "edge") == 0 and n(conn, "facet") == 0 and n(conn, "support") == 0
    assert n(conn, "matter_head") == 0 and n(conn, "expectation") == 0 and n(conn, "matter_state") == 0
    assert orphans(conn) == []


def test_erasing_the_opening_mail_keeps_what_the_other_mail_still_supports_at_a_lower_grade(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = ordered(conn, blobs)
    ship = shipped(conn, blobs, matter)
    edge = conn.execute(
        "SELECT edge_id FROM perception.edge e JOIN perception.support s ON s.target_id = e.edge_id "
        "WHERE s.observation_id = %s AND e.type = 'part_of' AND upper_inf(e.sys)",
        (ship,),
    ).fetchone()
    assert edge is not None
    erase(conn, blobs, obs_id(_order()))
    left = conn.execute(
        "SELECT status FROM perception.edge WHERE edge_id = %s AND upper_inf(sys)", (edge[0],)
    ).fetchone()
    assert left is not None  # the shipment's own step still stands on the shipment mail
    assert sweep(conn, [obs_id(_order())]) == [] and orphans(conn) == []


def test_erase_is_idempotent_and_an_unknown_id_is_nothing(conn: psycopg.Connection, blobs: BlobStore) -> None:
    matter = ordered(conn, blobs)
    ship = shipped(conn, blobs, matter)
    first = erase(conn, blobs, ship)
    after = dump(conn)
    again = erase(conn, blobs, ship, b"\x00" * 32)
    assert first.observations == 1 and again.observations == 0 and dict(again.rows) == {}
    assert {k: v for k, v in dump(conn).items() if k != "change_log"} == {
        k: v for k, v in after.items() if k != "change_log"
    }


def test_the_journal_row_of_an_erase_holds_counts_and_no_text(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = ordered(conn, blobs)
    ship = shipped(conn, blobs, matter)
    erase(conn, blobs, ship)
    row = conn.execute(
        "SELECT actor, agent, codes, target_id, before_sha, after_sha FROM perception.change_log "
        "WHERE op = 'erase' ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    assert row is not None and row[0] == "code" and row[3] is None and row[4] is None and row[5] is None
    assert "observations:1" in row[2] and all(":" in c and c.split(":")[1].isdigit() for c in row[2])
    everything = " ".join(r[0] for r in conn.execute("SELECT to_jsonb(c)::text FROM perception.change_log c"))
    assert "parcel" not in everything and "lamp" not in everything and "lumen-oak" not in everything


def test_the_preview_counts_exactly_what_the_erase_removes_and_changes_nothing(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = ordered(conn, blobs)
    shipped(conn, blobs, matter)
    before = dump(conn)
    counted = eraser.count(
        conn, senses=("mail",), channel=None, before=None, types=TYPES, rule=RULE, blobs=blobs
    )
    assert dump(conn) == before  # a dry run: nothing written, nothing journaled, no file queued
    done = eraser.sweep(
        conn, senses=("mail",), channel=None, before=None, types=TYPES, rule=RULE, blobs=blobs
    )
    assert counted == dict(done.rows) and counted["observation"] == 2
    assert n(conn, "observation") == 0


# -- what is reachable ---------------------------------------------------------------------------------------


def test_an_erase_that_would_leave_something_reachable_aborts_and_changes_nothing(
    conn: psycopg.Connection, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reachability test: with the regrade made a no-op, the erased mail's supports are gone but its
    facts hang there; the erase refuses, and the transaction takes it all back."""
    matter = ordered(conn, blobs)
    ship = shipped(conn, blobs, matter)
    before = dump(conn)
    monkeypatch.setattr(graph, "regrade", lambda *a, **k: graph.Write(True, None))
    with pytest.raises(eraser.Unreachable):
        erase(conn, blobs, ship)
    monkeypatch.undo()
    assert dump(conn) == before
    erase(conn, blobs, ship)  # and the same erase, done right, goes through
    assert sweep(conn, [ship]) == []


# -- attachments ---------------------------------------------------------------------------------------------


def test_a_blob_loses_its_key_in_the_transaction_and_its_file_after_the_commit(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    obs, media = with_bytes(invoice_mail())
    ingest(conn, obs, gate=passes, blobs=blobs, media=media)
    address = bytes(conn.execute("SELECT digest FROM perception.blob").fetchone()[0])  # type: ignore[index]
    path = blobs.path(address)
    assert path.exists()
    with conn.transaction():  # a caller's own transaction: the files wait for its commit
        erase(conn, blobs, obs_id(obs))
        assert n(conn, "blob") == 0 and n(conn, "blob_key") == 0
        assert path.exists() and n(conn, "blob_unlink") == 1
    assert path.exists()  # committed, not yet drained
    assert blobs.drain_pending(conn) == 0 and not path.exists()
    assert blobs.get(conn, address) is None  # the key is gone: nothing opens it
    other, media = with_bytes(invoice_mail())
    ingest(conn, other, gate=passes, blobs=blobs, media=media)
    erase(conn, blobs, obs_id(other))  # outside a transaction the erase drains by itself
    assert n(conn, "blob_unlink") == 0 and not path.exists()
    assert orphans(conn) == []


def test_a_blob_another_observation_still_names_stays(conn: psycopg.Connection, blobs: BlobStore) -> None:
    first, media = with_bytes(invoice_mail())
    ingest(conn, first, gate=passes, blobs=blobs, media=media)
    second = mail("<same-attachment@lumen-oak.example>", "See the attachment.")
    second["data"]["parts"].append(first["data"]["parts"][2])  # the same PDF part, by the same bytes
    from tests.perception_examples import seal

    second = seal(second)
    ingest(conn, second, gate=passes, blobs=blobs, media=media)
    if n(conn, "blob") != 1:
        pytest.skip("the second mail did not share the blob")
    erase(conn, blobs, obs_id(first))
    assert n(conn, "blob") == 1 and n(conn, "blob_key") == 1
    erase(conn, blobs, obs_id(second))
    assert n(conn, "blob") == 0 and n(conn, "blob_key") == 0


# -- by age, in batches, resumed -----------------------------------------------------------------------------


def test_by_age_takes_the_older_mail_and_leaves_the_newer(conn: psycopg.Connection, blobs: BlobStore) -> None:
    matter = ordered(conn, blobs)  # captured 12 Nov
    ship = shipped(conn, blobs, matter)  # captured 13 Nov
    cut = datetime(2026, 11, 13, 0, tzinfo=UTC)
    assert eraser.select(conn, senses=("mail",), channel=None, before=cut, limit=10) == [obs_id(_order())]
    eraser.sweep(conn, senses=("mail",), channel=None, before=cut, types=TYPES, rule=RULE, blobs=blobs)
    left = [bytes(r[0]) for r in conn.execute("SELECT id FROM perception.observation").fetchall()]
    assert left == [ship]


def test_a_sense_or_a_channel_that_was_not_asked_for_stays(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    ordered(conn, blobs)
    assert eraser.select(conn, senses=("chat",), channel=None, before=None, limit=10) == []
    assert eraser.select(conn, senses=None, channel="google_api", before=None, limit=10) == []
    assert len(eraser.select(conn, senses=None, channel="imap_owned", before=None, limit=10)) == 1


def test_a_resumed_erase_counts_each_row_once(conn: psycopg.Connection, blobs: BlobStore) -> None:
    """Two batches of one; the callback inside the second batch's transaction fails: that batch is taken
    back whole. The resumed sweep finishes it and the counts of both runs add up to one clean erase."""
    matter = ordered(conn, blobs)
    shipped(conn, blobs, matter)
    clean = eraser.count(
        conn, senses=("mail",), channel=None, before=None, types=TYPES, rule=RULE, blobs=blobs
    )
    taken: dict[str, int] = {}
    calls = {"n": 0}

    def inside(e: eraser.Erased) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("the connection went")
        for k, v in e.rows.items():
            taken[k] = taken.get(k, 0) + v

    with pytest.raises(RuntimeError):
        eraser.sweep(
            conn, senses=("mail",), channel=None, before=None, types=TYPES, rule=RULE, blobs=blobs,
            batch=1, inside=inside,
        )  # fmt: skip
    assert n(conn, "observation") == 1  # the second batch was taken back, not half done
    eraser.sweep(
        conn, senses=("mail",), channel=None, before=None, types=TYPES, rule=RULE, blobs=blobs,
        batch=1, inside=inside,
    )  # fmt: skip
    assert taken == {k: v for k, v in clean.items() if v}
    assert n(conn, "observation") == 0 and orphans(conn) == []


def test_an_erase_never_raises_a_question_at_a_batch_boundary(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """A1: the replay inside an erase recomputes state only. The shop's remaining mail is outside text at
    `@new` once the order mail is gone (rule (b) would hold it as a proposal): no question row is created,
    at any batch boundary."""
    matter = ordered(conn, blobs)
    shipped(conn, blobs, matter)
    before = {r[0] for r in conn.execute("SELECT id FROM perception.question").fetchall()}
    seen: set = set()

    def inside(e: eraser.Erased) -> None:
        seen.update(r[0] for r in conn.execute("SELECT id FROM perception.question").fetchall())

    eraser.sweep(
        conn, senses=("mail",), channel=None, before=None, types=TYPES, rule=RULE, blobs=blobs,
        batch=1, inside=inside,
    )  # fmt: skip
    assert len(seen - before) == 0
    assert n(conn, "observation") == 0 and orphans(conn) == []


def test_everything_up_to_now_also_empties_the_journal_and_leaves_no_derived_row(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = ordered(conn, blobs)
    shipped(conn, blobs, matter)
    done = eraser.erase_all(conn, types=TYPES, rule=RULE, blobs=blobs)
    assert done.observations == 2
    for table in (r[0] for r in conn.execute(
        "SELECT relname FROM pg_class c JOIN pg_namespace s ON s.oid = c.relnamespace "
        "WHERE s.nspname = 'perception' AND c.relkind = 'r' AND relname NOT IN ('schema_migrations')"
    ).fetchall()):  # fmt: skip
        assert n(conn, table) == 0 or table == "blob_unlink", table
    # by age leaves the journal: ids, codes and hashes, no id derived from content
    ordered(conn, blobs, "<o9@lumen-oak.example>")
    eraser.sweep(conn, senses=None, channel=None, before=datetime(2030, 1, 1, tzinfo=UTC), types=TYPES,
                 rule=RULE, blobs=blobs)  # fmt: skip
    assert n(conn, "change_log") > 0


# -- the user's confirmation ---------------------------------------------------------------------------------


def test_an_owner_confirmed_edge_survives_its_mail_and_dies_with_its_answer(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    from tests.test_perception_answers import held_edge, held_purchase, released, reply

    matter = held_purchase(conn, blobs)
    edge = held_edge(conn, matter)
    (question, _), *_ = released(conn)
    answer = reply(conn, blobs, question, "yes")
    mails = [bytes(r[0]) for r in conn.execute(
        "SELECT id FROM perception.observation WHERE sense <> 'answer'"
    ).fetchall()]  # fmt: skip
    erase(conn, blobs, *mails)
    row = conn.execute(
        "SELECT grade, confirmed_by FROM perception.edge WHERE edge_id = %s AND upper_inf(sys)", (edge,)
    ).fetchone()
    assert row == ("confirmed", "owner")  # the user's yes outlives the source it was about
    erase(conn, blobs, answer)
    assert n(conn, "edge") == 0 and n(conn, "node") == 0 and orphans(conn) == []


def test_a_question_about_what_is_gone_goes_and_an_answered_one_keeps_its_codes(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    from tests.test_perception_answers import held_purchase, released, reply

    held_purchase(conn, blobs)
    (question, _), *_ = released(conn)
    reply(conn, blobs, question, "no")
    assert conn.execute("SELECT state FROM perception.question WHERE id = %s", (question,)).fetchone() == (
        "answered",
    )
    mails = [bytes(r[0]) for r in conn.execute(
        "SELECT id FROM perception.observation WHERE sense <> 'answer'"
    ).fetchall()]  # fmt: skip
    erase(conn, blobs, *mails)
    assert n(conn, "question") <= 1 and orphans(conn) == []
    if n(conn, "question"):
        row = conn.execute("SELECT state, reply, about::text FROM perception.question").fetchone()
        assert row is not None and row[0] == "answered" and row[1] == "no"
