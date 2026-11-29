"""Migration 0029 (the source layer) creates, copies and drops: a database filled through 0028 keeps what it
holds under the new names, and what is dropped is dropped on purpose (an explicit list, so an accidental
drop fails). The step is picked by name, and the later migrations are left out."""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest
from psycopg import errors, sql
from psycopg.types.json import Jsonb

from pisa.db import migrate as runner
from pisa.db.migrate import load_migrations, migrate

STEP = "0029_source_items.sql"
BEFORE = "0028_life_graph_foundation.sql"
FETCHED = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)

# what 0029 drops, on purpose (table; column of a table; constraint of a table)
DROPPED_TABLES = {"mail_event"}
DROPPED_COLUMNS = {
    ("email_messages", "new_text"),  # the chunks hold it
    ("email_messages", "quoted"),
    ("email_messages", "cut_version"),  # the chunker's version is on the item
    ("storyline_event", "message_id"),  # the item_id says it
    ("storyline_event", "mail_event_id"),  # the event_id says it
    ("task_evidence", "mail_event_id"),  # the event_id says it
}
DROPPED_CONSTRAINTS = {  # the closed lists: the catalog names the values now
    ("entity", "entity_source_check"),
    ("entity", "entity_kind_check"),
    ("entity_key", "entity_key_key_kind_check"),
    ("orgs", "orgs_source_check"),
    ("orgs", "orgs_kind_check"),
    ("life_edge", "life_edge_source_check"),
    ("assertion", "assertion_source_check"),
    ("storyline", "storyline_source_check"),
}
# what it adds
ADDED_TABLES = {"source_item", "source_chunk", "item_event", "storyline_change"}
ADDED_COLUMNS = {
    ("storyline_event", "item_id"),
    ("storyline_event", "event_id"),
    ("task_evidence", "event_id"),
}
ADDED_CONSTRAINTS = {  # shapes
    ("entity", "entity_source_shape"),
    ("entity", "entity_kind_shape"),
    ("entity_key", "entity_key_kind_shape"),
    ("orgs", "orgs_source_shape"),
    ("orgs", "orgs_kind_shape"),
    ("life_edge", "life_edge_source_shape"),
    ("assertion", "assertion_source_shape"),
    ("storyline", "storyline_source_shape"),
}


@pytest.fixture
def own_url(test_database_url: str) -> Iterator[str]:
    parsed = urlparse(test_database_url)
    name = parsed.path.lstrip("/") + "_items"
    admin = urlunparse(parsed._replace(path="/postgres"))
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = urlunparse(parsed._replace(path=f"/{name}"))
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
    yield url
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def _columns(conn: psycopg.Connection) -> dict[tuple[str, str], str]:
    rows = conn.execute(
        "SELECT table_name, column_name, data_type FROM information_schema.columns WHERE table_schema = 'public'"  # noqa: E501
    ).fetchall()
    return {(r[0], r[1]): r[2] for r in rows}


def _constraints(conn: psycopg.Connection) -> set[tuple[str, str]]:
    rows = conn.execute(
        "SELECT conrelid::regclass::text, conname FROM pg_constraint WHERE connamespace = 'public'::regnamespace"  # noqa: E501
    ).fetchall()
    return {(r[0], r[1]) for r in rows}


