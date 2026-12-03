"""The perception store's DDL and its migration track.

`perception_schema.txt` beside this module is the expected schema of the `perception` schema, as
`schema_fingerprint` lists it (columns, constraints, indexes, triggers, functions, column comments, the
change_log privileges, the extension). A reviewed schema change regenerates it:
`uv run python -m tests.test_perception_ddl postgresql://.../a_database_migrated_by_both_tracks`.
"""

import hashlib
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import cast
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from pisa.db.migrate import migrate as migrate_main
from pisa.perception.store import migrate as runner
from pisa.perception.store.migrate import (
    MigrationError,
    applied_versions,
    latest_version,
    load_migrations,
    migrate,
)
from tests.conftest import drop_database

EXPECTED = Path(__file__).with_name("perception_schema.txt")

_FINGERPRINT = """
WITH rel AS (
    SELECT c.oid, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'perception' AND c.relname <> 'schema_migrations' AND c.relkind = 'r'
)
SELECT 'extension ' || extname FROM pg_extension WHERE extname <> 'plpgsql'
UNION ALL
SELECT 'table ' || r.relname || ' column ' || a.attname || ' ' || format_type(a.atttypid, a.atttypmod)
       || CASE WHEN a.attnotnull THEN ' not null' ELSE '' END
       || CASE a.attidentity WHEN 'a' THEN ' identity always' WHEN 'd' THEN ' identity by default' ELSE '' END
       || coalesce(CASE WHEN a.atthasdef THEN ' default ' END || pg_get_expr(d.adbin, d.adrelid), '')
FROM rel r JOIN pg_attribute a ON a.attrelid = r.oid AND a.attnum > 0 AND NOT a.attisdropped
LEFT JOIN pg_attrdef d ON d.adrelid = r.oid AND d.adnum = a.attnum
UNION ALL
SELECT 'table ' || r.relname || ' constraint ' || c.conname || ' ' || pg_get_constraintdef(c.oid)
FROM rel r JOIN pg_constraint c ON c.conrelid = r.oid WHERE c.contype IN ('p', 'u', 'f', 'c', 'x')
UNION ALL
SELECT 'index ' || pg_get_indexdef(i.indexrelid)
FROM rel r JOIN pg_index i ON i.indrelid = r.oid
WHERE NOT EXISTS (
    SELECT 1 FROM pg_constraint c WHERE c.conindid = i.indexrelid AND c.contype IN ('p', 'u', 'x')
)
UNION ALL
SELECT 'trigger ' || pg_get_triggerdef(t.oid) FROM rel r JOIN pg_trigger t ON t.tgrelid = r.oid
WHERE NOT t.tgisinternal
UNION ALL
SELECT 'sequence ' || r.relname || ' ' || format_type(s.seqtypid, NULL) || ' start ' || s.seqstart
       || ' increment ' || s.seqincrement
FROM pg_class r JOIN pg_namespace n ON n.oid = r.relnamespace JOIN pg_sequence s ON s.seqrelid = r.oid
WHERE n.nspname = 'perception'
UNION ALL
SELECT 'function ' || p.proname || '(' || pg_get_function_arguments(p.oid) || ') '
       || pg_get_function_result(p.oid) || ' ' || l.lanname || ' ' || md5(p.prosrc)
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace JOIN pg_language l ON l.oid = p.prolang
WHERE n.nspname = 'perception'
UNION ALL
SELECT 'comment ' || r.relname || '.' || a.attname || ' = ' || col_description(r.oid, a.attnum)
FROM rel r JOIN pg_attribute a ON a.attrelid = r.oid AND a.attnum > 0 AND NOT a.attisdropped
WHERE col_description(r.oid, a.attnum) IS NOT NULL
UNION ALL
SELECT 'view ' || c.relname || ' column ' || a.attname || ' ' || format_type(a.atttypid, a.atttypmod)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
WHERE n.nspname = 'perception' AND c.relkind = 'v'
UNION ALL
SELECT 'acl change_log public: ' || coalesce((SELECT string_agg(x.privilege_type, ',' ORDER BY 1)
       FROM aclexplode(c.relacl) x WHERE x.grantee = 0), 'none')
FROM rel r JOIN pg_class c ON c.oid = r.oid WHERE r.relname = 'change_log' AND c.relacl IS NOT NULL
"""


