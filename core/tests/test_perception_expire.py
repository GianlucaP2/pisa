"""The expiry job (`pisa.perception.store.expire`, design 4.2): the retention decisions applied under the
profile. Expiry is not erasure: the content columns are nulled and the rows, selectors and hashes stay, and
"why?" says the source expired; a purged row goes through the eraser and leaves no orphan; a hard key of an
open matter keeps its shown value, and loses it 30 days after the matter closed; an edge left with no support
that counts is retracted; blobs lose their key and their file; the job runs again with the same result; and it
reads nothing about whether perception is on."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, LiteralString
from uuid import UUID

import psycopg
import pytest
from psycopg import sql

from pisa.catalog import load
from pisa.domain.retention import ITEM_TEXT_KEPT
from pisa.perception import retention as retmod
from pisa.perception.store import expire
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.dump import dump
from pisa.perception.store.ingest import ingest
from tests.perception_examples import FAKE_ROOT_SECRET, invoice_mail, seal
from tests.test_perception_copass import TYPES, mail, obs_id, passes, run, step
from tests.test_perception_erase import orphans, sweep
from tests.test_perception_expectations import ORDERED_AT, fresh_store, order_plan, ordered
from tests.test_perception_ingest import with_bytes

CATALOG = load()
FULL = retmod.profile("full")
KNOWLEDGE = retmod.profile("knowledge")
CAPTURED = datetime(2026, 11, 12, 8, tzinfo=UTC)
DAY = timedelta(days=1)
NO_ONE: frozenset[str] = frozenset()


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    with fresh_store(test_database_url, "_expire") as c:
        yield c


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)


def expiry(
    conn: psycopg.Connection,
    blobs: BlobStore,
    now: datetime,
    *,
    profile: retmod.Profile = FULL,
    disconnected: frozenset[str] = NO_ONE,
) -> expire.Expired:
    return expire.run(
        conn, now, profile=profile, retention=CATALOG.retention, types=TYPES, rule="strict", blobs=blobs,
        disconnected=disconnected,
    )  # fmt: skip


def first(conn: psycopg.Connection, query: LiteralString) -> tuple[Any, ...]:
    row = conn.execute(query).fetchone()
    assert row is not None
    return row


def rows_of(conn: psycopg.Connection, table: str) -> int:
    row = conn.execute(sql.SQL("SELECT count(*) FROM perception.{}").format(sql.Identifier(table))).fetchone()
    return int(row[0]) if row else 0


def n(conn: psycopg.Connection, query: LiteralString) -> int:
    row = conn.execute(query).fetchone()  # type: ignore[call-overload]
    return int(row[0]) if row else 0


# what expiry must never touch: the rows' keys, selectors and hashes
HASHES = (
    "SELECT id, sense, subject, t_captured FROM perception.observation ORDER BY id",
    "SELECT observation_id, part_id, body_sha, media_type FROM perception.part ORDER BY 1, 2",
    "SELECT id, observation_id, selector, content_sha FROM perception.segment ORDER BY id",
    "SELECT id, target_kind, target_id, observation_id, segment_id, quote_sha FROM perception.support "
    "ORDER BY id",
    "SELECT id, segment_id, kind FROM perception.description ORDER BY id",
    "SELECT id, ver, node_id, strength, name, issuer, value_norm FROM perception.facet ORDER BY id, ver",
    "SELECT edge_id, ver, from_id, to_id, type FROM perception.edge ORDER BY edge_id, ver",
)


def skeleton(conn: psycopg.Connection) -> list[Any]:
    return [conn.execute(q).fetchall() for q in HASHES]  # type: ignore[call-overload]


# -- the catalog against the product's cap -------------------------------------------------------------------


def test_no_class_keeps_mail_text_longer_than_the_product_keeps_any_item_text() -> None:
    text = CATALOG.retention.classes["text_30d"]
    assert text.raw.days <= ITEM_TEXT_KEPT.days and text.derived.days <= ITEM_TEXT_KEPT.days  # type: ignore[union-attr]


# -- inside the period ---------------------------------------------------------------------------------------


def test_inside_the_period_nothing_changes(conn: psycopg.Connection, blobs: BlobStore) -> None:
    ordered(conn, blobs)
    before = dump(conn)
    done = expiry(conn, blobs, CAPTURED + 29 * DAY)
    assert done.expired == 0 and done.purged == 0
    assert dump(conn) == before


# -- expiry is not erasure -----------------------------------------------------------------------------------


def test_after_the_period_the_content_is_nulled_and_the_rows_and_hashes_stay(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    ordered(conn, blobs)
    assert n(conn, "SELECT count(*) FROM perception.part WHERE body IS NOT NULL") > 0
    assert n(conn, "SELECT count(*) FROM perception.support WHERE quote IS NOT NULL") > 0
    kept = skeleton(conn)
    counts = {t: rows_of(conn, t) for t in ("observation", "part", "segment", "support")}
    done = expiry(conn, blobs, CAPTURED + 31 * DAY)
    assert done.expired == 1 and done.purged == 0
    assert n(conn, "SELECT count(*) FROM perception.part WHERE body IS NOT NULL") == 0
    assert n(conn, "SELECT count(*) FROM perception.part WHERE name_shown IS NOT NULL") == 0
    assert n(conn, "SELECT count(*) FROM perception.observation WHERE actor_name IS NOT NULL") == 0
    assert n(conn, "SELECT count(*) FROM perception.support WHERE quote IS NOT NULL") == 0
    assert n(conn, "SELECT count(*) FROM perception.support WHERE state <> 'expired'") == 0
    assert n(conn, "SELECT count(*) FROM perception.description WHERE value IS NOT NULL") == 0
    assert n(conn, "SELECT count(*) FROM perception.observation WHERE purged_at IS NULL") == 0
    assert kept[:5] == skeleton(conn)[:5]  # expiry is not erasure: rows, selectors and hashes stay
    assert counts == {t: rows_of(conn, t) for t in counts}
    assert orphans(conn) == []


def test_the_shown_values_of_the_graph_go_and_what_identifies_stays(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    ordered(conn, blobs)
    shown = n(conn, "SELECT count(*) FROM perception.facet WHERE value_shown IS NOT NULL")
    reasons = n(conn, "SELECT count(*) FROM perception.edge WHERE reason IS NOT NULL")
    assert shown > 0 and reasons > 0
    expiry(conn, blobs, CAPTURED + 31 * DAY)
    assert n(conn, "SELECT count(*) FROM perception.facet WHERE value_shown IS NOT NULL") == 0
    assert (
        n(conn, "SELECT count(*) FROM perception.facet WHERE value_norm = ''") == 0
    )  # the normal form stays
    assert n(conn, "SELECT count(*) FROM perception.edge WHERE reason IS NOT NULL") == 0
    assert (
        n(conn, "SELECT count(*) FROM perception.edge WHERE type = 'related_to' AND label IS NOT NULL") == 0
    )
    assert (
        n(conn, "SELECT count(*) FROM perception.edge WHERE type = 'role' AND label IS NULL") == 0
    )  # codes stay


def test_an_edge_left_with_no_support_that_counts_is_retracted(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    ordered(conn, blobs)
    assert n(conn, "SELECT count(*) FROM perception.edge WHERE upper_inf(sys) AND status = 'live'") > 0
    expiry(conn, blobs, CAPTURED + 31 * DAY)
    assert n(conn, "SELECT count(*) FROM perception.edge WHERE upper_inf(sys) AND status = 'live'") == 0
    assert (
        n(conn, "SELECT count(*) FROM perception.edge WHERE upper_inf(sys) AND status = 'retracted'") > 0
    )  # the history is kept: closed, not deleted
    assert n(conn, "SELECT count(*) FROM perception.change_log WHERE 'expired_unconfirmed' = ANY(codes)") > 0


def test_a_second_run_changes_nothing(conn: psycopg.Connection, blobs: BlobStore) -> None:
    ordered(conn, blobs)
    at = CAPTURED + 31 * DAY
    expiry(conn, blobs, at)
    once = {k: v for k, v in dump(conn).items() if k != "change_log"}
    again = expiry(conn, blobs, at + DAY)
    assert again.expired == 0 and again.purged == 0
    assert {k: v for k, v in dump(conn).items() if k != "change_log"} == once


def test_the_user_s_own_statements_do_not_expire_with_the_mail(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    from tests.test_perception_answers import held_edge, held_purchase, released, reply

    matter = held_purchase(conn, blobs)
    held_edge(conn, matter)
    (question, _), *_ = released(conn)
    answer = reply(conn, blobs, question, "yes")
    expiry(conn, blobs, datetime(2027, 3, 1, tzinfo=UTC))
    row = conn.execute(
        "SELECT purged_at, retention_class FROM perception.observation WHERE id = %s", (answer,)
    ).fetchone()
    assert row is not None and row[0] is None and row[1] == "owner_statement"


# -- hard keys -----------------------------------------------------------------------------------------------


KEYED = "Your order LO-48213 is confirmed: Arco desk lamp, brass."


def keyed_order(conn: psycopg.Connection, blobs: BlobStore) -> UUID:
    from tests.test_perception_copass import words_of

    obs = mail("<k1@lumen-oak.example>", KEYED, when=ORDERED_AT)
    plan = order_plan(obs)
    plan += [
        step("n6", "graph.create_node", type="order", evidence=[{"segment": "s1"}], facets=[
            {"name": "order_number", "value": {**words_of(KEYED, "s1", "LO-48213"), "slot": "key"}}
        ]),
        step("n7", "graph.create_edge", **{"from": "$n1", "to": "$n6", "type": "role", "label": "order",
                                           "evidence": [{"segment": "s1"}]}),
    ]  # fmt: skip
    made = run(conn, blobs, obs, plan)
    return made["n1"]


def test_a_hard_key_of_an_open_matter_keeps_its_shown_value_then_loses_it_30_days_after_it_closed(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = keyed_order(conn, blobs)
    key = (
        "SELECT count(*) FROM perception.facet WHERE strength IN ('key', 'soft') AND value_shown IS NOT NULL"
    )
    assert n(conn, key) == 1
    at = CAPTURED + 31 * DAY
    expiry(conn, blobs, at)
    assert n(conn, key) == 1  # the matter is open: the key stays shown (the name facet went)
    closed = CAPTURED + 40 * DAY  # the matter closed (its steps as the replay last wrote them)
    conn.execute("DELETE FROM perception.matter_state WHERE matter_id = %s", (matter,))
    conn.execute(
        "UPDATE perception.matter_head SET status = 'closed', replayed_at = %s WHERE matter_id = %s",
        (closed, matter),
    )
    expiry(conn, blobs, closed + 29 * DAY)
    assert n(conn, key) == 1
    expiry(conn, blobs, closed + 31 * DAY)
    assert n(conn, key) == 0


# -- attachments ---------------------------------------------------------------------------------------------


def test_an_attachment_loses_its_key_and_its_file_but_its_part_keeps_the_address(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    obs, media = with_bytes(invoice_mail())
    ingest(conn, obs, gate=passes, blobs=blobs, media=media)
    address = bytes(first(conn, "SELECT digest FROM perception.blob")[0])
    shown = bytes(first(conn, "SELECT body_sha FROM perception.part WHERE blob_digest IS NOT NULL")[0])
    when = datetime.fromisoformat(obs["data"]["times"]["captured"].replace("Z", "+00:00"))
    expiry(conn, blobs, when + 31 * DAY)
    assert (
        n(conn, "SELECT count(*) FROM perception.blob") == 0
        and n(conn, "SELECT count(*) FROM perception.blob_key") == 0
    )
    assert not blobs.path(address).exists() and blobs.get(conn, address) is None
    assert n(conn, "SELECT count(*) FROM perception.part WHERE blob_digest IS NOT NULL") == 0
    assert bytes(first(conn, "SELECT body_sha FROM perception.part WHERE role = 'attachment'")[0]) == shown
    assert orphans(conn) == []


# -- purged --------------------------------------------------------------------------------------------------


def test_a_purged_row_goes_through_the_eraser_and_leaves_no_orphan(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = ordered(conn, blobs)
    other = mail("<z1@elsewhere.example>", "Your parcel is on its way.", when="2026-11-13T09:00:00Z")
    other["data"]["channel"] = "google_api"
    other = seal(other)
    run(conn, blobs, other, [])
    gone = obs_id(other)
    done = expiry(conn, blobs, CAPTURED + 2 * DAY, disconnected=frozenset({"google_api"}))
    assert done.purged == 1 and done.expired == 0
    assert conn.execute("SELECT 1 FROM perception.observation WHERE id = %s", (gone,)).fetchone() is None
    assert sweep(conn, [gone]) == [] and orphans(conn) == []
    assert (
        conn.execute("SELECT 1 FROM perception.node WHERE id = %s", (matter,)).fetchone() is not None
    )  # the other mail's


def test_a_work_account_row_is_purged_while_work_accounts_are_disabled(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    obs = mail("<w1@work.example>", "Please send the report.", when="2026-11-13T09:00:00Z")
    obs["data"]["account_class"] = "work"
    run(conn, blobs, seal(obs), [])
    assert expiry(conn, blobs, CAPTURED + 2 * DAY).purged == 1
    assert n(conn, "SELECT count(*) FROM perception.observation") == 0


# -- profiles and the switch ---------------------------------------------------------------------------------


def test_the_job_reads_neither_the_live_state_nor_the_user_s_opt_in() -> None:
    """Retention runs whether perception is on or off: the module touches no setting of the live loop."""
    source = Path(expire.__file__).read_text()
    assert "perception.live" not in source and "enabled" not in source.lower().replace("enabled=", "")


def test_the_knowledge_profile_caps_raw_copies_at_30_days_whatever_the_class(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    ordered(conn, blobs)
    assert expiry(conn, blobs, CAPTURED + 31 * DAY, profile=KNOWLEDGE).expired == 1


# -- the guard --------------------------------------------------------------------------------


def test_the_guard_lets_expiry_empty_the_shown_text_and_nothing_else(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    ordered(conn, blobs)
    with pytest.raises(psycopg.errors.RaiseException):  # append-only, as before
        conn.execute("UPDATE perception.facet SET value_shown = NULL")
    with conn.transaction():
        conn.execute("SELECT set_config('perception.expiring', 'on', true)")
        for statement in (
            "UPDATE perception.facet SET value_norm = 'changed'",  # the identity of a facet: never
            "UPDATE perception.facet SET value_shown = 'other text'",  # only emptied, never written
            "UPDATE perception.edge SET type = 'related_to'",
            "UPDATE perception.edge SET status = 'rejected'",
        ):
            with pytest.raises(psycopg.errors.RaiseException), conn.transaction():
                conn.execute(statement)  # type: ignore[call-overload]
        conn.execute("UPDATE perception.facet SET value_shown = NULL")
        conn.execute("UPDATE perception.edge SET reason = NULL")
    assert n(conn, "SELECT count(*) FROM perception.facet WHERE value_shown IS NOT NULL") == 0


# -- quoted text in selectors (A1's C2-1) ------------------------------------------------------------


def test_after_expiry_no_selector_holds_the_mail_s_words(conn: psycopg.Connection, blobs: BlobStore) -> None:
    obs, media = with_bytes(invoice_mail())
    ingest(conn, obs, gate=passes, blobs=blobs, media=media)
    quoted = n(
        conn, "SELECT count(*) FROM perception.segment WHERE selector::text LIKE '%Invoice no. 2026-1187%'"
    )
    assert quoted > 0  # the fixture does hold a quote selector with the words
    ids = [bytes(r[0]) for r in conn.execute("SELECT id FROM perception.segment ORDER BY id").fetchall()]
    when = datetime.fromisoformat(obs["data"]["times"]["captured"].replace("Z", "+00:00"))
    expiry(conn, blobs, when + 31 * DAY)
    assert n(conn, "SELECT count(*) FROM perception.segment WHERE selector::text ~* 'invoice'") == 0
    assert n(conn, "SELECT count(*) FROM perception.segment WHERE selector::text LIKE '%prefix\":\"_%'") == 0
    assert [
        bytes(r[0]) for r in conn.execute("SELECT id FROM perception.segment ORDER BY id").fetchall()
    ] == ids
    kinds = {r[0] for r in conn.execute("SELECT selector::text FROM perception.segment").fetchall()}
    assert any("TextPositionSelector" in k for k in kinds)  # positions stay
