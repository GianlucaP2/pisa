"""Migration 0031: the generic playbook `matter` replaces `conversation_request`. The storylines, the events
that were read as belonging to it, the log of changes and the facts that name it move to the new name; nothing
else changes, and no alias is left. The step is picked by name, and the later migrations are left out."""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from pisa.db import migrate as runner
from pisa.db.migrate import load_migrations, migrate

STEP = "0031_matter.sql"
BEFORE = "0030_contract_2_6.sql"
AT = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)


@pytest.fixture
def own_url(test_database_url: str) -> Iterator[str]:
    parsed = urlparse(test_database_url)
    name = parsed.path.lstrip("/") + "_matter"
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


def test_conversation_requests_become_matters(own_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    every = load_migrations()
    names = [m.name for m in every]
    through = every[: names.index(STEP) + 1]
    monkeypatch.setattr(runner, "load_migrations", lambda: through[:-1])
    assert migrate(own_url)[-1] == BEFORE
    ids = {k: str(uuid.uuid4()) for k in ("old", "kept", "item", "event", "change", "other")}
    with psycopg.connect(own_url, autocommit=True) as conn:
        for sid, kind in ((ids["old"], "conversation_request"), (ids["kept"], "marketplace_sale")):
            conn.execute("INSERT INTO storyline (id, kind) VALUES (%s, %s)", (sid, kind))
        conn.execute(
            "INSERT INTO source_item (id, source, source_ref, occurred_at, purge_at) "
            "VALUES (%s, 'mail', 'm1', %s, %s)",
            (ids["item"], AT, AT),
        )
        for eid, playbook in ((ids["event"], "conversation_request"), (ids["other"], "marketplace_sale")):
            conn.execute(
                "INSERT INTO item_event (id, item_id, kind, playbook) "
                "VALUES (%s, %s, 'request_to_owner', %s)",
                (eid, ids["item"], playbook),
            )
        conn.execute(  # a log row that names the playbook in its json, and one that does not
            "INSERT INTO storyline_change (id, storyline_id, kind, before, after, reason, decided_by) "
            "VALUES (%s, %s, 'opened', %s, %s, 'owner_undid', 'code')",
            (
                ids["change"],
                ids["old"],
                Jsonb({"playbook": "conversation_request"}),
                Jsonb({"state": "requested"}),
            ),
        )
        conn.execute(
            "INSERT INTO assertion (subject_kind, subject_id, predicate, value, valid_from) "
            "VALUES ('item_event', %s, 'correction', %s, %s)",
            (
                ids["event"],
                Jsonb({"was": {"kind": "request_to_owner", "playbook": "conversation_request"}}),
                AT,
            ),
        )
    monkeypatch.setattr(runner, "load_migrations", lambda: through)
    assert migrate(own_url) == [STEP]
    with psycopg.connect(own_url, autocommit=True) as conn:
        assert dict(conn.execute("SELECT id::text, kind FROM storyline").fetchall()) == {
            ids["old"]: "matter",
            ids["kept"]: "marketplace_sale",
        }
        assert dict(conn.execute("SELECT id::text, playbook FROM item_event").fetchall()) == {
            ids["event"]: "matter",
            ids["other"]: "marketplace_sale",
        }
        assert conn.execute("SELECT before, after FROM storyline_change").fetchall() == [
            ({"playbook": "matter"}, {"state": "requested"})
        ]
        assert conn.execute("SELECT value FROM assertion").fetchall() == [
            ({"was": {"kind": "request_to_owner", "playbook": "matter"}},)
        ]
        for table, column in (("storyline", "kind"), ("item_event", "playbook")):
            query = sql.SQL("SELECT count(*) FROM {} WHERE {} = 'conversation_request'").format(
                sql.Identifier(table), sql.Identifier(column)
            )
            assert conn.execute(query).fetchone() == (0,)
