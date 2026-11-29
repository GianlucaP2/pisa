"""What Pisa read from Gmail is kept short: text 30 days, keys until their tasks closed 30 days, all of it
gone on a disconnect, and what they erase takes it too. Synthetic rows only."""

import asyncio
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
from psycopg import sql

from pisa.domain import erase as erase_rules
from pisa.services import erase, maintenance
from tests.gateway_env import run
from tests.google_fake import FakeGoogle
from tests.seed_any import seed
from tests.test_google import google_env

NOW = datetime(2026, 11, 25, 3, 40, tzinfo=UTC)


def days(n: float) -> datetime:
    return NOW - timedelta(days=n)


def message(db: psycopg.Connection, mid: str, fetched: datetime, thread: str = "t1") -> str:
    """A stored mail and its item (two chunks, some stated facts), fetched at `fetched`. The item's id."""
    db.execute(
        "INSERT INTO email_messages (id, thread_id, sent_at, body, snippet, fetched_at) "
        "VALUES (%s, %s, %s, 'body text', 'a snippet', %s)",
        (mid, thread, fetched, fetched),
    )
    row = db.execute(
        "INSERT INTO source_item (source, source_ref, thread_ref, occurred_at, recorded_at, purge_at, "
        "structured) VALUES ('mail', %s, %s, %s, %s, %s, '{\"change\": \"created\"}') RETURNING id",
        (mid, thread, fetched, fetched, fetched + timedelta(days=30)),
    ).fetchone()
    assert row is not None
    for idx, (author, origin, text) in enumerate(
        (("counterpart", "new", "new text"), ("unknown", "quoted", "quoted text"))
    ):
        db.execute(
            "INSERT INTO source_chunk (item_id, idx, seg, author, origin, text, label) "
            "VALUES (%s, %s, %s, %s, %s, %s, 'none')",
            (row[0], idx, idx, author, origin, text),
        )
    return str(row[0])


def chat_turn(db: psycopg.Connection, turn: str, recorded: datetime) -> str:
    """A chat turn's item: one chunk, the owner's words."""
    row = db.execute(
        "INSERT INTO source_item (source, source_ref, occurred_at, recorded_at, purge_at, trust) "
        "VALUES ('chat', %s, %s, %s, %s, 'owner') RETURNING id",
        (turn, recorded, recorded, recorded + timedelta(days=30)),
    ).fetchone()
    assert row is not None
    db.execute(
        "INSERT INTO source_chunk (item_id, idx, seg, author, origin, text) VALUES (%s, 0, 0, 'owner', 'new', "  # noqa: E501
        "'what they said')",
        (row[0],),
    )
    return str(row[0])


def task(db: psycopg.Connection, title: str, *, status: str = "open", closed: datetime | None = None,
         entity: uuid.UUID | None = None, state: str | None = None) -> uuid.UUID:  # fmt: skip
    tid = uuid.uuid4()
    when = closed or days(60)
    db.execute(
        "INSERT INTO tasks (id, title, status, source_kind, title_key, created_at, updated_at, entity_id, "
        "state) VALUES (%s, %s, %s, 'email', %s, %s, %s, %s, %s)",
        (tid, title, status, title.lower(), days(90), when, entity, state),
    )
    return tid


def entity(db: psycopg.Connection, made: datetime, value: str, source: str = "mail") -> uuid.UUID:
    eid = uuid.uuid4()
    db.execute(
        "INSERT INTO entity (id, kind, issuer, source, created_at, updated_at) "
        "VALUES (%s, 'order', 'shop.example.com', %s, %s, %s)",
        (eid, source, made, made),
    )
    db.execute(
        "INSERT INTO entity_key (entity_id, key_kind, issuer, value, verbatim_source, created_at) "
        "VALUES (%s, 'order_id', 'shop.example.com', %s, %s, %s)",
        (eid, value, value, made),
    )
    return eid


def count(db: psycopg.Connection, table: str, where: str = "true") -> int:
    query = sql.SQL("SELECT count(*) FROM {} WHERE {}").format(sql.Identifier(table), sql.SQL(where))  # type: ignore[arg-type]
    row = db.execute(query).fetchone()
    return int(row[0]) if row else 0