def _fill(conn: psycopg.Connection) -> dict[str, str]:
    """A database at 0028 with a sale told by two mails and a chat turn, a task it made, and its graph."""
    ids = {k: str(uuid.uuid4()) for k in ("e1", "s1", "me1", "se1", "se2", "t1", "te1", "te2")}
    for mid, mine, new, quoted in (
        ("m-shop", False, "Your order AB-1042 shipped.", "> an older line"),
        ("m-me", True, "I shipped it yesterday.", None),
        ("m-bare", False, None, None),  # fetched before the cut existed: no cut text
    ):
        conn.execute(
            "INSERT INTO email_messages (id, thread_id, from_address, sent_at, fetched_at, labels, body, "
            "new_text, quoted, owner_authored, cut_version) "
            "VALUES (%s, 't1', 'shop@example.com', %s, %s, '{INBOX}', 'body', %s, %s, %s, 2)",
            (mid, FETCHED, FETCHED, new, quoted, mine),
        )
    conn.execute("INSERT INTO entity (id, kind, issuer) VALUES (%s, 'order', 'shop')", (ids["e1"],))
    conn.execute(
        "INSERT INTO entity_key (entity_id, key_kind, issuer, value, verbatim_source, message_id) "
        "VALUES (%s, 'order_id', 'shop', 'AB-1042', 'AB-1042', 'm-shop')",
        (ids["e1"],),
    )
    conn.execute(
        "INSERT INTO mail_event (id, message_id, thread_id, entity_id, kind, actor, debtor, quote, created_at) "  # noqa: E501
        "VALUES (%s, 'm-shop', 't1', %s, 'order_placed', 'other', 'owner', 'Your order AB-1042 shipped.', %s)",  # noqa: E501
        (ids["me1"], ids["e1"], FETCHED),
    )
    conn.execute(
        "INSERT INTO storyline (id, kind, entity_id) VALUES (%s, 'marketplace_sale', %s)",
        (ids["s1"], ids["e1"]),
    )
    conn.execute(
        "INSERT INTO storyline_event (id, storyline_id, kind, message_id, mail_event_id, occurred_at) "
        "VALUES (%s, %s, 'order_placed', 'm-shop', %s, %s)",
        (ids["se1"], ids["s1"], ids["me1"], FETCHED),
    )
    conn.execute(  # the owner's chat turn: an event with no message, and its words in an assertion
        "INSERT INTO storyline_event (id, storyline_id, kind, message_id, occurred_at, undone_at, undone_by) "
        "VALUES (%s, %s, 'shipped', NULL, %s, %s, 'owner')",
        (ids["se2"], ids["s1"], FETCHED + timedelta(hours=1), FETCHED + timedelta(hours=2)),
    )
    conn.execute(
        "INSERT INTO assertion (subject_kind, subject_id, predicate, value, valid_from, recorded_at, "
        "provenance, source, source_ref, quote) VALUES ('storyline_event', %s, 'chat_evidence', %s, %s, %s, "
        "'owner', 'chat', 'turn-7', 'Ho già spedito')",
        (
            ids["se2"],
            Jsonb({"turn": "turn-7", "kind": "shipped", "hard": True, "debtor": "none"}),
            FETCHED,
            FETCHED + timedelta(hours=1),
        ),
    )
    conn.execute(
        "INSERT INTO tasks (id, title, status, source_kind, title_key, created_at, updated_at) "
        "VALUES (%s, 'Ship it', 'open', 'email', 'ship it', %s, %s)",
        (ids["t1"], FETCHED, FETCHED),
    )
    conn.execute(
        "INSERT INTO task_evidence (id, task_id, message_id, mail_event_id, transition, quote) "
        "VALUES (%s, %s, 'm-shop', %s, 'created', 'q')",
        (ids["te1"], ids["t1"], ids["me1"]),
    )
    conn.execute(
        "INSERT INTO task_evidence (id, task_id, message_id, transition, quote, undone_at) "
        "VALUES (%s, %s, %s, 'done', 'Ho già spedito', %s)",
        (ids["te2"], ids["t1"], f"chat:{ids['se2']}", FETCHED),
    )
    conn.execute(
        "INSERT INTO life_edge (grade, src_kind, src_id, dst_kind, dst_id, relation) VALUES "
        "('hard', 'message', 'm-shop', 'entity', %s, 'names'), ('hard', 'message', 'm-shop', 'storyline', %s, "  # noqa: E501
        "'evidence_of'), ('structural', 'entity', %s, 'org', 'x', 'same')",
        (ids["e1"], ids["s1"], ids["e1"]),
    )
    for subject, kind, sid, predicate, value in (
        ("message", "m-shop", "m-shop", "read", {"by": "events", "events": 1}),
        ("message", "m-shop", "m-shop", "risk", {"kind": "risk", "key": "injection_attempt"}),
        ("storyline", ids["s1"], "m-shop", "proposed_transition",
         {"event": "cancelled", "to": "cancelled", "message": "m-shop", "storyline_event": ids["se1"]}),
        ("storyline", ids["s1"], "m-shop", "action",
         {"kind": "ship", "key": "ship", "status": "task", "evidence": "m-shop"}),
        ("storyline", ids["s1"], "m-shop", "state", {"state": "sold"}),
    ):  # fmt: skip
        conn.execute(
            "INSERT INTO assertion (subject_kind, subject_id, predicate, value, valid_from, source_ref) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (subject, kind, predicate, Jsonb(value), FETCHED, sid),
        )
    return ids


