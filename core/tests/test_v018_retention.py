"""v0.1.8 retention and provenance: a storyline's label, and its events' keys and counterparty, live as long
as the storyline and go 30 days after it closes (an event of no storyline: with the mail's text); a
chat-opened storyline is born with its own source and survives a mail disconnect; migration 0037 corrects
the rows it can; the compose postgres service writes no text to its log; a rename onto a sibling's title
leaves no error. Synthetic rows only."""

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
import yaml
from psycopg.types.json import Jsonb

from pisa.db import migrate as runner
from pisa.db.migrate import load_migrations, migrate
from pisa.domain.cards import storyline_label
from pisa.domain.tasks import title_key
from pisa.services import erase, intake_purge, storylines
from pisa.services.storylines import Item
from pisa.services.tasks import TasksService, _storyline_ref
from tests.conftest import Clock, dsn
from tests.gateway_env import run
from tests.owner import owner_at
from tests.places_env import place_env
from tests.places_fake import FakePlaces
from tests.test_migration_matter import own_url  # noqa: F401 (the fixture)
from tests.test_retention_purge import days, message

COMPOSE = Path(__file__).resolve().parents[2] / "deploy" / "docker-compose.yml"
NOW = datetime(2026, 11, 25, 3, 40, tzinfo=UTC)
SUBJECT = "Order ORD-77 from Brivio waiting for payment"


def _story(
    db: psycopg.Connection,
    label: str,
    item_ref: str | None,
    state: str = "open",
    closed: datetime | None = None,
    source: str = "mail",
) -> str:
    """A storyline whose one event (of `item_ref`'s mail) carries keys and a counterparty; `closed` is when
    its state was last written. With no `item_ref`, a storyline with no event."""
    sid = str(uuid.uuid4())
    made = closed or days(40)
    db.execute(
        "INSERT INTO storyline (id, kind, label, state, source, created_at, updated_at) "
        "VALUES (%s, 'purchase_delivery', %s, %s, %s, %s, %s)",
        (sid, label, state, source, days(40), made),
    )
    if item_ref:
        _event(db, item_ref, sid)
    return sid


def _event(db: psycopg.Connection, item_ref: str, sid: str | None) -> None:
    db.execute(
        "INSERT INTO item_event (item_id, kind, counterparty, keys, quote, storyline_id) "
        "SELECT i.id, 'order_placed', 'Brivio Sport', %s, 'order ORD-77', %s FROM source_item i "
        "WHERE i.source_ref = %s",
        (Jsonb([{"kind": "order_id", "value": "ORD-77"}]), sid, item_ref),
    )
    if sid:
        db.execute(
            "INSERT INTO storyline_event (storyline_id, kind, item_id, created_at) "
            "SELECT %s, 'order_placed', i.id, %s FROM source_item i WHERE i.source_ref = %s",
            (sid, days(40), item_ref),
        )


def _matter_rows(db: psycopg.Connection) -> dict[str, tuple[Any, ...]]:
    """Per mail ref: the event's (keys, counterparty, quote)."""
    rows = db.execute(
        "SELECT i.source_ref, e.keys, e.counterparty, e.quote FROM item_event e "
        "JOIN source_item i ON i.id = e.item_id"
    ).fetchall()
    return {ref: (keys, who, quote) for ref, keys, who, quote in rows}


KEPT = ([{"kind": "order_id", "value": "ORD-77"}], "Brivio Sport")


def test_a_storyline_keeps_label_keys_and_counterparty_for_its_life_and_30_days_after(
    db: psycopg.Connection,
) -> None:
    # every mail is 31 days old: its own 30 days have passed
    for ref in ("open", "waiting", "closed31", "closed29", "cancelled31", "none"):
        message(db, ref, days(31))
    open_ = _story(db, SUBJECT, "open")
    waiting = _story(db, SUBJECT, "waiting", state="waiting")
    closed31 = _story(db, SUBJECT, "closed31", state="done", closed=days(31))
    closed29 = _story(db, SUBJECT, "closed29", state="done", closed=days(29))
    cancelled31 = _story(db, SUBJECT, "cancelled31", state="cancelled", closed=days(31))
    _event(db, "none", None)  # an event of no storyline

    async def go() -> dict[str, int]:
        async with await psycopg.AsyncConnection.connect(dsn(db), autocommit=True) as conn:
            return await intake_purge.purge(conn, NOW)

    counts = run(go)
    assert "item_event_matter" not in counts
    labels = dict(db.execute("SELECT id::text, label FROM storyline").fetchall())
    assert labels == {
        open_: SUBJECT, waiting: SUBJECT, closed31: None, closed29: SUBJECT, cancelled31: None,
    }  # fmt: skip
    rows = _matter_rows(db)
    for ref in ("open", "waiting", "closed29"):
        assert rows[ref][:2] == KEPT, ref
    for ref in ("closed31", "cancelled31", "none"):
        assert rows[ref][:2] == (None, None), ref
    # the mail's readings keep the 30-day rule whatever the storyline
    assert {r[2] for r in rows.values()} == {None}


