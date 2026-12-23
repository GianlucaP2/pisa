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
from typing import Any, cast
from urllib.parse import urlparse, urlunparse

import httpx
import psycopg
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.types.json import Jsonb

from pisa.api.app import create_app
from pisa.db import migrate as runner
from pisa.db.migrate import Migration, load_migrations, migrate
from pisa.services.approvals import Outcome
from pisa.services.runtime import Runtime
from tests.app_attest_fake import FakeApple
from tests.conftest import choose_test_models, device_key, session_for
from tests.phone_signing import challenge, new_key, sign
from tests.test_migrate import at_migration
from tests.test_signing_policy import attest_body, auth, erase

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
    conn.execute(
        "INSERT INTO conversations (id, device_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
        (uuid.UUID(int=0x3000), DEVICE),
    )


def _message(i: int, row: dict[str, Any]) -> dict[str, Any]:
    return {"conversation_id": uuid.UUID(int=0x3000), "content": f"message {i}", "lang": "it-IT", **row}


PLACE = uuid.UUID("00000000-0000-4000-8000-000000000002")


def _place(conn: psycopg.Connection) -> None:
    conn.execute(
        "INSERT INTO places (id, name, created_at, updated_at) VALUES (%s, 'Posto', %s, %s) "
        "ON CONFLICT DO NOTHING",
        (PLACE, NOW, NOW),
    )


def _place_cache(i: int, row: dict[str, Any]) -> dict[str, Any]:
    # another provider's: 0048 removes Google's (its own test), so the count after the upgrade holds
    return {
        "place_id": PLACE,
        "provider": "osm",
        "content": Jsonb({}),
        "fetched_at": NOW,
        "expires_at": NOW + timedelta(hours=24),
        **row,
    }


def _places(i: int, row: dict[str, Any]) -> dict[str, Any]:
    # every coords_source; Google's (0048 clears their name and address) beside the others
    source = row.get("coords_source")
    return {
        "id": uuid.UUID(int=0x4000 + i), "name": f"Posto {i}", "address": f"Via Esempio {i}, Roma",
        "lat": 41.9, "lon": 12.5, "created_at": NOW, "updated_at": NOW,
        "google_place_id": f"ChIJesempio{i:04d}" if source in ("google", "apple") else None,
        "apple_id": f"I{i:04d}" if source == "apple" else None,
        "osm_id": f"node/{i}" if source == "osm" else None,
        **row,
    }  # fmt: skip


def _place_insight(i: int, row: dict[str, Any]) -> dict[str, Any]:
    # a place with no Google id: 0050 removes Google's (its own test), so the count after the upgrade holds
    return {
        "id": uuid.UUID(int=0x5000 + i), "place_id": PLACE, "question": None,
        "summary": "Una terrazza sul canale, dicono le guide.", "facts": Jsonb([]),
        "sources": Jsonb([{"title": "Guida", "url": "https://example.com/guida"}]),
        "created_at": NOW, "expires_at": NOW + timedelta(days=30), **row,
    }  # fmt: skip


def _place_note(i: int, row: dict[str, Any]) -> dict[str, Any]:
    # 0050 lets its position be empty: a note on a place keeps what it had
    return {
        "id": uuid.UUID(int=0x6000 + i), "text": "prendere il pane", "lat": 41.9, "lon": 12.5,
        "radius_m": 150,
        "place_name": "Posto", "place_id": PLACE, "created_at": NOW, **row,
    }  # fmt: skip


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


def _llm_call(i: int, row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": uuid.UUID(int=0x2000 + i),
        "slot": "chat.conversation",
        "model_ref": "openai:x",
        "reserved_eur": 0,
        "price_known": True,
        "trace_id": f"trace-{i}",
        **row,
    }


# Every table a later migration touches: its required columns; the test cycles each CHECK enum column through
# every value the previous release allowed.
def _email(i: int, row: dict[str, Any]) -> dict[str, Any]:
    return {"id": f"gm-{i}", "thread_id": f"th-{i}", "sent_at": NOW - timedelta(days=1), **row}


def _app_settings(i: int, row: dict[str, Any]) -> dict[str, Any]:
    # a place order as 0.1.17 allowed it: 0051 takes Apple out of it
    return {
        "key": "settings", "value": Jsonb({"places": {"search": ["apple", "google"], "routes": ["apple"]}}),
        **row,
    }  # fmt: skip


def _server_secret(i: int, row: dict[str, Any]) -> dict[str, Any]:
    # another secret than Apple Maps' (0051 deletes `maps`, its own test): the count after the upgrade holds
    return {"name": "apns", "ciphertext": b"sealed", "meta": Jsonb({"key_id": "ABCDE12345"}), **row}