def _count(conn: psycopg.Connection, table: str) -> int:
    row = conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))).fetchone()  # type: ignore[arg-type]
    assert row is not None
    return int(row[0])


def test_source_item_migration(own_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """(The plan's test_episode_migration, under the names the design gave: source_item, item_event.)"""
    every = load_migrations()
    names = [m.name for m in every]
    through = every[: names.index(STEP) + 1]
    monkeypatch.setattr(runner, "load_migrations", lambda: through[:-1])
    assert migrate(own_url)[-1] == BEFORE
    with psycopg.connect(own_url, autocommit=True) as conn:
        ids = _fill(conn)
        old_columns, old_constraints = _columns(conn), _constraints(conn)
        old_tables = {t for t, _ in old_columns}
        old_counts = {
            t: _count(conn, t)
            for t in (
                "assertion",
                "life_edge",
                "storyline_event",
                "task_evidence",
                "entity_key",
                "email_messages",
            )
        }
    monkeypatch.setattr(runner, "load_migrations", lambda: through)
    assert migrate(own_url) == [STEP]

    with psycopg.connect(own_url, autocommit=True) as conn:
        new_columns, new_constraints = _columns(conn), _constraints(conn)
        new_tables = {t for t, _ in new_columns}
        # --- what is dropped is exactly the list, and what is added is exactly the list
        assert old_tables - new_tables == DROPPED_TABLES
        assert new_tables - old_tables == ADDED_TABLES
        gone = {k for k in old_columns if k not in new_columns and k[0] not in DROPPED_TABLES}
        assert gone == DROPPED_COLUMNS
        assert {k for k in new_columns if k not in old_columns and k[0] not in ADDED_TABLES} == ADDED_COLUMNS
        # every other column is still there with its type
        kept = {
            k: v for k, v in old_columns.items() if k[0] not in DROPPED_TABLES and k not in DROPPED_COLUMNS
        }
        assert {k: v for k, v in new_columns.items() if k in kept} == kept
        lost = {c for c in old_constraints - new_constraints if c[0] not in DROPPED_TABLES}
        # the lists are the ones named; the rest went with the columns they were on
        assert DROPPED_CONSTRAINTS <= lost
        assert lost - DROPPED_CONSTRAINTS == {  # the keys on the dropped `mail_event_id` columns
            ("storyline_event", "storyline_event_mail_event_id_fkey"),
            ("task_evidence", "task_evidence_mail_event_id_fkey"),
        }
        assert ADDED_CONSTRAINTS <= new_constraints

        # --- the mail's items: one for every message, the cut text as the v2 rules left it
        items = {
            r[0]: r[1:]
            for r in conn.execute(
                "SELECT source_ref, trust, chunker, thread_ref, occurred_at, purge_at, "
                "read_at IS NOT NULL FROM source_item WHERE source = 'mail'"
            ).fetchall()
        }
        assert set(items) == {"m-shop", "m-me", "m-bare"}
        assert items["m-shop"] == ("unknown", 1, "t1", FETCHED, FETCHED + timedelta(days=30), True)
        assert items["m-me"][0] == "owner" and items["m-bare"][1] == 0  # no cut text: no chunks, chunker 0
        chunks = conn.execute(
            "SELECT i.source_ref, c.idx, c.seg, c.author, c.origin, c.text FROM source_chunk c "
            "JOIN source_item i ON i.id = c.item_id WHERE i.source = 'mail' ORDER BY i.source_ref, c.idx"
        ).fetchall()
        assert chunks == [
            ("m-me", 0, 0, "owner", "new", "I shipped it yesterday."),
            ("m-shop", 0, 0, "counterpart", "new", "Your order AB-1042 shipped."),
            ("m-shop", 1, 1, "unknown", "quoted", "> an older line"),
        ]
        shop = conn.execute("SELECT id::text FROM source_item WHERE source_ref = 'm-shop'").fetchone()
        assert shop is not None

        # --- the events keep their uuid; the chat turn's event is the old storyline event's id
        mail = conn.execute(
            "SELECT item_id::text, entity_id::text, kind, actor, debtor, quote, status, confidence FROM item_event "  # noqa: E501
            "WHERE id = %s",
            (ids["me1"],),
        ).fetchone()
        assert mail == (
            shop[0],
            ids["e1"],
            "order_placed",
            "other",
            "owner",
            "Your order AB-1042 shipped.",
            None,
            None,
        )
        chat = conn.execute(
            "SELECT i.source, i.source_ref, i.trust, i.chunker, i.purge_at, e.kind, e.actor, e.grade, e.quote, "  # noqa: E501
            "e.chunk_ids, c.author, c.text FROM item_event e JOIN source_item i ON i.id = e.item_id "
            "JOIN source_chunk c ON c.item_id = i.id WHERE e.id = %s",
            (ids["se2"],),
        ).fetchone()
        assert chat == (
            "chat", "turn-7", "owner", 2, FETCHED + timedelta(hours=1, days=30), "shipped", "owner", "hard",
            "Ho già spedito", [0], "owner", "Ho già spedito",
        )  # fmt: skip
        assert _count(conn, "item_event") == 2

        # --- the storyline's events, the task's reasons and the graph point at items and events
        chat_item = conn.execute("SELECT id::text FROM source_item WHERE source = 'chat'").fetchone()
        assert chat_item is not None
        se = {
            r[0]: r[1:]
            for r in conn.execute(
                "SELECT id::text, item_id::text, event_id::text, undone_by FROM storyline_event"
            ).fetchall()
        }
        assert se == {
            ids["se1"]: (shop[0], ids["me1"], None),
            ids["se2"]: (chat_item[0], ids["se2"], "owner"),
        }
        te = {
            r[0]: r[1:]
            for r in conn.execute(
                "SELECT id::text, message_id, event_id::text, undone_at IS NOT NULL FROM task_evidence"
            ).fetchall()
        }
        assert te == {ids["te1"]: (shop[0], ids["me1"], False), ids["te2"]: (chat_item[0], ids["se2"], True)}
        assert conn.execute("SELECT message_id FROM entity_key").fetchall() == [(shop[0],)]
        edges = conn.execute(
            "SELECT src_kind, src_id, dst_kind, relation FROM life_edge ORDER BY relation"
        ).fetchall()
        assert edges == [
            ("item", shop[0], "storyline", "evidence_of"),
            ("item", shop[0], "entity", "names"),
            ("entity", ids["e1"], "org", "same"),
        ]
        values = {
            r[0]: (r[1], r[2], r[3])
            for r in conn.execute(
                "SELECT predicate, subject_kind, subject_id, value FROM assertion WHERE predicate IN "
                "('risk', 'proposed_transition', 'action', 'state')"
            ).fetchall()
        }
        assert values["risk"][:2] == ("item", shop[0])
        assert values["proposed_transition"][2] == {
            "event": "cancelled", "to": "cancelled", "item": shop[0], "storyline_event": ids["se1"],
        }  # fmt: skip
        assert values["action"][2]["evidence"] == shop[0]
        assert conn.execute("SELECT source_ref FROM assertion WHERE predicate = 'risk'").fetchone() == (
            shop[0],
        )

        # --- counts: nothing lost but the assertions the item rows replace (`read`, `chat_evidence`)
        now_counts = {t: _count(conn, t) for t in old_counts}
        assert now_counts == {**old_counts, "assertion": old_counts["assertion"] - 2}
        assert conn.execute(
            "SELECT count(*) FROM assertion WHERE predicate IN ('read', 'chat_evidence')"
        ).fetchone() == (0,)

        # --- the closed lists are shapes now: a new source and a new kind are data, a bad shape is refused
        conn.execute("INSERT INTO entity (kind, source) VALUES ('garden_plot', 'paper_mail')")
        with pytest.raises(errors.CheckViolation):
            conn.execute("INSERT INTO entity (kind, source) VALUES ('order', 'Mail ')")
        with pytest.raises(errors.CheckViolation):
            conn.execute(
                "INSERT INTO source_item (source, source_ref, occurred_at, purge_at) VALUES ('X', 'r', now(), now())"  # noqa: E501
            )
        # --- and a mail that is deleted no longer takes its events along by itself (the adapter's purge does)
        conn.execute("DELETE FROM email_messages WHERE id = 'm-shop'")
        assert _count(conn, "item_event") == 2
