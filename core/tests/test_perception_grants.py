"""The two-role deployment: the application role reads and writes schema `perception`.

deploy/postgres/init makes the roles and their default privileges in schema `public`, once, on an empty
volume. The `perception` schema does not exist then (the migration track makes it), so no default reaches it:
the track's own migration grants to the roles, run by the migration role that owns the schema. This test
builds the deployment the way the init script does (its own SQL, read from the file), migrates both tracks as
`pisa_migrate`, and asks `pisa_app` and `pisa_readonly` what they can do.
"""

import re
import uuid
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from pisa.db.migrate import migrate as migrate_main
from pisa.perception.store.migrate import migrate as migrate_perception
from tests.conftest import drop_database

INIT = Path(__file__).resolve().parents[2] / "deploy" / "postgres" / "init" / "01-roles.sh"
ROLES = ("pisa_migrate", "pisa_app", "pisa_readonly")


def _init_sql_for_the_database() -> str:
    """The init script's second heredoc: what it runs inside the `pisa` database as the superuser."""
    text = INIT.read_text()
    match = re.search(r"--dbname pisa <<'SQL'\n(.*?)\nSQL\n", text, re.S)
    assert match, "deploy/postgres/init/01-roles.sh no longer has its in-database block"
    return match.group(1)


def prepare_roles(lock: psycopg.Connection, password: str) -> list[str]:
    """Every role of ROLES exists with `password` and the login state this fixture expects (`pisa_readonly`
    NOLOGIN: its test makes it LOGIN), whether this made it or a run before it left it (the cluster's roles
    outlive a test): a role already there has its password and login set, and its own settings reset. Returns
    the roles it made, which the caller drops. The caller holds the roles' advisory lock."""
    have = {
        r[0] for r in lock.execute("SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)", (list(ROLES),))
    }
    made: list[str] = []
    for role in ROLES:
        login = sql.SQL("NOLOGIN" if role == "pisa_readonly" else "LOGIN")
        if role in have:
            lock.execute(
                sql.SQL("ALTER ROLE {} {} PASSWORD {}").format(
                    sql.Identifier(role), login, sql.Literal(password)
                )
            )
            lock.execute(sql.SQL("ALTER ROLE {} RESET ALL").format(sql.Identifier(role)))
        else:
            lock.execute(
                sql.SQL("CREATE ROLE {} {} PASSWORD {}").format(
                    sql.Identifier(role), login, sql.Literal(password)
                )
            )
            made.append(role)
    return made


def drop_roles(lock: psycopg.Connection, roles: list[str]) -> None:
    """Drops each of `roles`; one that will not drop does not keep the others from it (the next fixture would
    find them with a password it does not know). What a role still owns or holds a privilege on, in any
    database, is dropped first. The first error is raised once every role has been tried."""
    first: Exception | None = None
    for role in roles:
        try:
            _drop_role(lock, role)
        except Exception as error:
            first = first or error
    if first is not None:
        raise first


def _drop_role(lock: psycopg.Connection, role: str) -> None:
    # Another worker's migrations can grant to the role between the scan and the drop (CI and the 0.1.23
    # suite: "34 objects in database pisa_test_gw3_overdue"): scan again, a few times, before giving up.
    for attempt in range(5):
        _drop_owned_everywhere(lock, role)
        try:
            lock.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
        except psycopg.errors.DependentObjectsStillExist:
            if attempt == 4:
                raise
            continue
        return


def _drop_owned_everywhere(lock: psycopg.Connection, role: str) -> None:
    ident = sql.Identifier(role)
    databases = [
        r[0]
        for r in lock.execute(
            "SELECT DISTINCT d.datname FROM pg_shdepend s JOIN pg_database d ON d.oid = s.dbid "
            "JOIN pg_roles r ON r.oid = s.refobjid WHERE r.rolname = %s AND d.datallowconn",
            (role,),
        )
    ]
    for database in databases:
        there_url = make_conninfo(lock.info.dsn, dbname=database, password=lock.info.password)
        try:
            there = psycopg.connect(there_url, autocommit=True)
        except psycopg.OperationalError:
            # another worker dropped its own test database meanwhile (CI on 0.1.22): nothing is left there
            if lock.execute("SELECT 1 FROM pg_database WHERE datname = %s", (database,)).fetchone():
                raise
            continue
        with there:
            there.execute(sql.SQL("DROP OWNED BY {}").format(ident))