def schema_fingerprint(conn: psycopg.Connection) -> list[str]:
    return sorted(str(row[0]) for row in conn.execute(_FINGERPRINT).fetchall())


def _admin_and_name(url: str, suffix: str) -> tuple[str, str]:
    parsed = urlparse(url)
    return urlunparse(parsed._replace(path="/postgres")), parsed.path.lstrip("/") + suffix


@pytest.fixture
def own_database_url(test_database_url: str) -> Iterator[str]:
    """An empty database of this test's own: no table of either track in it."""
    admin, name = _admin_and_name(test_database_url, "_perc")
    with psycopg.connect(admin, autocommit=True) as conn:
        drop_database(conn, name)
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = urlunparse(urlparse(test_database_url)._replace(path=f"/{name}"))
    yield url
    with psycopg.connect(admin, autocommit=True) as conn:
        drop_database(conn, name)


@pytest.fixture
def store(own_database_url: str) -> Iterator[psycopg.Connection]:
    """A database migrated by the perception track, as an autocommit connection."""
    migrate(own_database_url)
    with psycopg.connect(own_database_url, autocommit=True) as conn:
        yield conn


def _uid() -> uuid.UUID:
    return uuid.uuid4()


def _node(conn: psycopg.Connection) -> uuid.UUID:
    node_id = _uid()
    conn.execute(
        "INSERT INTO perception.node (id, type, class, made_by, canonical_id, op_id) "
        "VALUES (%s, 'person', 'entity', 'code', %s, %s)",
        (node_id, node_id, _uid()),
    )
    return node_id


def _facet(conn: psycopg.Connection, node_id: uuid.UUID, value: str, *, strength: str = "key") -> uuid.UUID:
    facet_id = _uid()
    conn.execute(
        "INSERT INTO perception.facet (id, ver, node_id, strength, name, value_norm, made_by, op_id) "
        "VALUES (%s, 1, %s, %s, 'iban', %s, 'code', %s)",
        (facet_id, node_id, strength, value, _uid()),
    )
    return facet_id


def _edge(conn: psycopg.Connection, a: uuid.UUID, b: uuid.UUID, grade: str, confirmed_by: str | None) -> None:
    conn.execute(
        "INSERT INTO perception.edge (edge_id, ver, from_id, to_id, type, made_by, grade, confirmed_by, "
        "op_id) VALUES (%s, 1, %s, %s, 'related_to', 'model', %s, %s, %s)",
        (_uid(), a, b, grade, confirmed_by, _uid()),
    )


def _observation_args(channel: str = "imap_owned", account_class: str = "personal", subject: str = "m1"):
    digest = hashlib.sha256(subject.encode()).digest()
    return (digest, "example.test/mail", "mail", "mail", subject, "", "[2026-01-01,2026-01-02)", "owner",
            "none", "known", channel, account_class)  # fmt: skip


def _insert_observation(conn: psycopg.Connection, *args: object) -> None:
    conn.execute(
        "INSERT INTO perception.observation (id, source, type, sense, subject, revision, t_valid, "
        "t_captured, clock, actor_role, proof, trust, privacy, retention_class, adapter, adapter_version, "
        "channel, account_class) VALUES (%s, %s, %s, %s, %s, %s, %s::tstzrange, now(), '{}', %s, %s, %s, "
        "'{}', 'text_30d', 'a', 1, %s, %s)",
        args,
    )


def test_the_track_has_its_first_migration_and_no_gaps() -> None:
    migrations = load_migrations()
    assert migrations[0].name == "0001_store.sql"
    assert [m.version for m in migrations] == list(range(1, len(migrations) + 1))
    assert latest_version() == migrations[-1].version


def test_the_track_applies_on_a_fresh_database_once(own_database_url: str) -> None:
    assert migrate(own_database_url) == [m.name for m in load_migrations()]
    assert migrate(own_database_url) == []
    with psycopg.connect(own_database_url) as conn:
        assert sorted(applied_versions(conn)) == list(range(1, latest_version() + 1))
        got = schema_fingerprint(conn)
    expected = EXPECTED.read_text().splitlines()
    missing, extra = sorted(set(expected) - set(got)), sorted(set(got) - set(expected))
    assert not missing and not extra, f"missing: {missing[:20]}\nextra: {extra[:20]}"
    assert got == expected