def test_retention_purge(db: psycopg.Connection, app_settings: Any) -> None:
    # --- text: 31 days after the fetch it goes, 29 days it stays
    message(db, "old", days(31))
    message(db, "new", days(29))
    chat = chat_turn(db, "turn-old", days(31))  # a chat turn is an item: its words go the same way
    chat_turn(db, "turn-new", days(29))
    for mid, made in (("old", days(31)), ("new", days(29))):
        db.execute(
            "INSERT INTO item_event (item_id, kind, quote, when_expr, created_at) "
            "SELECT i.id, 'shipped', 'it shipped', 'on monday', %s FROM source_item i WHERE i.source_ref = %s",  # noqa: E501
            (made, mid),
        )
        db.execute(
            "INSERT INTO assertion (subject_kind, subject_id, predicate, valid_from, recorded_at, quote) "
            "VALUES ('entity', %s, 'shipped', %s, %s, 'it shipped')",
            (mid, made, made),
        )
    waiting = task(db, "Wait for shop", state="waiting")
    for made in (days(31), days(29)):
        db.execute(
            "INSERT INTO task_evidence (task_id, message_id, quote, created_at) VALUES (%s, 'old', 'q', %s)",
            (waiting, made),
        )

    # --- keys: an open task keeps them however old; a closed one 30 days; none, 30 days from the thing
    open_old = entity(db, days(200), "KEEP-OPEN")
    task(db, "Open one", entity=open_old)
    waiting_old = entity(db, days(200), "KEEP-WAITING")
    task(db, "Waiting one", entity=waiting_old, state="waiting")
    closed_long = entity(db, days(200), "GO-CLOSED")
    task(db, "Closed long", status="done", closed=days(31), entity=closed_long)
    closed_short = entity(db, days(200), "KEEP-CLOSED-RECENT")
    task(db, "Closed lately", status="done", closed=days(5), entity=closed_short)
    one_open_one_closed = entity(db, days(200), "KEEP-MIXED")
    task(db, "Mixed A", status="done", closed=days(90), entity=one_open_one_closed)
    task(db, "Mixed B", entity=one_open_one_closed)
    cancelled_by_state = entity(db, days(200), "GO-CANCELLED")
    task(
        db, "Cancelled by state", status="open", state="cancelled", closed=days(40), entity=cancelled_by_state
    )
    entity(db, days(40), "GO-NO-TASK")
    entity(db, days(2), "KEEP-NO-TASK-NEW")
    tasks_before = count(db, "tasks")

    counts = asyncio.run(maintenance.purge_mail(app_settings, NOW))

    rows = dict(db.execute("SELECT id, body IS NULL FROM email_messages").fetchall())
    assert rows == {"old": True, "new": False}
    # the chunks lose their text and keep who wrote them, where, and the label the extraction gave
    assert dict(
        db.execute(
            "SELECT i.source_ref, bool_and(c.text IS NULL) FROM source_chunk c JOIN source_item i "
            "ON i.id = c.item_id GROUP BY i.source_ref"
        ).fetchall()
    ) == {"old": True, "new": False, "turn-old": True, "turn-new": False}
    assert db.execute("SELECT author, origin, label FROM source_chunk WHERE item_id = %s ORDER BY idx", (chat,)  # noqa: E501
                      ).fetchall() == [("owner", "new", None)]  # fmt: skip
    assert db.execute("SELECT count(*) FROM source_chunk WHERE label = 'none'").fetchone() == (
        4,
    )  # labels stay
    assert dict(db.execute("SELECT source_ref, structured IS NULL FROM source_item WHERE source = 'mail'"
                           ).fetchall()) == {"old": True, "new": False}  # fmt: skip
    assert count(db, "source_item") == 4  # the rows stay
    assert db.execute("SELECT snippet FROM email_messages WHERE id = 'old'").fetchone() == ("",)  # blanked
    assert db.execute("SELECT count(*) FROM email_messages").fetchone() == (2,)  # the rows stay
    assert dict(
        db.execute(
            "SELECT i.source_ref, e.quote IS NULL AND e.when_expr IS NULL FROM item_event e "
            "JOIN source_item i ON i.id = e.item_id"
        ).fetchall()
    ) == {"old": True, "new": False}
    assert dict(db.execute("SELECT subject_id, quote IS NULL FROM assertion").fetchall()) == {
        "old": True,
        "new": False,
    }
    assert count(db, "task_evidence") == 2 and count(db, "task_evidence", "quote IS NULL") == 1
    kept = {r[0] for r in db.execute("SELECT value FROM entity_key").fetchall()}
    assert kept == {"KEEP-OPEN", "KEEP-WAITING", "KEEP-CLOSED-RECENT", "KEEP-MIXED", "KEEP-NO-TASK-NEW"}
    assert count(db, "tasks") == tasks_before  # tasks stay
    assert counts["email_messages"] == 1 and counts["entity_key"] == 3
    assert counts["source_chunk"] == 3 and counts["source_item"] == 1 and counts["item_event"] == 1

    # a second run changes nothing; a closed task's keys come back never
    assert asyncio.run(maintenance.purge_mail(app_settings, NOW)) | {} == {
        "email_messages": 0, "source_chunk": 0, "source_item": 0, "item_event": 0, "task_evidence": 0,
        "assertion": 0, "storyline": 0, "entity_key": 0,
    }  # fmt: skip
    # 26 days later the recent close has aged out too; a thing made 2 days ago is still under 30
    asyncio.run(maintenance.purge_mail(app_settings, NOW + timedelta(days=26)))
    assert {r[0] for r in db.execute("SELECT value FROM entity_key").fetchall()} == {
        "KEEP-OPEN", "KEEP-WAITING", "KEEP-MIXED", "KEEP-NO-TASK-NEW"
    }  # fmt: skip
    assert count(db, "tasks") == tasks_before