def _place_provider(i: int, row: dict[str, Any]) -> dict[str, Any]:
    return {"set_at": NOW, **row}


def _google_prompt(i: int, row: dict[str, Any]) -> dict[str, Any]:
    recheck = {"recheck": True}
    return {"id": uuid.UUID(int=0x5000 + i), "prompt": Jsonb(recheck), "created_at": NOW, **row}


def _saved_approval(i: int, row: dict[str, Any]) -> dict[str, Any]:
    # the one-row-per-product shape: a saved read's tool, or a pause naming none
    return {"tool": "search_threads" if row["product"] == "gmail" else None, "paused_at": NOW, **row}


SEEDS: dict[str, Callable[[int, dict[str, Any]], dict[str, Any]]] = {
    "app_settings": _app_settings,
    "approvals": _approval,
    "google_prompts": _google_prompt,
    "google_saved_approvals": _saved_approval,
    "phone_keys": _phone_key,
    "phone_challenges": _challenge,
    "google_ai_tier_log": _tier_log,
    "llm_calls": _llm_call,
    "email_messages": _email,
    "messages": _message,
    "place_cache": _place_cache,
    "place_insights": _place_insight,
    "place_notes": _place_note,
    "places": _places,
    "place_providers": _place_provider,
    "server_secrets": _server_secret,
}
# what a later migration deletes of the seed, by table: the count after the upgrade is the seed's less these
GONE = {"place_providers": "provider = 'apple'"}  # 0051: no Apple Maps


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
    _place(conn)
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
        # what is in the table (the place `_place` made too) less what a later migration deletes of it, so the
        # upgrade's count is checked against it
        counts[table] = conn.execute(
            sql.SQL("SELECT count(*) FROM {} WHERE NOT ({})").format(
                sql.Identifier(table),
                sql.SQL(GONE.get(table, "false")),  # pyright: ignore[reportArgumentType]
            )
        ).fetchone()[0]  # type: ignore[index]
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
    return [*cols, *((rel, name, at_migration(text), valid) for rel, name, text, valid in cons)]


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


# --- a phone with a Face ID key from before 0.1.10 (0.1.12) ---------------------------------------------
# 0.1.10's migration left every Face ID key `biometric`, `proof = 'migrated'`; the app (build 74) registers a
# new key with App Attest only and no vouch, which the first-key rule refused (403) once any such key existed.
def _device_row(conn: psycopg.Connection, name: str, platform: str, created: datetime) -> tuple[str, Any]:
    key = device_key()
    der = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    device_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO devices (id, name, platform, created_at, paired_via, device_key) "
        "VALUES (%s, %s, %s, %s, 'host', %s)",
        (device_id, name, platform, created, der),
    )
    return device_id, key