@pytest.fixture
def two_roles(test_database_url: str) -> Iterator[str]:
    """An empty database owned by `pisa_migrate`, the init script's grants applied: its URL as the superuser.
    The roles are the cluster's: one test at a time makes them (an advisory lock) and drops those it made."""
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_grants"
    password = "-".join(("fake", "role", uuid.uuid4().hex))  # CI's cluster asks every role for one
    url = urlunparse(parsed._replace(path=f"/{name}"))
    with psycopg.connect(admin, autocommit=True) as lock:
        lock.execute("SELECT pg_advisory_lock(hashtext('pisa_test_roles'))")
        made: list[str] = []
        try:
            made = prepare_roles(lock, password)
            drop_database(lock, name)
            lock.execute(sql.SQL("CREATE DATABASE {} OWNER pisa_migrate").format(sql.Identifier(name)))
            with psycopg.connect(url, autocommit=True) as conn:
                conn.execute(_init_sql_for_the_database().encode())
            yield make_conninfo(url, password=password)
        finally:
            try:
                drop_database(lock, name)
            finally:
                try:
                    drop_roles(lock, made)
                finally:
                    lock.execute("SELECT pg_advisory_unlock(hashtext('pisa_test_roles'))")


def _superuser(deployed: str, test_database_url: str) -> psycopg.Connection:
    """The cluster's own role (the one the tests' database URL names, with its password) in `deployed`'s
    database: `deployed` carries the application roles' password, which is not this role's."""
    database = conninfo_to_dict(deployed)["dbname"]
    parsed = urlparse(test_database_url)
    return psycopg.connect(urlunparse(parsed._replace(path=f"/{database}")), autocommit=True)


def _as(url: str, user: str) -> psycopg.Connection:
    return psycopg.connect(make_conninfo(url, user=user), autocommit=True)


@pytest.fixture
def deployed(two_roles: str) -> str:
    """Both tracks applied as `pisa_migrate`, the way `pisa migrate` runs in the deployment."""
    as_migrate = make_conninfo(two_roles, user="pisa_migrate")
    migrate_main(as_migrate)
    migrate_perception(as_migrate)
    return two_roles


def _tables(conn: psycopg.Connection) -> list[str]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'perception' AND c.relkind IN ('r', 'v') ORDER BY 1"
        )
    ]


def test_the_application_role_reads_and_writes_every_table_of_the_perception_schema(deployed: str) -> None:
    with _as(deployed, "pisa_app") as app:
        assert app.execute("SELECT has_schema_privilege('perception', 'USAGE')").fetchone() == (True,)
        tables = _tables(app)
        assert "observation" in tables and "change_log" in tables
        wanted = ("SELECT", "INSERT", "UPDATE", "DELETE")
        for table in tables:
            for privilege in wanted:
                if table == "change_log" and privilege == "UPDATE":
                    continue  # append-only: the journal is never updated (the erase of the family deletes it)
                if privilege != "SELECT" and table == "same_capture":
                    continue  # a view
                granted = app.execute(
                    "SELECT has_table_privilege(%s, %s)", (f"perception.{table}", privilege)
                ).fetchone()
                assert granted == (True,), f"pisa_app lacks {privilege} on perception.{table}"
        app.execute("SELECT count(*) FROM perception.observation").fetchone()
        app.execute(
            "INSERT INTO perception.change_log (op_id, actor, op) VALUES (%s, 'code', 'ingest')",
            (uuid.uuid4(),),
        )
        assert app.execute("SELECT count(*) FROM perception.change_log").fetchone() == (1,)


def test_the_journal_is_never_updated_by_the_application_role_but_the_family_erase_may_empty_it(
    deployed: str,
) -> None:
    """`erase_all` ends with `DELETE FROM perception.change_log` (the `perception` family): the application
    role needs DELETE on the journal, and nothing more than that."""
    with _as(deployed, "pisa_app") as app:
        app.execute(
            "INSERT INTO perception.change_log (op_id, actor, op) VALUES (%s, 'code', 'ingest')",
            (uuid.uuid4(),),
        )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            app.execute("UPDATE perception.change_log SET op = 'x'")
        app.execute("DELETE FROM perception.change_log")
        assert app.execute("SELECT count(*) FROM perception.change_log").fetchone() == (0,)