def test_retention_purge_blanks_subject_and_sender(db: psycopg.Connection, app_settings: Any) -> None:
    # a message whose only text is its subject and its sender's name is still blanked 30 days on
    for mid, made in (("old", days(31)), ("new", days(29))):
        db.execute(
            "INSERT INTO email_messages (id, thread_id, sent_at, subject, from_name, fetched_at) "
            "VALUES (%s, 't1', %s, 'Your order', 'Shop Example', %s)",
            (mid, made, made),
        )

    asyncio.run(maintenance.purge_mail(app_settings, NOW))

    assert db.execute("SELECT id, subject, from_name FROM email_messages ORDER BY id").fetchall() == [
        ("new", "Your order", "Shop Example"),
        ("old", "", None),
    ]  # the rows stay, with their ids and times


def test_retention_purge_is_scheduled() -> None:
    from pisa.workers.main import SCHEDULES

    schedule = next(s for s in SCHEDULES if s.name == "purge-mail")
    assert schedule.cron == "0 40 3 * * *"  # nightly, after the 03:30 prune


def test_disconnect_purge(db: psycopg.Connection, secrets_key: str, clock: Any) -> None:
    item = message(db, "m1", days(1))
    chat_turn(db, "turn-1", days(1))  # his own words are his: a Google disconnect leaves them
    eid = entity(db, days(1), "AB-1042")
    other = entity(db, days(1), "MANUAL-1", source="owner")  # not from Gmail: stays
    tid = task(db, "Ship the parcel", entity=eid, state="waiting")
    db.execute("UPDATE tasks SET intent = 'ship', waiting_until = %s WHERE id = %s", (days(-2), tid))
    event = uuid.uuid4()
    db.execute(
        "INSERT INTO item_event (id, item_id, entity_id, kind, quote) VALUES (%s, %s, %s, 'shipped', 'q')",
        (event, item, eid),
    )
    db.execute(
        "INSERT INTO task_evidence (task_id, message_id, event_id, quote) VALUES (%s, %s, %s, 'q')",
        (tid, item, event),
    )
    db.execute(
        "INSERT INTO owner_identity (account, alias) VALUES ('owner@example.org', 'dana@alias.example.net')"
    )
    db.execute("INSERT INTO email_threads (id, first_at, last_at) VALUES ('t1', %s, %s)", (days(2), days(1)))
    db.execute("INSERT INTO orgs (name, domains, kind) VALUES ('Shop', '{shop.example.com}', 'merchant')")
    db.execute(
        "INSERT INTO life_edge (grade, src_kind, src_id, dst_kind, dst_id) "
        "VALUES ('hard', 'entity', %s, 'org', 'x')",
        (str(eid),),
    )
    for source in ("mail", "owner"):
        db.execute(
            "INSERT INTO assertion (subject_kind, subject_id, predicate, valid_from, source, quote) "
            "VALUES ('entity', %s, 'p', %s, %s, 'q')",
            (str(eid), days(1), source),
        )
    story = uuid.uuid4()
    db.execute("INSERT INTO storyline (id, kind, entity_id) VALUES (%s, 'sale', %s)", (story, eid))
    db.execute(
        "INSERT INTO storyline_event (storyline_id, kind, item_id, event_id) VALUES (%s, 'sold', %s, %s)",
        (story, item, event),
    )
    db.execute(
        "INSERT INTO storyline_change (storyline_id, item_id, event_id, kind, reason, decided_by) "
        "VALUES (%s, %s, %s, 'opened', 'key_match', 'code')",
        (story, item, event),
    )

    async def go() -> None:
        async with google_env(db, secrets_key, FakeGoogle(), clock) as (google, _):
            await google.disconnect()

    run(go)
    for table in ("email_messages", "source_chunk", "item_event", "task_evidence", "owner_identity",
                  "email_threads", "orgs", "life_edge", "storyline", "storyline_event",
                  "storyline_change"):  # fmt: skip
        assert count(db, table) == (1 if table == "source_chunk" else 0), table  # the chat turn's chunk
    assert db.execute("SELECT source FROM source_item").fetchall() == [("chat",)]
    assert {r[0] for r in db.execute("SELECT id FROM entity").fetchall()} == {
        other
    }  # only the Gmail-derived went
    assert count(db, "entity_key") == 1
    assert db.execute("SELECT source FROM assertion").fetchall() == [("owner",)]
    # the task stays, with its own columns; only its link to the thing that went is cleared
    kept = db.execute("SELECT title, state, intent, entity_id FROM tasks WHERE id = %s", (tid,)).fetchone()
    assert kept == (
        "Ship the parcel", "waiting", "ship", None,
    )  # fmt: skip