def test_a_phone_with_a_face_id_key_registers_its_new_key_after_the_upgrade(
    own_url: str, monkeypatch: pytest.MonkeyPatch, app_settings: Any, fake_models: Any, clock: Any
) -> None:
    """The ten rows of the lockout (D-0112 section 4), on a v0.1.9 database migrated to head. Every row is
    checked and the failures listed together, so a base that fails shows which rows it fails."""
    failed: list[str] = []

    def check(row: int, what: str, ok: bool) -> None:
        if not ok:
            failed.append(f"{row}. {what}")

    created = clock.now - timedelta(days=30)
    _migrate_with(own_url, _through(PREVIOUS_RELEASE), monkeypatch)
    with psycopg.connect(own_url, autocommit=True) as conn:  # the database as 0.1.9 held it
        phone_id, phone_key = _device_row(conn, "iPhone", "ios", created)
        ipad_id, ipad_key = _device_row(conn, "iPad", "ios", created)
        cli_id, cli_key = _device_row(conn, "Laptop", "cli", created)
        face = (
            ec.generate_private_key(ec.SECP256R1())
            .public_key()
            .public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        )
        conn.execute(
            "INSERT INTO phone_keys (key_id, public_key, device_id, created_at, kind) "
            "VALUES ('face-id', %s, %s, %s, 'biometric')",
            (face, phone_id, created),
        )
    assert migrate(own_url) == [m.name for m in _later()]
    with psycopg.connect(own_url, autocommit=True) as conn:
        choose_test_models(conn)
        tokens = {d: session_for(conn, d, k) for d, k in ((phone_id, phone_key), (ipad_id, ipad_key),
                                                          (cli_id, cli_key))}  # fmt: skip

    def state(conn: psycopg.Connection) -> tuple[Any, ...]:
        return conn.execute("SELECT minimum, floors, version, pending_id FROM signing_policy").fetchone()  # type: ignore[return-value]

    async def factory(settings: Any) -> Runtime:
        transport = httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectError("off", request=r)))
        return await Runtime.start(settings, model_factory=fake_models, http_transport=transport, clock=clock)

    settings = app_settings.model_copy(update={"database_url": own_url})
    with (
        TestClient(create_app(settings, runtime_factory=factory)) as client,
        psycopg.connect(own_url, autocommit=True) as conn,
    ):
        runtime = cast(Any, client.app).state.runtime
        assert client.portal is not None
        runtime.conversations.hold_after_s = 60.0

        async def execute(payload: dict[str, Any]) -> Outcome:
            return Outcome("Added Lunch on Wednesday at 12:30.")

        async def verify(payload: dict[str, Any], outcome: Outcome) -> bool:
            return True

        runtime.approvals.register("calendar_create", execute, verify=verify)
        # 1. the migration's own state
        after_migration = state(conn)
        face_row = conn.execute("SELECT kind, proof FROM phone_keys WHERE key_id = 'face-id'").fetchone()
        check(1, "migrated policy and key",
              after_migration[0] == "presence" and after_migration[1]["keys"] == "presence"
              and after_migration[2] == 1 and face_row == ("biometric", "migrated"))  # fmt: skip
        # 2. before the phone registers: no vouchless key for the iPad, no vouch from the computer's key
        apple = FakeApple()
        _, body = attest_body(client, tokens[ipad_id], apple, "ipad-se")
        iPad_before = client.post("/v1/phone/keys", json=body, headers=auth(tokens[ipad_id]))
        _, public = new_key()
        c = challenge(client, auth(tokens[cli_id]), action="add_key", key_id="cli-p", public_key=public,
                      kind="presence")  # fmt: skip
        vouch = {"key_id": "cli-p", "public_key": public, "kind": "presence", "nonce": c["nonce"],
                 "signature": sign(cli_key, c["canonical"]), "signer_key_id": f"device-{cli_id}"}  # fmt: skip
        by_cli = client.post("/v1/phone/keys", json=vouch, headers=auth(tokens[cli_id]))
        check(
            2,
            "the iPad and the computer are refused",
            iPad_before.status_code == 403 and by_cli.status_code == 403,
        )
        # 3. the phone registers as build 74 does: App Attest only
        new, body = attest_body(client, tokens[phone_id], apple, "se")
        made = client.post("/v1/phone/keys", json=body, headers=auth(tokens[phone_id]))
        done = made.status_code == 201
        check(3, f"the phone's registration answers 201 presence/attest (got {made.status_code})",
              done and made.json()["kind"] == "presence" and made.json()["proof"] == "attest")  # fmt: skip
        # 4. its stored keys
        rows = conn.execute(
            "SELECT key_id, kind, proof FROM phone_keys WHERE device_id = %s", (phone_id,)
        ).fetchall()
        check(4, f"the phone holds exactly the new key (has {rows})", rows == [("se", "presence", "attest")])
        # 5. the new key signs: an erase, and an approval recorded with its kind
        signs = done and erase(client, tokens[phone_id], new, "se").status_code == 202
        if done:
            approvals = runtime.approvals
            view = client.portal.call(lambda: approvals.create(
                "calendar_create", "Add Lunch on Wednesday?", ["Wednesday 12:30"],
                {"calendar": "primary", "title": "Lunch", "start": "2026-10-21T12:30:00+02:00",
                 "lang": "en-US", "event": str(uuid.uuid4())},
                requires_biometric=True, device_id=uuid.UUID(phone_id), lang="en-US"))  # fmt: skip
            approval_id = str(view["id"])
            asked = challenge(client, auth(tokens[phone_id]), action="approval", approval_id=approval_id,
                              interrupt_id=f"int-{approval_id}")  # fmt: skip
            digest = asked["canonical"].split("digest=")[1].split("\n")[0]
            resumed = client.post(f"/v1/approvals/{approval_id}/resume", headers=auth(tokens[phone_id]),
                                  json={"decision": "approve", "auth": "biometric", "digest": digest,
                                        "nonce": asked["nonce"], "signature": sign(new, asked["canonical"]),
                                        "keyId": "se"})  # fmt: skip
            recorded = conn.execute("SELECT decided_auth, decided_key_kind FROM approvals WHERE id = %s",
                                    (uuid.UUID(approval_id),)).fetchone()  # fmt: skip
            signs = signs and resumed.status_code == 200 and recorded == ("signed", "presence")
        check(5, "the new key signs an erase and an approval", bool(signs))
        # 6. the policy as the migration left it
        after = state(conn)
        check(6, "the policy is untouched", after == after_migration)
        # 7. the strongest key the server holds
        strongest = client.get("/v1/signing/policy", headers=auth(tokens[phone_id])).json()[
            "strongest_enrolled"
        ]
        check(7, f"strongest_enrolled is presence (is {strongest})", strongest == "presence")
        # 8. every device was told, naming the phone
        told = [t for (t,) in conn.execute(
            "SELECT text FROM notifications WHERE device_id IS NULL").fetchall()]  # fmt: skip
        check(
            8, "a notice names the phone", any(phone_id in t and "precedente alla 0.1.10" in t for t in told)
        )
        # 9. a second vouchless attested key from the phone: refused, the door closed
        _, again = attest_body(client, tokens[phone_id], apple, "se-2")
        second = client.post("/v1/phone/keys", json=again, headers=auth(tokens[phone_id]))
        check(9, "a second attested key without a vouch is refused",
              second.status_code == 403
              and second.json()["error"]["code"] == "biometric_required")  # fmt: skip
        # 10. the iPad still needs a vouch, and gets it from the phone's new key
        if done:
            _, public = new_key()
            c = challenge(client, auth(tokens[ipad_id]), action="add_key", key_id="ipad-se2",
                          public_key=public, kind="presence")  # fmt: skip
            vouch = {"key_id": "ipad-se2", "public_key": public, "kind": "presence", "nonce": c["nonce"],
                     "signature": sign(new, c["canonical"]), "signer_key_id": "se"}  # fmt: skip
            vouched = client.post("/v1/phone/keys", json=vouch, headers=auth(tokens[ipad_id]))
            check(10, "the iPad is vouched for by the new key",
                  vouched.status_code == 201 and vouched.json()["proof"] == "vouch")  # fmt: skip
        else:
            check(10, "the iPad is vouched for by the new key", False)
    assert not failed, failed