def test_there_is_no_embedding_table_and_no_vector_extension(store: psycopg.Connection) -> None:
    assert store.execute("SELECT to_regclass('perception.embedding')").fetchone() == (None,)
    assert store.execute("SELECT count(*) FROM pg_extension WHERE extname = 'vector'").fetchone() == (0,)


def test_the_main_track_then_this_one_leave_both_schemas(own_database_url: str) -> None:
    migrate_main(own_database_url)
    assert migrate(own_database_url) == [m.name for m in load_migrations()]
    with psycopg.connect(own_database_url) as conn:
        assert conn.execute("SELECT count(*) FROM public.schema_migrations").fetchone() != (0,)
        assert conn.execute("SELECT count(*) FROM perception.schema_migrations").fetchone() == (
            latest_version(),
        )


def test_a_changed_applied_migration_is_refused(store: psycopg.Connection, own_database_url: str) -> None:
    store.execute("UPDATE perception.schema_migrations SET checksum = 'tampered' WHERE version = 1")
    with pytest.raises(MigrationError, match="changed after it was applied"):
        migrate(own_database_url)


def test_a_history_from_elsewhere_is_refused(store: psycopg.Connection, own_database_url: str) -> None:
    unknown = latest_version() + 1  # a version this track does not have
    store.execute(
        "INSERT INTO perception.schema_migrations (version, name, checksum) VALUES (%s, %s, 'x')",
        (unknown, f"{unknown:04d}_x.sql"),
    )
    with pytest.raises(MigrationError, match="another schema history"):
        migrate(own_database_url)


@pytest.mark.parametrize(
    ("files", "error"),
    [
        (["0001_store.sql", "0003_skipped.sql"], "without gaps"),
        (["0002_no_first.sql"], "without gaps"),
        (["0001_store.sql", "0002_Bad-Name.sql"], "bad migration file name"),
    ],
)
def test_a_gap_or_a_bad_name_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: list[str], error: str
) -> None:
    folder = tmp_path / "migrations"
    folder.mkdir()
    for name in files:
        (folder / name).write_text("SELECT 1;")
    monkeypatch.setattr(runner.resources, "files", lambda _package: tmp_path)
    with pytest.raises(MigrationError, match=error):
        load_migrations()


