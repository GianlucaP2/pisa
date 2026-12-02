"""Upgrading a database of the previous release, with data in it, to head.

v0.1.10's `0043_one_yes.sql` passed every test (they all migrate an empty database) and aborted on the first
server with a failed approval. So: a database made by the previous release's migrations is seeded with every
state each later migration touches (every value of every CHECK enum of every table a later migration updates
or alters), then migrated to head. `test_every_table_a_later_migration_touches_is_seeded` keeps the seed
complete when a migration touching another table is added. `PREVIOUS_RELEASE` moves at each release.

Also here: a database left half-way by v0.1.10 (0042 recorded, 0043 rolled back) migrates cleanly, and one
where v0.1.10's 0043 did complete (no approval had failed) is accepted as it is (`migrate.SUPERSEDED`).
"""

import hashlib
import re
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from pisa.db import migrate as runner
from pisa.db.migrate import Migration, load_migrations, migrate

PREVIOUS_RELEASE = (
    "0041_google_mcp_proofs.sql"  # the last migration of v0.1.9, the previous published release
)
SHIPPED_0043 = Path(__file__).parent / "fixtures" / "migrations" / "0043_one_yes.v0.1.10.sql"
NOW = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)

_TOUCHES = re.compile(
    r"^\s*(?:UPDATE|DELETE\s+FROM|ALTER\s+TABLE)\s+([a-z_][a-z0-9_]*)", re.IGNORECASE | re.MULTILINE
)
_CREATES = re.compile(
    r"^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-z_][a-z0-9_]*)", re.IGNORECASE | re.MULTILINE
)
_ENUM = re.compile(r"^CHECK \(\(\(?(\w+)\)? = ANY \(ARRAY\[(.*)\]\)\)\)$")
_ITEM = re.compile(r"'([^']*)'::text|(-?\d+)")

DEVICE = uuid.UUID("00000000-0000-4000-8000-000000000001")


def _device(conn: psycopg.Connection) -> None:
    conn.execute(
        "INSERT INTO devices (id, name, platform) VALUES (%s, 'test phone', 'ios') ON CONFLICT DO NOTHING",
        (DEVICE,),
    )


def _approval(i: int, row: dict[str, Any]) -> dict[str, Any]:
    out = {
        "id": uuid.UUID(int=0x1000 + i),
        "kind": "email_send",
        "summary": f"approval {i}",
        "payload": Jsonb({}),
        "created_at": NOW - timedelta(days=2),
        "expires_at": NOW - timedelta(days=1),
        "device_id": DEVICE,
        **row,
    }
    out["plan_id"] = f"plan-{i}" if out.get("via") == "code" else None
    return out


def _phone_key(i: int, row: dict[str, Any]) -> dict[str, Any]:
    return {
        "key_id": f"key-{i}",
        "public_key": bytes([i]) * 65,
        "device_id": DEVICE,
        "created_at": NOW - timedelta(days=3),
        **row,
    }


def _challenge(i: int, row: dict[str, Any]) -> dict[str, Any]:
    return {
        "nonce": f"nonce-{i}",
        "canonical": f"canonical {i}",
        "subject": Jsonb({}),
        "created_at": NOW - timedelta(hours=1),
        "expires_at": NOW + timedelta(hours=1),
        **row,
    }


def _tier_log(i: int, row: dict[str, Any]) -> dict[str, Any]:
    return dict(row)  # `id` is an identity column


# Every table a later migration touches: its required columns; the test cycles each CHECK enum column through
# every value the previous release allowed.
SEEDS: dict[str, Callable[[int, dict[str, Any]], dict[str, Any]]] = {
    "approvals": _approval,
    "phone_keys": _phone_key,
    "phone_challenges": _challenge,
    "google_ai_tier_log": _tier_log,
}


@pytest.fixture
def own_url(test_database_url: str) -> Iterator[str]:
    parsed = urlparse(test_database_url)
    name = parsed.path.lstrip("/") + "_upgrade"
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


def _through(name: str) -> list[Migration]:
    every = load_migrations()
    names = [m.name for m in every]
    return every[: names.index(name) + 1]


def _later() -> list[Migration]:
    every = load_migrations()
    return every[[m.name for m in every].index(PREVIOUS_RELEASE) + 1 :]


def _migrate_with(url: str, files: list[Migration], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    with monkeypatch.context() as m:
        m.setattr(runner, "load_migrations", lambda: files)
        return migrate(url)


def _touched() -> set[str]:
    later = _later()
    created = {t.lower() for m in later for t in _CREATES.findall(m.sql)}
    return {t.lower() for m in later for t in _TOUCHES.findall(m.sql)} - created - {"schema_migrations"}


def _enums(conn: psycopg.Connection, table: str) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    for (definition,) in conn.execute(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = %s::regclass AND contype = 'c'",
        (table,),
    ).fetchall():
        match = _ENUM.match(definition)
        if match:
            out[match.group(1)] = [s if s else int(n) for s, n in _ITEM.findall(match.group(2))]
    return out


def _rows(conn: psycopg.Connection, table: str) -> list[dict[str, Any]]:
    enums = _enums(conn, table)
    count = max((len(v) for v in enums.values()), default=1)
    return [
        SEEDS[table](i, {col: values[i % len(values)] for col, values in enums.items()}) for i in range(count)
    ]


def _seed(
    conn: psycopg.Connection, keep: Callable[[str, dict[str, Any]], bool] = lambda t, r: True
) -> dict[str, int]:
    _device(conn)
    counts: dict[str, int] = {}
    for table in sorted(SEEDS):
        rows = [r for r in _rows(conn, table) if keep(table, r)]
        for row in rows:
            conn.execute(
                sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                    sql.Identifier(table),
                    sql.SQL(", ").join(map(sql.Identifier, row)),
                    sql.SQL(", ").join(sql.Placeholder() * len(row)),
                ),
                list(row.values()),
            )
        counts[table] = len(rows)
    return counts