def test_profile_claims_erase(db: psycopg.Connection, app_settings: Any) -> None:
    tz = app_settings.timezone
    now = datetime.now(UTC)
    old, new = (
        seed(db, "profile_claims", now - timedelta(days=60)),
        seed(db, "profile_claims", now - timedelta(days=1)),
    )
    db.execute(
        "INSERT INTO profile_evidence (id, claim_id, signal, weight, direction, observed_at, summary) "
        "VALUES (gen_random_uuid(), %s, 'said', 1, 1, %s, 'he said so')",
        (old["id"], now - timedelta(days=60)),
    )
    assert any(p.table == "profile_claims" for p in erase_rules.FAMILIES["memory"])
    before = date.today() - timedelta(days=30)

    async def go() -> tuple[dict[str, int], dict[str, int]]:
        async with await psycopg.AsyncConnection.connect(app_settings.database_url, autocommit=True) as conn:
            preview = await erase.count(conn, "memory", before, tz, now)
            await erase.delete(conn, "memory", before, tz, now)
            return preview

    tables, children = asyncio.run(go())
    assert tables["profile_claims"] == 1 and children["profile_evidence"] == 1
    ids = {r[0] for r in db.execute("SELECT id FROM profile_claims").fetchall()}
    assert old["id"] not in ids and new["id"] in ids  # the old one is erased, the newer one is not
    assert count(db, "profile_evidence") == 0  # its evidence went with it


NEW_TABLES = ("owner_identity", "email_threads", "entity", "entity_key", "orgs", "source_item", "source_chunk",  # noqa: E501
              "item_event", "task_evidence", "life_edge", "assertion", "storyline", "storyline_event",
              "storyline_change")  # fmt: skip


def test_every_new_table_has_an_erase_part(db: psycopg.Connection, app_settings: Any) -> None:
    parts = {p.table for parts in erase_rules.FAMILIES.values() for p in parts}
    # a table that cascades from a Part's table goes with it (the delete counts it as a child)
    cascading = {"source_chunk", "item_event", "entity_key", "storyline_event", "storyline_change"}
    assert set(NEW_TABLES) - cascading <= parts and not cascading & parts and "profile_claims" in parts
    decade = datetime.now(UTC) - timedelta(days=3653)
    for table in NEW_TABLES:
        seed(db, table, decade)
    tid = task(db, "Stays")
    assert all(count(db, t) >= 1 for t in NEW_TABLES)

    async def go() -> None:
        async with await psycopg.AsyncConnection.connect(app_settings.database_url, autocommit=True) as conn:
            await erase.delete(conn, "mail", date.today() + timedelta(days=1), app_settings.timezone)

    asyncio.run(go())
    assert {t: count(db, t) for t in NEW_TABLES if count(db, t)} == {}
    assert count(db, "tasks", f"id = '{tid}'") == 1  # tasks stay