def test_a_later_migration_runs_once_and_a_failed_one_leaves_nothing(
    own_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = load_migrations()
    migrate(own_database_url)
    n = len(first)
    later = runner.Migration(
        n + 1, f"{n + 1:04d}_example.sql", "CREATE TABLE perception.example_later (id int);"
    )
    monkeypatch.setattr(runner, "load_migrations", lambda: [*first, later])
    assert migrate(own_database_url) == [later.name]
    assert migrate(own_database_url) == []
    broken = runner.Migration(
        n + 2, f"{n + 2:04d}_broken.sql", "CREATE TABLE perception.half_made (id int); SELECT 1 / 0;"
    )
    monkeypatch.setattr(runner, "load_migrations", lambda: [*first, later, broken])
    with pytest.raises(psycopg.errors.DivisionByZero):
        migrate(own_database_url)
    with psycopg.connect(own_database_url) as conn:
        assert sorted(applied_versions(conn)) == list(range(1, n + 2))
        assert conn.execute("SELECT to_regclass('perception.half_made')").fetchone() == (None,)


def _close(conn: psycopg.Connection, table: str, key: str, value: uuid.UUID) -> None:
    conn.execute(
        sql.SQL("UPDATE perception.{} SET sys = tstzrange(lower(sys), now()) WHERE {} = %s").format(
            sql.Identifier(table), sql.Identifier(key)
        ),
        (value,),
    )


def test_the_guard_lets_a_current_version_close_and_refuses_the_rest(store: psycopg.Connection) -> None:
    a, b = _node(store), _node(store)
    edge_id = _uid()
    store.execute(
        "INSERT INTO perception.edge (edge_id, ver, from_id, to_id, type, made_by, grade, op_id) "
        "VALUES (%s, 1, %s, %s, 'related_to', 'model', 'hypothesis', %s)",
        (edge_id, a, b, _uid()),
    )
    # a rewrite of a current version (not a close) is refused
    with pytest.raises(psycopg.errors.RaiseException, match="a version can only be closed"):
        store.execute("UPDATE perception.edge SET grade = 'corroborated' WHERE edge_id = %s", (edge_id,))
    # closing it is allowed (the same row, only sys changes)
    _close(store, "edge", "edge_id", edge_id)
    # a closed version is never updated again
    with pytest.raises(psycopg.errors.RaiseException, match="a version can only be closed"):
        _close(store, "edge", "edge_id", edge_id)
    with pytest.raises(psycopg.errors.RaiseException, match="a version can only be closed"):
        store.execute("UPDATE perception.edge SET grade = 'corroborated' WHERE edge_id = %s", (edge_id,))


def test_the_guard_covers_facets_too(store: psycopg.Connection) -> None:
    facet_id = _facet(store, _node(store), "k1", strength="name")
    with pytest.raises(psycopg.errors.RaiseException, match="a version can only be closed"):
        store.execute("UPDATE perception.facet SET value_norm = 'k2' WHERE id = %s", (facet_id,))
    _close(store, "facet", "id", facet_id)
    with pytest.raises(psycopg.errors.RaiseException, match="a version can only be closed"):
        store.execute("UPDATE perception.facet SET value_shown = 'x' WHERE id = %s", (facet_id,))


def test_a_delete_is_refused_outside_erasure_and_allowed_inside_it(store: psycopg.Connection) -> None:
    a, b = _node(store), _node(store)
    _edge(store, a, b, "hypothesis", None)
    facet_id = _facet(store, a, "k1")
    for statement in ("DELETE FROM perception.edge", "DELETE FROM perception.facet"):
        with pytest.raises(psycopg.errors.RaiseException, match="only erasure deletes a version"):
            store.execute(statement.encode())
    with store.transaction():
        store.execute("SET LOCAL perception.erasing = on")
        assert store.execute("DELETE FROM perception.edge").rowcount == 1
        assert store.execute("DELETE FROM perception.facet WHERE id = %s", (facet_id,)).rowcount == 1
    # the setting was local to that transaction
    assert store.execute("SELECT current_setting('perception.erasing', true)").fetchone() in {(None,), ("",)}
    _facet(store, a, "k2")
    with pytest.raises(psycopg.errors.RaiseException, match="only erasure deletes a version"):
        store.execute("DELETE FROM perception.facet")


def test_one_live_holder_per_hard_key(store: psycopg.Connection) -> None:
    a, b = _node(store), _node(store)
    first = _facet(store, a, "IT00X")
    with pytest.raises(psycopg.errors.UniqueViolation):
        _facet(store, b, "IT00X")
    _facet(store, b, "IT00Y")  # another value
    # not a key: any number of holders
    _facet(store, a, "shared", strength="name")
    _facet(store, b, "shared", strength="name")
    # once the holder's version is closed, the key is free
    _close(store, "facet", "id", first)
    _facet(store, b, "IT00X")


def test_the_edge_grade_matches_its_confirmer(store: psycopg.Connection) -> None:
    a, b = _node(store), _node(store)
    _edge(store, a, b, "confirmed", "owner")
    _edge(store, a, b, "confirmed", "key")
    _edge(store, a, b, "hypothesis", None)
    for grade, by in (("confirmed", None), ("hypothesis", "owner"), ("corroborated", "key")):
        with pytest.raises(psycopg.errors.CheckViolation):
            _edge(store, a, b, grade, by)


def test_an_edge_never_joins_a_node_to_itself(store: psycopg.Connection) -> None:
    a = _node(store)
    with pytest.raises(psycopg.errors.CheckViolation):
        _edge(store, a, a, "hypothesis", None)


def test_the_observation_carries_a_channel_and_a_personal_or_work_class(store: psycopg.Connection) -> None:
    _insert_observation(store, *_observation_args("imap_owned", "personal", "m1"))
    _insert_observation(store, *_observation_args("ms_graph", "work", "m2"))
    with pytest.raises(psycopg.errors.CheckViolation):
        _insert_observation(store, *_observation_args("imap_owned", "other", "m3"))
    with pytest.raises(psycopg.errors.NotNullViolation):
        _insert_observation(store, *_observation_args(None, "personal", "m4"))  # type: ignore[arg-type]
    with pytest.raises(psycopg.errors.NotNullViolation):
        _insert_observation(store, *_observation_args("imap_owned", None, "m5"))  # type: ignore[arg-type]


def test_erasure_by_channel_can_use_its_index(store: psycopg.Connection) -> None:
    indexes = [r[0] for r in store.execute("SELECT indexdef FROM pg_indexes WHERE indexname = 'obs_channel'")]
    assert indexes and "(channel, account_class)" in indexes[0]


def test_every_user_data_column_says_so(store: psycopg.Connection) -> None:
    wanted = {
        ("observation", "actor_name"), ("part", "body"), ("part", "name_shown"), ("support", "quote"),
        ("facet", "value_shown"), ("edge", "reason"), ("edge", "label"), ("description", "value"),
        ("model_output", "output"),
    }  # fmt: skip
    rows = store.execute(
        "SELECT c.relname, a.attname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'perception' AND a.attnum > 0 "
        "AND col_description(c.oid, a.attnum) = 'user data: purged by retention'"
    ).fetchall()
    assert {(r[0], r[1]) for r in rows} == wanted


def test_change_log_refuses_update_and_delete_for_a_role_that_is_not_the_owner(
    store: psycopg.Connection, own_database_url: str
) -> None:
    role = "perc_ddl_probe_" + uuid.uuid4().hex[:8]
    # an obviously fake password, made at run time (CI's Postgres asks every role for one; a trust-auth
    # cluster ignores it)
    password = "-".join(("fake", "probe", uuid.uuid4().hex))
    store.execute(
        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role), sql.Literal(password))
    )
    try:
        store.execute(
            "INSERT INTO perception.change_log (op_id, actor, op) VALUES (%s, 'code', 'ingest')", (_uid(),)
        )
        store.execute(sql.SQL("GRANT USAGE ON SCHEMA perception TO {}").format(sql.Identifier(role)))
        store.execute(
            sql.SQL("GRANT SELECT, INSERT ON perception.change_log TO {}").format(sql.Identifier(role))
        )
        role_url = make_conninfo(own_database_url, user=role, password=password)
        with psycopg.connect(role_url, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO perception.change_log (op_id, actor, op) VALUES (%s, 'code', 'ingest')",
                (_uid(),),
            )
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("UPDATE perception.change_log SET op = 'x'")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("DELETE FROM perception.change_log")
        # even a role holding every other grant gets nothing from PUBLIC
        public = store.execute(
            "SELECT count(*) FROM aclexplode((SELECT relacl FROM pg_class "
            "WHERE oid = 'perception.change_log'::regclass)) x WHERE x.grantee = 0 "
            "AND x.privilege_type IN ('UPDATE', 'DELETE')"
        ).fetchone()
        assert public == (0,)
    finally:
        store.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
        store.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