def _check_upgraded(conn: psycopg.Connection, counts: dict[str, int]) -> None:
    for table, n in counts.items():
        assert conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))).fetchone() == (
            n,
        )
    for status, end_state, failure_code in conn.execute(
        "SELECT status, end_state, failure_code FROM approvals"
    ).fetchall():
        expected = {"done": ("done", None), "failed": ("failed", "outcome_unknown")}.get(status, (None, None))
        assert (end_state, failure_code) == expected, status
    assert conn.execute("SELECT count(*) FROM approvals WHERE decided_auth = 'biometric'").fetchone() == (0,)
    assert conn.execute("SELECT count(*) FROM phone_keys WHERE kind = 'signer'").fetchone() == (0,)
    # every constraint the upgrade left is valid
    assert conn.execute("SELECT conname FROM pg_constraint WHERE NOT convalidated").fetchall() == []


def test_every_table_a_later_migration_touches_is_seeded(
    own_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    touched = _touched()
    assert touched, "no migration after the previous release touches a table: move PREVIOUS_RELEASE"
    assert touched <= set(SEEDS), f"seed these tables in SEEDS: {sorted(touched - set(SEEDS))}"
    _migrate_with(own_url, _through(PREVIOUS_RELEASE), monkeypatch)
    with psycopg.connect(own_url, autocommit=True) as conn:
        for table in touched:
            enums = _enums(conn, table)
            rows = _rows(conn, table)
            for col, values in enums.items():
                assert {r[col] for r in rows} >= set(values), (table, col)


def test_a_previous_release_database_with_every_state_migrates_to_head(
    own_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _migrate_with(own_url, _through(PREVIOUS_RELEASE), monkeypatch)
    with psycopg.connect(own_url, autocommit=True) as conn:
        counts = _seed(conn)
        statuses = {s for (s,) in conn.execute("SELECT DISTINCT status FROM approvals").fetchall()}
    assert statuses == {"pending", "approved", "rejected", "expired", "done", "failed", "superseded"}
    assert migrate(own_url) == [m.name for m in _later()]
    with psycopg.connect(own_url, autocommit=True) as conn:
        _check_upgraded(conn, counts)


def _shipped_0043() -> Migration:
    return Migration(43, "0043_one_yes.sql", SHIPPED_0043.read_text())


def test_a_database_left_half_way_by_v0_1_10_migrates(own_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _migrate_with(own_url, _through(PREVIOUS_RELEASE), monkeypatch)
    with psycopg.connect(own_url, autocommit=True) as conn:
        counts = _seed(conn)
    through_0042 = _through("0042_signing_policy.sql")
    _migrate_with(own_url, through_0042, monkeypatch)
    # v0.1.10's own 0043 aborts here, as it did on the owner's server: 0042 stays recorded, 0043 does not
    with pytest.raises(psycopg.errors.CheckViolation):
        _migrate_with(own_url, [*through_0042, _shipped_0043()], monkeypatch)
    with psycopg.connect(own_url, autocommit=True) as conn:
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone() == (42,)
    assert migrate(own_url) == [m.name for m in load_migrations()[42:]]
    with psycopg.connect(own_url, autocommit=True) as conn:
        _check_upgraded(conn, counts)


def _schema(url: str) -> list[tuple[Any, ...]]:
    with psycopg.connect(url, autocommit=True) as conn:
        cols = conn.execute(
            "SELECT table_name, column_name, data_type, is_nullable, column_default "
            "FROM information_schema.columns WHERE table_schema = 'public' ORDER BY 1, 2"
        ).fetchall()
        cons = conn.execute(
            "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid), convalidated "
            "FROM pg_constraint WHERE connamespace = 'public'::regnamespace ORDER BY 1, 2"
        ).fetchall()
    return [*cols, *cons]


def test_a_database_where_v0_1_10_completed_0043_is_accepted(
    own_url: str, test_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (
        hashlib.sha256(SHIPPED_0043.read_text().encode()).hexdigest() in runner.SUPERSEDED["0043_one_yes.sql"]
    )
    _migrate_with(own_url, _through(PREVIOUS_RELEASE), monkeypatch)
    with psycopg.connect(own_url, autocommit=True) as conn:
        counts = _seed(conn, keep=lambda table, row: not (table == "approvals" and row["status"] == "failed"))
    _migrate_with(own_url, [*_through("0042_signing_policy.sql"), _shipped_0043()], monkeypatch)
    assert migrate(own_url) == [m.name for m in load_migrations()[43:]]  # accepted, nothing re-run
    with psycopg.connect(own_url, autocommit=True) as conn:
        _check_upgraded(conn, counts)
    assert _schema(own_url) == _schema(test_database_url)


def test_a_changed_applied_migration_is_still_refused(own_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    first = _through("0001_baseline.sql")
    _migrate_with(own_url, first, monkeypatch)
    changed = Migration(1, first[0].name, first[0].sql + "\n-- changed\n")
    with pytest.raises(runner.MigrationError, match="was changed after it was applied"):
        _migrate_with(own_url, [changed], monkeypatch)