def test_a_storyline_closed_30_days_ago_loses_it_the_night_after(
    db: psycopg.Connection,
) -> None:
    message(db, "a", days(60))
    story = _story(db, SUBJECT, "a", state="done", closed=NOW - timedelta(days=30, minutes=-1))

    async def go(moment: datetime) -> None:
        async with await psycopg.AsyncConnection.connect(dsn(db), autocommit=True) as conn:
            await intake_purge.purge(conn, moment)

    run(lambda: go(NOW))
    assert _matter_rows(db)["a"][:2] == KEPT
    run(lambda: go(NOW + timedelta(hours=1)))
    assert _matter_rows(db)["a"][:2] == (None, None)
    assert db.execute("SELECT label FROM storyline WHERE id = %s", (story,)).fetchone() == (None,)


def test_a_disconnect_clears_label_keys_and_counterparty_of_open_storylines(db: psycopg.Connection) -> None:
    message(db, "m1", days(1))
    message(db, "m2", days(1))
    _story(db, SUBJECT, "m1")  # open, mail's own
    _event(db, "m2", None)

    async def go() -> None:
        async with await psycopg.AsyncConnection.connect(dsn(db), autocommit=True) as conn:
            await intake_purge.purge_derived(conn, "mail")

    run(go)
    assert db.execute("SELECT count(*) FROM storyline").fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM item_event").fetchone() == (0,)


def test_an_erase_deletes_label_keys_and_counterparty_of_open_storylines(db: psycopg.Connection) -> None:
    message(db, "m1", days(1))
    _story(db, SUBJECT, "m1")

    async def go() -> None:
        async with await psycopg.AsyncConnection.connect(dsn(db), autocommit=True) as conn:
            await erase.delete(conn, "mail", (NOW + timedelta(days=2)).date(), "UTC", NOW)

    run(go)
    assert db.execute("SELECT count(*) FROM storyline").fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM item_event").fetchone() == (0,)


def test_a_storyline_with_no_label_is_called_by_its_playbook_and_no_outside_text() -> None:
    assert storyline_label(SUBJECT, "purchase_delivery", False) == SUBJECT
    for italian in (False, True):
        shown = storyline_label(None, "purchase_delivery", italian)
        assert shown and shown[0].isupper()
        assert "ORD" not in shown and "Brivio" not in shown
    ref = _storyline_ref(
        {"id": "x", "ref": "s1", "label": None, "kind": "purchase_delivery", "state": "open"}, "en-US"
    )
    assert ref is not None and ref["label"] and "kind" not in ref
    assert _storyline_ref(None, "en-US") is None


def _item(source: str, ref: str) -> Item:
    return Item(
        id=str(uuid.uuid4()), source=source, ref=ref, thread_id=f"thread-{ref}", from_name=None,
        from_address="shop@example.com", subject=SUBJECT, sent_at=NOW, owner_authored=source == "chat",
    )  # fmt: skip


def test_a_chat_opened_storyline_survives_a_mail_disconnect(db: psycopg.Connection) -> None:
    async def go() -> dict[str, int]:
        async with await psycopg.AsyncConnection.connect(dsn(db), autocommit=True) as conn:
            await storylines._new_storyline(conn, _item("chat", "turn-1"), "purchase_delivery", None)
            await storylines._new_storyline(conn, _item("mail", "m-1"), "purchase_delivery", None)
            return await intake_purge.purge_derived(conn, "mail")

    counts = run(go)
    assert counts["storyline"] == 1
    assert db.execute("SELECT source FROM storyline").fetchall() == [("chat",)]