if __name__ == "__main__":  # regenerate the expected schema from a migrated database
    with psycopg.connect(sys.argv[1]) as conn:
        EXPECTED.write_text("\n".join(schema_fingerprint(conn)) + "\n")


class _Lingering:
    """A stand-in admin connection whose drop meets a lingering session `busy` times, then succeeds."""

    def __init__(self, busy: int, error: type[Exception] = psycopg.errors.ObjectInUse) -> None:
        self.busy, self.error, self.calls = busy, error, 0

    def execute(self, _stmt: object) -> None:
        self.calls += 1
        if self.calls <= self.busy:
            raise self.error("1 other session")


def test_the_fixtures_drop_retries_only_while_another_session_lingers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The perception fixtures' teardown (`conftest.drop_database`): `WITH (FORCE)` gives up when a
    terminated backend has not exited within about 5 s; the drop is tried again on `ObjectInUse` only."""
    from tests import conftest

    monkeypatch.setattr(conftest, "DROP_BACKOFF_S", 0.0)
    slow = _Lingering(2)
    drop_database(cast(psycopg.Connection, slow), "pisa_x")
    assert slow.calls == 3
    stuck = _Lingering(conftest.DROP_ATTEMPTS)
    with pytest.raises(psycopg.errors.ObjectInUse):
        drop_database(cast(psycopg.Connection, stuck), "pisa_x")
    assert stuck.calls == conftest.DROP_ATTEMPTS
    other = _Lingering(1, psycopg.errors.InsufficientPrivilege)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        drop_database(cast(psycopg.Connection, other), "pisa_x")
    assert other.calls == 1