def test_the_application_role_runs_the_family_erase_over_a_store_with_data(
    deployed: str, tmp_path: Path, test_database_url: str
) -> None:
    """Not only the grants: `erase_all`, run as `pisa_app`, empties a store with an order and its journal."""
    from pisa.perception.store import erase as eraser
    from pisa.perception.store.blobs import BlobStore
    from tests.perception_examples import FAKE_ROOT_SECRET
    from tests.test_perception_copass import TYPES
    from tests.test_perception_expectations import ordered

    blobs = BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)
    with _superuser(deployed, test_database_url) as owner:
        ordered(owner, blobs)
        assert owner.execute("SELECT count(*) FROM perception.change_log").fetchone() != (0,)
    with _as(deployed, "pisa_app") as app:
        done = eraser.erase_all(app, types=TYPES, rule="strict", blobs=blobs)
        assert done.observations == 1
        assert app.execute("SELECT count(*) FROM perception.change_log").fetchone() == (0,)
        assert app.execute("SELECT count(*) FROM perception.node").fetchone() == (0,)


def test_the_application_role_may_use_the_perception_sequences(deployed: str) -> None:
    with _as(deployed, "pisa_app") as app:
        seqs = app.execute(
            "SELECT c.oid::regclass::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'perception' AND c.relkind = 'S'"
        ).fetchall()
        assert seqs
        for (seq,) in seqs:
            assert app.execute("SELECT has_sequence_privilege(%s, 'USAGE, SELECT')", (seq,)).fetchone() == (
                True,
            )


def test_the_read_only_role_reads_and_changes_nothing(deployed: str, test_database_url: str) -> None:
    with _superuser(deployed, test_database_url) as admin:
        admin.execute("ALTER ROLE pisa_readonly LOGIN")
    with _as(deployed, "pisa_readonly") as ro:
        assert ro.execute("SELECT count(*) FROM perception.observation").fetchone() == (0,)
        for privilege in ("INSERT", "UPDATE", "DELETE"):  # the role's sessions are read-only anyway
            granted = ro.execute("SELECT has_table_privilege('perception.change_log', %s)", (privilege,))
            assert granted.fetchone() == (False,)


def test_a_table_a_later_migration_adds_reaches_the_application_role_too(deployed: str) -> None:
    with _as(deployed, "pisa_migrate") as owner:
        owner.execute("CREATE TABLE perception.later_probe (id int PRIMARY KEY)")
    with _as(deployed, "pisa_app") as app:
        app.execute("INSERT INTO perception.later_probe VALUES (1)")
        assert app.execute("SELECT count(*) FROM perception.later_probe").fetchone() == (1,)
        app.execute("DELETE FROM perception.later_probe")


def test_a_single_role_deployment_migrates_with_no_application_role(test_database_url: str) -> None:
    """No `pisa_app` role (a developer's one-user database): the grants are skipped, not an error."""
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_solo"
    url = urlunparse(parsed._replace(path=f"/{name}"))
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute("SELECT pg_advisory_lock(hashtext('pisa_test_roles'))")  # the roles are not there now
        try:
            if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = 'pisa_app'").fetchone():
                pytest.skip("the cluster has a pisa_app role of its own")
            drop_database(conn, name)
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            try:
                migrate_main(url)
                assert migrate_perception(url)
            finally:
                drop_database(conn, name)
        finally:
            conn.execute("SELECT pg_advisory_unlock(hashtext('pisa_test_roles'))")


def test_the_application_role_runs_the_live_loops_own_tables_and_the_plan_caches_age_column(
    deployed: str,
) -> None:
    """Migration 0024's tables `perception.live` and `perception.intake`, and `model_output.kept_at`: the role
    the server runs as turns reading on and off, queues a mail, keeps a plan, ages it and deletes it."""
    from datetime import UTC, datetime

    from pisa.perception.live import state as optin

    now = datetime(2026, 12, 3, 9, tzinfo=UTC)
    with _as(deployed, "pisa_app") as app:
        for table in ("live", "intake", "model_output"):
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                granted = app.execute(
                    "SELECT has_table_privilege(%s, %s)", (f"perception.{table}", privilege)
                ).fetchone()
                assert granted == (True,), f"pisa_app lacks {privilege} on perception.{table}"
        for column in ("kept_at", "output"):
            for privilege in ("SELECT", "INSERT", "UPDATE"):
                granted = app.execute(
                    "SELECT has_column_privilege('perception.model_output', %s, %s)", (column, privilege)
                ).fetchone()
                assert granted == (True,), f"pisa_app lacks {privilege} on model_output.{column}"
        optin.set_on(app, now)
        assert optin.read_state(app).enabled
        app.execute(
            "INSERT INTO perception.intake (sense, source_ref, sent_at, enqueued_at, state) "
            "VALUES ('mail', 'g1', %s, %s, 'pending')",
            (now, now),
        )
        app.execute("UPDATE perception.intake SET state = 'skipped', code = 'gone' WHERE source_ref = 'g1'")
        app.execute(
            "INSERT INTO perception.model_output (input_sha, prompt_version, slot, output) "
            "VALUES (%s, 'live1', 'perception.extract', '{}'::jsonb)",
            (b"\x01" * 32,),
        )
        app.execute("UPDATE perception.model_output SET kept_at = %s", (now,))
        app.execute("DELETE FROM perception.model_output WHERE kept_at < now()")
        app.execute("DELETE FROM perception.intake")
        optin.set_off(app, now)
        assert not optin.read_state(app).enabled