def test_the_migration_corrects_the_source_it_can_tell(own_url: str, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    every = load_migrations()
    names = [m.name for m in every]
    step = next(n for n in names if n.endswith("_storyline_source.sql"))
    through = every[: names.index(step) + 1]
    monkeypatch.setattr(runner, "load_migrations", lambda: through[:-1])
    migrate(own_url)
    ids = {k: str(uuid.uuid4()) for k in ("chat", "mail", "bare", "late")}
    at = NOW
    with psycopg.connect(own_url, autocommit=True) as conn:
        for key, source in (("chat", "chat"), ("mail", "mail"), ("late", "calendar")):
            conn.execute("INSERT INTO storyline (id, kind) VALUES (%s, 'matter')", (ids[key],))
            first = conn.execute(
                "INSERT INTO source_item (source, source_ref, occurred_at, purge_at) VALUES (%s, %s, %s, %s) "
                "RETURNING id",
                (source, f"first-{key}", at, at),
            ).fetchone()
            assert first
            conn.execute(
                "INSERT INTO storyline_event (storyline_id, kind, item_id, created_at) "
                "VALUES (%s, 'asked', %s, %s)",
                (ids[key], first[0], at),
            )
        # a later mail joins the chat-opened storyline: the first event still tells
        later = conn.execute(
            "INSERT INTO source_item (source, source_ref, occurred_at, purge_at) "
            "VALUES ('mail', 'later', %s, %s) RETURNING id",
            (at, at),
        ).fetchone()
        assert later
        conn.execute(
            "INSERT INTO storyline_event (storyline_id, kind, item_id, created_at) "
            "VALUES (%s, 'asked', %s, %s)",
            (ids["chat"], later[0], at + timedelta(hours=1)),
        )
        conn.execute("INSERT INTO storyline (id, kind) VALUES (%s, 'matter')", (ids["bare"],))  # no event
    monkeypatch.setattr(runner, "load_migrations", lambda: through)
    assert migrate(own_url) == [step]
    with psycopg.connect(own_url, autocommit=True) as conn:
        got = dict(conn.execute("SELECT id::text, source FROM storyline").fetchall())
    assert got == {ids["chat"]: "chat", ids["mail"]: "mail", ids["late"]: "calendar", ids["bare"]: "mail"}


def _postgres_command() -> list[str]:
    compose: dict[str, Any] = yaml.safe_load(COMPOSE.read_text())
    return [str(a) for a in compose["services"]["postgres"]["command"]]


def test_the_compose_postgres_service_writes_no_text_to_its_log() -> None:
    command = _postgres_command()
    assert command[0] == "postgres"
    settings = {
        command[i + 1].split("=", 1)[0]: command[i + 1].split("=", 1)[1]
        for i, a in enumerate(command[:-1])
        if a == "-c"
    }
    assert settings == {
        "log_min_error_statement": "panic",
        "log_error_verbosity": "terse",
        "log_statement": "none",
        "log_min_duration_statement": "-1",
    }


def test_a_rename_onto_a_siblings_title_is_no_error(db: psycopg.Connection, secrets_key: str) -> None:
    for title in ("Pay the bill", "Call the shop"):
        db.execute(
            "INSERT INTO tasks (id, title, status, source_kind, source_ref, title_key, created_at, "
            "updated_at) VALUES (gen_random_uuid(), %s, 'open', 'email', 'mail-1', %s, now(), now())",
            (title, title_key(title)),
        )
    row = db.execute("SELECT id::text FROM tasks WHERE title = 'Call the shop'").fetchone()
    assert row

    async def go() -> None:
        async with place_env(dsn(db), secrets_key, FakePlaces(), Clock(NOW)) as env:
            tasks = TasksService(env.pool, owner=owner_at("Europe/Rome"), clock=env.clock)
            renamed = await tasks.update(row[0], {"title": "Pay the bill"})
            assert renamed.title == "Pay the bill"
            again = await tasks.update(row[0], {"title": "Call the shop now"})  # a free title: the key moves
            assert again.title == "Call the shop now"

    run(go)
    keys = {t: k for t, k in db.execute("SELECT title, title_key FROM tasks").fetchall()}
    assert keys == {
        "Pay the bill": title_key("Pay the bill"),
        "Call the shop now": title_key("Call the shop now"),
    }


def test_the_dedupe_insert_on_conflict_leaves_no_error(db: psycopg.Connection) -> None:
    from pisa.services.tasks import insert_task

    async def go() -> list[object]:
        async with await psycopg.AsyncConnection.connect(dsn(db), autocommit=True) as conn:
            return [
                await insert_task(
                    conn, title="Pay the bill", now=NOW, source_kind="email", source_ref="mail-9"
                )
                for _ in range(2)
            ]

    first, second = run(go)
    assert first is not None and second is None
    assert db.execute("SELECT count(*) FROM tasks WHERE source_ref = 'mail-9'").fetchone() == (1,)