# --- quiet hours: the default moved to 22:00 (0.1.12), with no migration ----------------------------------
def _quiet_hours(url: str) -> dict[str, str]:
    import asyncio

    from pisa.services import settings as settings_service

    async def go() -> dict[str, str]:
        async with await psycopg.AsyncConnection.connect(url, autocommit=True) as conn:
            return (await settings_service.load(conn, "en-US"))["quiet"]["hours"]

    return asyncio.run(go())


def test_a_previous_release_database_with_no_settings_row_reads_the_new_quiet_hours(
    own_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _migrate_with(own_url, _through(PREVIOUS_RELEASE), monkeypatch)
    migrate(own_url)
    with psycopg.connect(own_url, autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM app_settings WHERE key = 'settings'").fetchone() == (0,)
    assert _quiet_hours(own_url) == {"start": "22:00", "end": "07:00"}


def test_a_stored_quiet_span_is_unchanged_by_the_upgrade(
    own_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _migrate_with(own_url, _through(PREVIOUS_RELEASE), monkeypatch)
    with psycopg.connect(own_url, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES ('settings', %s)",
            (Jsonb({"quiet": {"hours": {"start": "23:15", "end": "06:45"}, "until": None}}),),
        )
    migrate(own_url)
    assert _quiet_hours(own_url) == {"start": "23:15", "end": "06:45"}


def test_0045_leaves_old_approved_rows_alone_and_refuses_an_unsigned_yes_under_a_recorded_policy(
    own_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PK-2: rows approved before the migration, unsigned, keep `decided_policy` NULL (their policy is
    unknown: nothing is asserted by a backfill) and the migration applies; once recorded, a policy above
    `device` refuses an approved row that is not signed."""
    _migrate_with(own_url, _through("0044_perception_budget.sql"), monkeypatch)
    with psycopg.connect(own_url, autocommit=True) as conn:
        _device(conn)
        for i, (status, auth) in enumerate([("approved", "tap"), ("done", "voice"), ("done", "signed")]):
            row = _approval(i, {"status": status, "decided_auth": auth})
            conn.execute(
                "INSERT INTO approvals (id, kind, summary, payload, created_at, expires_at, device_id, "
                "status, "
                "decided_auth) VALUES (%(id)s, %(kind)s, %(summary)s, %(payload)s, %(created_at)s, "
                "%(expires_at)s, %(device_id)s, %(status)s, %(decided_auth)s)",
                row,
            )
    assert "0045_decided_policy.sql" in migrate(own_url)
    with psycopg.connect(own_url, autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM approvals WHERE decided_policy IS NULL").fetchone() == (3,)
        for policy in ("presence", "biometric"):
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute("UPDATE approvals SET decided_policy = %s WHERE decided_auth = 'tap'", (policy,))
        conn.execute("UPDATE approvals SET decided_policy = 'presence' WHERE decided_auth = 'signed'")
        conn.execute("UPDATE approvals SET decided_policy = 'device' WHERE decided_auth = 'tap'")


def test_0046_keeps_old_mail_rows_with_null_threading_headers_and_indexes_the_message_id(
    own_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The threading headers are new nullable columns: a message synced before the migration keeps NULL in all
    three, and a later row can hold them (References as a list)."""
    _migrate_with(own_url, _through("0045_decided_policy.sql"), monkeypatch)
    with psycopg.connect(own_url, autocommit=True) as conn:
        for i in range(3):
            conn.execute(
                "INSERT INTO email_messages (id, thread_id, sent_at) VALUES (%s, %s, %s)",
                (f"old-{i}", f"th-{i}", NOW),
            )
    assert "0046_email_threading_headers.sql" in migrate(own_url)
    with psycopg.connect(own_url, autocommit=True) as conn:
        assert conn.execute(
            "SELECT count(*) FROM email_messages WHERE rfc_message_id IS NULL AND in_reply_to IS NULL "
            'AND "references" IS NULL'
        ).fetchone() == (3,)
        conn.execute(
            'INSERT INTO email_messages (id, thread_id, sent_at, rfc_message_id, in_reply_to, "references") '
            "VALUES ('new', 'th-n', %s, 'b@example.invalid', 'a@example.invalid', %s)",
            (NOW, ["a@example.invalid", "b@example.invalid"]),
        )
        indexes = [
            r[0]
            for r in conn.execute(
                "SELECT indexdef FROM pg_indexes WHERE tablename = 'email_messages'"
            ).fetchall()
        ]
        assert any("(rfc_message_id)" in d for d in indexes)


def test_0047_marks_old_undone_rows_legacy_and_refuses_an_unsigned_or_unrecorded_undo_after_it(
    own_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contract 2.10 (A1): rows undone before the migration are backfilled `undone_auth` `legacy` (how is
    unknown), the one 0.1.15 undid unsigned at `presence` (the held key) included, and are valid; `legacy`
    is refused on a row undone at or after the migration, and so is an undone row with no `undone_auth`.
    Once recorded, an undo `device` of an approval decided above `device` is refused, a signed one is not.
    The challenges take `undo`."""
    _migrate_with(own_url, _through("0045_decided_policy.sql"), monkeypatch)
    rows = [  # (decided_policy, undone): signed at presence and undone by the held key; unknown; not undone
        ("presence", True),
        (None, True),
        ("presence", False),
    ]
    with psycopg.connect(own_url, autocommit=True) as conn:
        _device(conn)
        for i, (policy, undone) in enumerate(rows):
            row = _approval(i, {"kind": "calendar_move", "decided_policy": policy})
            row["undone_at"] = NOW - timedelta(hours=1) if undone else None
            conn.execute(
                "INSERT INTO approvals (id, kind, summary, payload, created_at, expires_at, device_id, "
                "status, decided_auth, decided_policy, undone_at) VALUES (%(id)s, %(kind)s, %(summary)s, "
                "%(payload)s, %(created_at)s, %(expires_at)s, %(device_id)s, 'done', 'signed', "
                "%(decided_policy)s, %(undone_at)s)",
                row,
            )
    assert "0047_signed_undo.sql" in migrate(own_url)
    held, unknown, kept = (uuid.UUID(int=0x1000 + i) for i in range(3))
    later = datetime.now(UTC) + timedelta(minutes=1)  # after the migration ran
    with psycopg.connect(own_url, autocommit=True) as conn:
        recorded = dict(conn.execute("SELECT id, (undone_auth, undone_key_kind) FROM approvals").fetchall())
        assert recorded == {held: ("legacy", None), unknown: ("legacy", None), kept: (None, None)}
        conn.execute("UPDATE approvals SET result = 'kept' WHERE id IN (%s, %s)", (held, unknown))  # valid
        for auth in ("device", "legacy", None):  # above device: unsigned, legacy after the migration, unknown
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(
                    "UPDATE approvals SET undone_at = %s, undone_auth = %s WHERE id = %s", (later, auth, kept)
                )
        conn.execute("UPDATE approvals SET decided_policy = 'device' WHERE id = %s", (kept,))
        for auth in ("legacy", None):  # whatever the policy
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(
                    "UPDATE approvals SET undone_at = %s, undone_auth = %s WHERE id = %s", (later, auth, kept)
                )
        conn.execute(
            "UPDATE approvals SET undone_at = %s, undone_auth = 'device', undone_key_kind = 'device' "
            "WHERE id = %s",
            (later, kept),
        )
        conn.execute(
            "UPDATE approvals SET decided_policy = 'presence', undone_at = NULL, undone_auth = NULL, "
            "undone_key_kind = NULL WHERE id = %s",
            (kept,),
        )
        conn.execute(
            "UPDATE approvals SET undone_at = %s, undone_auth = 'signed', undone_key_kind = 'presence' "
            "WHERE id = %s",
            (later, kept),
        )
        conn.execute(
            "INSERT INTO phone_challenges (nonce, action, canonical, subject, created_at, expires_at) "
            "VALUES ('n-undo', 'undo', 'c', '{}', %s, %s)",
            (NOW, NOW + timedelta(minutes=5)),
        )


def test_0048_removes_the_google_details_a_0_1_17_server_kept(
    own_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-183: pisa keeps of a Google place only its place_id and coordinates; the 24-hour details rows go."""
    _migrate_with(own_url, _through("0047_signed_undo.sql"), monkeypatch)
    with psycopg.connect(own_url, autocommit=True) as conn:
        _place(conn)
        for provider, kind in (("google", "details"), ("google", "details_reviews"), ("osm", "details")):
            conn.execute(
                "INSERT INTO place_cache (place_id, provider, kind, content, fetched_at, expires_at) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (PLACE, provider, kind, Jsonb({"phone": "+39 06 0000 0001"}), NOW, NOW + timedelta(hours=24)),
            )
    assert "0048_places_google_retention.sql" in migrate(own_url)
    with psycopg.connect(own_url, autocommit=True) as conn:
        assert conn.execute("SELECT provider FROM place_cache").fetchall() == [("osm",)]


def test_0050_removes_the_insights_a_0_1_17_server_built_on_googles_content(
    own_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-183 (E1's S1): a summary of a Google place was built on its name, address and reviews; Apple's and
    OpenStreetMap's places keep theirs."""
    _migrate_with(own_url, _through("0049_turn_shown.sql"), monkeypatch)
    with psycopg.connect(own_url, autocommit=True) as conn:
        for i, source in enumerate(("google", "apple", "osm")):
            place = _places(i, {"coords_source": source})
            if source == "apple":  # Apple's place, no Google id linked
                place["google_place_id"] = None
            conn.execute(
                "INSERT INTO places (id, name, google_place_id, apple_id, osm_id, lat, lon, created_at, "
                "updated_at) VALUES (%(id)s, %(name)s, %(google_place_id)s, %(apple_id)s, %(osm_id)s, "
                "%(lat)s, %(lon)s, %(created_at)s, %(updated_at)s)",
                place,
            )
            conn.execute(
                "INSERT INTO place_insights (id, place_id, question, summary, facts, sources, created_at, "
                "expires_at) VALUES (%s, %s, NULL, %s, '[]', '[]', %s, %s)",
                (uuid.UUID(int=0x5100 + i), place["id"], f"Trattoria Esempio {source}: 4.7 stelle, terrazza",
                 NOW, NOW + timedelta(days=30)),
            )  # fmt: skip
    assert "0050_google_legacy_rows.sql" in migrate(own_url)
    with psycopg.connect(own_url, autocommit=True) as conn:
        kept = conn.execute("SELECT summary FROM place_insights ORDER BY summary").fetchall()
        assert kept == [
            ("Trattoria Esempio apple: 4.7 stelle, terrazza",),
            ("Trattoria Esempio osm: 4.7 stelle, terrazza",),
        ]
        assert conn.execute("SELECT count(*) FROM places").fetchone() == (3,)  # the places and their ids stay


def test_0050_lets_a_place_note_have_no_position(own_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """D-183 (E1's S4): a note's position goes with its place's Google coordinates at 30 days."""
    _migrate_with(own_url, _through("0049_turn_shown.sql"), monkeypatch)
    with psycopg.connect(own_url, autocommit=True) as conn:
        _place(conn)
        conn.execute(
            "INSERT INTO place_notes (id, text, lat, lon, radius_m, place_id, created_at) "
            "VALUES (%s, 'x', 41.9, 12.5, 150, %s, %s)",
            (uuid.UUID(int=0x6100), PLACE, NOW),
        )
        with pytest.raises(psycopg.errors.NotNullViolation):
            conn.execute("UPDATE place_notes SET lat = NULL, lon = NULL")
    assert "0050_google_legacy_rows.sql" in migrate(own_url)
    with psycopg.connect(own_url, autocommit=True) as conn:
        conn.execute("UPDATE place_notes SET lat = NULL, lon = NULL")
        assert conn.execute("SELECT count(*), count(lat) FROM place_notes").fetchone() == (1, 0)


def _0051_places(conn: psycopg.Connection) -> dict[str, uuid.UUID]:
    """One place of each kind a 0.1.18 server holds (synthetic, near Rome)."""
    rows = {
        # the phone's maps (Apple Map Data): its name, address and position go
        "phone": {"name": "Farmacia Esempio", "address": "Via Esempio 1, 00100 Roma",
                  "coords_source": "phone"},
        # an Apple Maps place: its id, name, address and position go
        "apple": {"name": "Bar Esempio", "address": "Via Esempio 2, 00100 Roma", "coords_source": "apple",
                  "apple_id": "I0000EXAMPLE0001"},
        # OpenStreetMap's place, its position since from the phone: OpenStreetMap's name stays, the rest goes
        "osm_phone": {"name": "Forno Esempio", "address": "Via Esempio 3, 00100 Roma",
                      "coords_source": "phone", "osm_id": "node/3"},
        # untouched: OpenStreetMap's, Google's (an id and its 30-day position), and a place of no provider
        "osm": {"name": "Chiosco Esempio", "address": "Via Esempio 4, 00100 Roma", "coords_source": "osm",
                "osm_id": "node/4"},
        "google": {"name": None, "address": None, "coords_source": "google",
                   "google_place_id": "ChIJesempio51"},
        "none": {"name": "Posto Esempio", "address": None, "coords_source": None},
    }  # fmt: skip
    ids = {}
    for i, (kind, row) in enumerate(rows.items()):
        values = {
            "id": uuid.UUID(int=0x5100 + i), "lat": 41.9 + i / 1000, "lon": 12.5, "coords_at": NOW,
            "created_at": NOW, "updated_at": NOW, **row,
        }  # fmt: skip
        if values["coords_source"] is None:
            values |= {"lat": None, "lon": None, "coords_at": None}
        conn.execute(
            sql.SQL("INSERT INTO places ({}) VALUES ({})").format(
                sql.SQL(", ").join(map(sql.Identifier, values)),
                sql.SQL(", ").join(sql.Placeholder() * len(values)),
            ),
            list(values.values()),
        )
        ids[kind] = values["id"]
    return ids


def test_0051_takes_apple_s_map_data_out_and_keeps_the_places(
    own_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Apple's terms (DPLA Attachment 6): no Apple Map Data on the server. The phone's and Apple's names,
    addresses and positions go, the rows stay (notes, tasks and plans point at them); the owner's own words
    for a place (a note's place name) stay; Apple goes from the place order, and its key from the server."""
    _migrate_with(own_url, _through("0050_google_legacy_rows.sql"), monkeypatch)
    with psycopg.connect(own_url, autocommit=True) as conn:
        ids = _0051_places(conn)
        for i, kind in enumerate(("phone", "osm")):  # a note on the phone's place, one on OpenStreetMap's
            conn.execute(
                "INSERT INTO place_notes (id, text, lat, lon, radius_m, place_name, place_id, created_at) "
                "VALUES (%s, 'prendere il pane', 41.9, 12.5, 150, 'la farmacia sotto casa', %s, %s)",
                (uuid.UUID(int=0x6200 + i), ids[kind], NOW),
            )
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES ('settings', %s)",
            (Jsonb({"places": {"search": ["apple", "google"], "routes": ["apple"], "web": ["tavily"]},
                    "language": "it-IT"}),),
        )  # fmt: skip
        for name in ("maps", "apns"):
            conn.execute(
                "INSERT INTO server_secrets (name, ciphertext, meta) VALUES (%s, 'sealed', '{}')", (name,)
            )
        for provider in ("apple", "google"):
            conn.execute("INSERT INTO place_providers (provider, set_at) VALUES (%s, %s)", (provider, NOW))
    assert _migrate_with(own_url, _through("0051_apple_off.sql"), monkeypatch) == ["0051_apple_off.sql"]

    def state(conn: psycopg.Connection) -> dict[str, Any]:
        return {
            "places": {
                r[0]: r[1:]
                for r in conn.execute(
                    "SELECT id, name, address, lat IS NOT NULL, lon IS NOT NULL, coords_source, "
                    "coords_at IS NOT NULL, osm_id, google_place_id FROM places"
                ).fetchall()
            },
            "notes": conn.execute(
                "SELECT place_id, place_name, lat IS NOT NULL FROM place_notes ORDER BY id"
            ).fetchall(),
            "settings": conn.execute("SELECT value FROM app_settings WHERE key = 'settings'").fetchone(),
            "secrets": conn.execute("SELECT name FROM server_secrets ORDER BY name").fetchall(),
            "providers": conn.execute("SELECT provider FROM place_providers ORDER BY provider").fetchall(),
        }

    with psycopg.connect(own_url, autocommit=True) as conn:
        after = state(conn)
    places = after["places"]
    assert places[ids["phone"]] == (None, None, False, False, None, False, None, None)
    assert places[ids["apple"]] == (None, None, False, False, None, False, None, None)
    assert places[ids["osm_phone"]] == ("Forno Esempio", None, False, False, None, False, "node/3", None)
    assert places[ids["osm"]] == ("Chiosco Esempio", "Via Esempio 4, 00100 Roma", True, True, "osm", True,
                                  "node/4", None)  # fmt: skip
    assert places[ids["google"]] == (None, None, True, True, "google", True, None, "ChIJesempio51")
    assert places[ids["none"]] == ("Posto Esempio", None, False, False, None, False, None, None)
    # the owner's words stay; a note's copy of the phone's position goes with it, OpenStreetMap's stays
    assert after["notes"] == [
        (ids["phone"], "la farmacia sotto casa", False), (ids["osm"], "la farmacia sotto casa", True),
    ]  # fmt: skip
    assert after["settings"] == (
        {"places": {"search": ["google"], "routes": ["google"], "web": ["tavily"]}, "language": "it-IT"},
    )
    assert after["secrets"] == [("apns",)] and after["providers"] == [("google",)]
    with psycopg.connect(own_url, autocommit=True) as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE places SET coords_source = 'phone' WHERE id = %s", (ids["osm"],))  # no phone
    # a second run changes nothing: the migration is recorded, and the data is as it left it
    assert _migrate_with(own_url, _through("0051_apple_off.sql"), monkeypatch) == []
    with psycopg.connect(own_url, autocommit=True) as conn:
        assert state(conn) == after
    # the later migrations (0052 spaces, 0053 the batched calendar card, 0054 recipes) leave it as it is too
    assert migrate(own_url) == [m.name for m in load_migrations() if m.version > 51]
    with psycopg.connect(own_url, autocommit=True) as conn:
        assert state(conn) == after


def test_0052_to_0054_upgrade_a_seeded_database_to_spaces_the_batched_card_and_recipes(
    own_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The previous release's database with every state, brought to 0051: 0052 adds the empty spaces, 0053
    the batched calendar card's kind beside every kind the approvals already hold, 0054 the empty recipes
    (their runs and gaps point at the messages already there)."""
    _migrate_with(own_url, _through(PREVIOUS_RELEASE), monkeypatch)
    with psycopg.connect(own_url, autocommit=True) as conn:
        counts = _seed(conn)
    _migrate_with(own_url, _through("0051_apple_off.sql"), monkeypatch)
    with psycopg.connect(own_url, autocommit=True) as conn:
        kinds = conn.execute("SELECT kind, count(*) FROM approvals GROUP BY kind ORDER BY kind").fetchall()
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO approvals " + _BATCH, _batch_row())
    assert migrate(own_url) == [
        "0052_spaces.sql",
        "0053_calendar_create_batch.sql",
        "0054_recipes.sql",
        "0055_saved_approvals_per_tool.sql",
        "0056_mail_erase_floor.sql",
    ]
    with psycopg.connect(own_url, autocommit=True) as conn:
        _check_upgraded(conn, counts)
        assert (
            conn.execute("SELECT kind, count(*) FROM approvals GROUP BY kind ORDER BY kind").fetchall()
            == kinds
        )
        conn.execute("INSERT INTO approvals " + _BATCH, _batch_row())
        message = conn.execute("SELECT min(id) FROM messages").fetchone()[0]  # type: ignore[index]
        conn.execute(
            "INSERT INTO recipe_gaps (id, kind, reason, message_id, at) VALUES (%s, 'map_search', "
            "'no_skill', %s, %s)",
            (uuid.uuid4(), message, NOW),
        )
        conn.execute("DELETE FROM recipe_gaps")
        tables = ("spaces", "space_blocks", "space_ops", "recipes", "recipe_runs", "recipe_gaps",
                  "consolidation_changes")  # fmt: skip
        for table in tables:
            assert conn.execute(
                sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
            ).fetchone() == (0,)


_BATCH = (
    "(id, kind, summary, payload, created_at, expires_at, device_id) VALUES (%s, 'calendar_create_batch', "
    "'Aggiungo 2 eventi al calendario?', '{}', %s, %s, %s)"
)


def _batch_row() -> tuple[Any, ...]:
    return (uuid.uuid4(), NOW, NOW + timedelta(hours=1), DEVICE)