def test_roles_a_run_before_left_behind_get_this_fixtures_password_and_login_and_still_drop(
    test_database_url: str,
) -> None:
    """The cluster's roles outlive a test: one a run before left (killed, or its drop failed) has another
    password, a login this fixture does not expect, and owns something in another database. The setup takes
    all of that back and the drop leaves none behind."""
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    other = parsed.path.lstrip("/") + "_leftover"
    old, new = "-".join(("fake", "old", uuid.uuid4().hex)), "-".join(("fake", "new", uuid.uuid4().hex))
    with psycopg.connect(admin, autocommit=True) as lock:
        lock.execute("SELECT pg_advisory_lock(hashtext('pisa_test_roles'))")
        try:
            for role in ROLES:
                lock.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
                lock.execute(
                    sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role), sql.Literal(old))
                )
            drop_database(lock, other)
            lock.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(other)))
            with psycopg.connect(make_conninfo(admin, dbname=other), autocommit=True) as conn:
                conn.execute("CREATE TABLE owned_by_app (id int)")
                conn.execute("ALTER TABLE owned_by_app OWNER TO pisa_app")
            assert prepare_roles(lock, new) == []  # all three were there
            flags = dict(
                lock.execute(
                    "SELECT rolname, rolcanlogin FROM pg_roles WHERE rolname = ANY(%s)", (list(ROLES),)
                )
            )
            assert flags == {"pisa_migrate": True, "pisa_app": True, "pisa_readonly": False}
            lock.execute("ALTER ROLE pisa_readonly LOGIN")  # what the read-only test does
            for role in ROLES:
                with psycopg.connect(make_conninfo(admin, user=role, password=new)) as conn:
                    assert conn.execute("SELECT current_user").fetchone() == (role,)
            drop_roles(lock, list(ROLES))  # pisa_app owns a table in `other`: dropped with it
            assert not lock.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = ANY(%s)", (list(ROLES),)
            ).fetchall()
        finally:
            try:
                drop_database(lock, other)
            finally:
                drop_roles(
                    lock,
                    [
                        r
                        for r in ROLES
                        if lock.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (r,)).fetchone()
                    ],
                )
                lock.execute("SELECT pg_advisory_unlock(hashtext('pisa_test_roles'))")


def test_a_role_drops_even_when_a_database_it_held_something_in_is_dropped_meanwhile(
    test_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CI on 0.1.22: another worker dropped its own test database while this fixture walked every database
    where its role held something; the walk then failed to connect to it. A database gone meanwhile is
    skipped."""
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    role = "pisa_test_race_" + uuid.uuid4().hex[:8]
    gone = parsed.path.lstrip("/") + "_race"
    with psycopg.connect(admin, autocommit=True) as lock:
        drop_database(lock, gone)
        lock.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(role)))
        lock.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(gone)))
        there = urlunparse(parsed._replace(path=f"/{gone}"))
        with psycopg.connect(there, autocommit=True) as conn:
            conn.execute(sql.SQL("CREATE TABLE held (id int)"))
            conn.execute(sql.SQL("ALTER TABLE held OWNER TO {}").format(sql.Identifier(role)))
        connect = psycopg.connect

        def racing(conninfo: str, **kwargs: object) -> psycopg.Connection:
            if conninfo_to_dict(conninfo).get("dbname") == gone:
                drop_database(lock, gone)  # the other worker finishes first
            return connect(conninfo, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(psycopg, "connect", racing)
        try:
            drop_roles(lock, [role])
        finally:
            monkeypatch.setattr(psycopg, "connect", connect)
            drop_database(lock, gone)
            lock.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
        assert lock.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone() is None
