"""The blob store: addressed by a keyed hash of the digest (in the rows and the file names), one key per blob,
no plaintext on disk, keys stored wrapped under the root secret, `destroy` leaving a copy of the file
unreadable and removing the file only after commit, and a root only its owner can enter."""

import base64
import hashlib
import hmac
import os
import shutil
import stat
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.keywrap import aes_key_unwrap
from psycopg import sql
from pydantic import SecretStr

from pisa.perception.store.blobs import NAME_INFO, WRAP_INFO, BlobError, BlobKeys, BlobStore, open_sealed
from pisa.perception.store.migrate import load_migrations, migrate
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET, OTHER_FAKE_ROOT_SECRET

DATA = b"%PDF-1.7 synthetic invoice 2026-1187 for an invented shop\n" * 40


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_blobs"
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = urlunparse(parsed._replace(path=f"/{name}"))
    migrate(url)
    with psycopg.connect(url, autocommit=True) as c:
        yield c
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)


@pytest.fixture
def bare(test_database_url: str) -> Iterator[psycopg.Connection]:
    """A database with no perception migration applied."""
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_blobs_bare"
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    with psycopg.connect(urlunparse(parsed._replace(path=f"/{name}")), autocommit=True) as c:
        yield c
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "root", FAKE_ROOT_SECRET)


def files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []


def wrapped(conn: psycopg.Connection) -> list[bytes]:
    return [bytes(r[0]) for r in conn.execute("SELECT wrapped_key FROM perception.blob_key").fetchall()]


def keys(conn: psycopg.Connection) -> list[bytes]:
    """The per-blob keys, unwrapped under the test's root secret."""
    return [BlobKeys(FAKE_ROOT_SECRET).unwrap(w) for w in wrapped(conn)]


def derived(secret: SecretStr, info: bytes) -> bytes:
    """A key derived from a root secret, computed here apart from the store (the derivation is pinned)."""
    root = base64.urlsafe_b64decode(secret.get_secret_value())
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(root)


def name_under(secret: SecretStr, digest: bytes) -> str:
    return hmac.new(derived(secret, NAME_INFO), digest, hashlib.sha256).hexdigest()


def stored_bytes(conn: psycopg.Connection) -> bytes:
    """Every byte the perception schema holds, every column of every row, as text."""
    names = [
        str(r[0])
        for r in conn.execute(
            "SELECT relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'perception' AND relkind = 'r'"
        ).fetchall()
    ]
    out = b""
    for name in names:
        q = sql.SQL("SELECT t::text FROM perception.{} t").format(sql.Identifier(name))
        out += b"".join(str(r[0]).encode() for r in conn.execute(q).fetchall())
    return out


def test_a_blob_is_addressed_by_a_keyed_hash_of_its_digest_in_the_row_and_the_file_name(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    address = blobs.put(conn, DATA, "application/pdf")
    plain = hashlib.sha256(DATA).digest()
    assert address == bytes.fromhex(name_under(FAKE_ROOT_SECRET, plain)) == blobs.address(plain)
    assert address != plain
    name = address.hex()
    assert files(blobs.root) == [blobs.root / name[:2] / name]
    assert all(plain.hex() not in str(p) for p in files(blobs.root))
    assert blobs.get(conn, address) == DATA
    row = conn.execute("SELECT digest, size, media_type, key_id IS NOT NULL FROM perception.blob").fetchone()
    assert row == (address, len(DATA), "application/pdf", True)


def test_a_database_backup_alone_does_not_confirm_a_known_document(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    blobs.put(conn, DATA, "application/pdf")
    plain = hashlib.sha256(DATA).digest()
    held = stored_bytes(conn)
    for form in (plain.hex(), hashlib.sha256(plain).hexdigest(), hashlib.sha256(DATA).hexdigest()):
        assert form.encode() not in held  # a bytea column prints as its hex
    assert BlobStore(blobs.root, OTHER_FAKE_ROOT_SECRET).address(plain) != blobs.address(plain)


def test_no_plaintext_touches_the_disk(conn: psycopg.Connection, blobs: BlobStore) -> None:
    blobs.put(conn, DATA, "application/pdf")
    for path in files(blobs.root):
        content = path.read_bytes()
        assert DATA[:32] not in content and b"synthetic invoice" not in content


def test_bytes_live_once_per_digest(conn: psycopg.Connection, blobs: BlobStore) -> None:
    first = blobs.put(conn, DATA, "application/pdf")
    sealed = blobs.path(first).read_bytes()
    assert blobs.put(conn, DATA, "application/pdf") == first
    assert blobs.path(first).read_bytes() == sealed  # not written again
    assert conn.execute("SELECT count(*) FROM perception.blob").fetchone() == (1,)
    assert len(keys(conn)) == 1


def test_each_blob_has_its_own_key(conn: psycopg.Connection, blobs: BlobStore) -> None:
    a = blobs.put(conn, DATA, "application/pdf")
    b = blobs.put(conn, DATA + b"!", "application/pdf")

    def key_of(d: bytes) -> bytes:
        row = conn.execute(
            "SELECT k.wrapped_key FROM perception.blob b JOIN perception.blob_key k ON k.id = b.key_id "
            "WHERE digest = %s",
            (d,),
        ).fetchone()
        assert row is not None
        return bytes(row[0])

    ka, kb = key_of(a), key_of(b)
    assert ka != kb and len(ka) == len(kb) == 40  # stored wrapped, never the raw 32-byte key
    unwrap = BlobKeys(FAKE_ROOT_SECRET).unwrap
    ka, kb = unwrap(ka), unwrap(kb)
    assert ka != kb and len(ka) == 32
    assert open_sealed(ka, a, blobs.path(a).read_bytes()) == DATA
    with pytest.raises(BlobError):
        open_sealed(kb, a, blobs.path(a).read_bytes())


def test_destroy_deletes_row_key_and_file_and_a_copy_is_unreadable(
    conn: psycopg.Connection, blobs: BlobStore, tmp_path: Path
) -> None:
    digest = blobs.put(conn, DATA, "application/pdf")
    other = blobs.put(conn, b"another synthetic file", "text/plain")
    backup = tmp_path / "backup"
    shutil.copy(blobs.path(digest), backup)
    assert blobs.destroy(conn, digest) is True
    assert conn.execute("SELECT count(*) FROM perception.blob WHERE digest = %s", (digest,)).fetchone() == (
        0,
    )
    assert len(keys(conn)) == 1  # only the other blob's
    assert blobs.path(digest).exists()  # removed after commit, by the drain
    assert blobs.drain_pending(conn) == 0
    assert not blobs.path(digest).exists()
    assert blobs.get(conn, digest) is None
    for key in keys(conn):  # no key left anywhere opens the copy
        with pytest.raises(BlobError):
            open_sealed(key, digest, backup.read_bytes())
    assert blobs.get(conn, other) == b"another synthetic file"
    assert blobs.destroy(conn, digest) is False


def test_a_blob_a_part_still_names_cannot_be_destroyed(conn: psycopg.Connection, blobs: BlobStore) -> None:
    digest = blobs.put(conn, DATA, "application/pdf")
    obs = hashlib.sha256(b"an observation").digest()
    conn.execute(
        "INSERT INTO perception.observation (id, source, type, sense, subject, t_valid, t_captured, clock, "
        "actor_role, proof, trust, privacy, retention_class, adapter, adapter_version, channel, "
        "account_class) "
        "VALUES (%s, 'pisa:mail/acct-1', 'pisa.obs.mail.message', 'mail', '<x@mail.example>', "
        "'[2026-01-01,2026-01-02)', now(), '{}', 'counterpart', 'none', 'outside', '{}', 'text_30d', 'm', 1, "
        "'imap_owned', 'personal')",
        (obs,),
    )
    conn.execute(
        "INSERT INTO perception.part (observation_id, part_id, role, media_type, fidelity, blob_digest, "
        "body_sha) "
        "VALUES (%s, 'p3', 'attachment', 'application/pdf', 'source', %s, %s)",
        (obs, digest, digest),
    )
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        with conn.transaction():
            blobs.destroy(conn, digest)
    assert blobs.get(conn, digest) == DATA  # the row's delete failed before the file was touched
    assert conn.execute("SELECT count(*) FROM perception.blob").fetchone() == (1,)
    assert conn.execute("SELECT count(*) FROM perception.blob_unlink").fetchone() == (0,)


def test_a_put_that_rolls_back_leaves_no_row_no_key_and_nothing_readable(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    with pytest.raises(RuntimeError), conn.transaction():
        blobs.put(conn, DATA, "application/pdf")
        raise RuntimeError("rollback")
    assert conn.execute("SELECT count(*) FROM perception.blob").fetchone() == (0,)
    assert keys(conn) == []
    left = files(blobs.root)  # the sealed file may stay; no key exists for it
    assert all(DATA[:32] not in p.read_bytes() for p in left)
    digest = blobs.put(conn, DATA, "application/pdf")
    assert blobs.get(conn, digest) == DATA


def test_a_file_moved_under_another_name_or_changed_does_not_open(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    a = blobs.put(conn, DATA, "application/pdf")
    b = blobs.put(conn, b"second synthetic", "text/plain")
    shutil.copy(blobs.path(a), blobs.path(b))
    with pytest.raises(BlobError):
        blobs.get(conn, b)
    sealed = bytearray(blobs.path(a).read_bytes())
    sealed[-1] ^= 1
    blobs.path(a).write_bytes(bytes(sealed))
    with pytest.raises(BlobError):
        blobs.get(conn, a)


def test_the_keys_are_derived_from_the_root_secret_with_distinct_info_strings(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    digest = blobs.put(conn, DATA, "application/pdf")
    wrap_key, name_key = derived(FAKE_ROOT_SECRET, WRAP_INFO), derived(FAKE_ROOT_SECRET, NAME_INFO)
    assert wrap_key != name_key and WRAP_INFO != NAME_INFO
    [stored] = wrapped(conn)
    key = aes_key_unwrap(wrap_key, stored)  # AES key wrap (RFC 3394) under the derived wrapping key
    assert open_sealed(key, digest, blobs.path(digest).read_bytes()) == DATA
    assert DATA[:32] not in stored and key not in stored


def test_without_the_root_secret_a_backup_of_rows_and_files_opens_nothing(
    conn: psycopg.Connection, blobs: BlobStore, tmp_path: Path
) -> None:
    digests = [blobs.put(conn, DATA + bytes([i]), "application/pdf") for i in range(5)]
    backup = tmp_path / "backup"
    shutil.copytree(blobs.root, backup)
    other = BlobStore(backup, OTHER_FAKE_ROOT_SECRET)
    stolen_files = files(backup)
    stolen_keys = wrapped(conn)
    assert len(stolen_files) == len(stolen_keys) == 5
    names = {p.name for p in stolen_files}
    for i, digest in enumerate(digests):
        # no address can be computed: not from the plaintext digest, not under another secret
        plain = hashlib.sha256(DATA + bytes([i])).digest()
        assert plain.hex() not in names and hashlib.sha256(plain).hexdigest() not in names
        assert other.address(plain).hex() not in names and not other.path(other.address(plain)).exists()
        assert other.get(conn, other.address(plain)) is None
        with pytest.raises(BlobError, match="blob_key_unwrap_failed"):
            other.get(conn, digest)
    other_keys = BlobKeys(OTHER_FAKE_ROOT_SECRET)
    for stored in stolen_keys:
        with pytest.raises(BlobError, match="blob_key_unwrap_failed"):
            other_keys.unwrap(stored)
    # nothing decrypts: no stored key, read as a key whichever way, opens any file under any digest
    for path in stolen_files:
        sealed = path.read_bytes()
        for stored in stolen_keys:
            for guess in (stored[:32], stored[-32:], stored[8:]):
                for digest in digests:
                    with pytest.raises(BlobError):
                        open_sealed(guess, digest, sealed)
    # the right secret does
    assert all(blobs.get(conn, d) == DATA + bytes([i]) for i, d in enumerate(digests))


@pytest.mark.parametrize(
    "secret",
    [None, SecretStr(""), SecretStr("not-a-key"), SecretStr(base64.urlsafe_b64encode(b"short").decode())],
)
def test_a_store_without_a_valid_root_secret_is_refused(tmp_path: Path, secret: SecretStr | None) -> None:
    with pytest.raises(BlobError, match="secrets_key_"):
        BlobStore(tmp_path / "root", secret)


def test_the_wrapped_key_migration_refuses_a_store_holding_raw_keys(bare: psycopg.Connection) -> None:
    by_name = {m.name: m for m in load_migrations()}
    wrapping = by_name["0005_wrapped_blob_keys.sql"]
    bare.execute("CREATE SCHEMA perception")
    for m in load_migrations():
        if m.version < wrapping.version:
            with bare.transaction():
                bare.execute(m.sql.encode())
    bare.execute("INSERT INTO perception.blob_key (id, key) VALUES (gen_random_uuid(), %s)", (bytes(32),))
    with pytest.raises(psycopg.errors.RaiseException, match="unwrapped keys"), bare.transaction():
        bare.execute(wrapping.sql.encode())
    assert bare.execute("SELECT count(*) FROM perception.blob_key WHERE key IS NOT NULL").fetchone() == (1,)


def test_a_destroy_that_rolls_back_loses_nothing_and_the_blob_can_be_stored_again(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    address = blobs.put(conn, DATA, "application/pdf")
    with pytest.raises(RuntimeError), conn.transaction():
        assert blobs.destroy(conn, address) is True
        raise RuntimeError("rollback")
    assert blobs.drain_pending(conn) == 0  # nothing was queued: the rollback took the queue row too
    assert blobs.get(conn, address) == DATA
    assert blobs.destroy(conn, address) is True  # committed this time
    assert blobs.drain_pending(conn) == 0
    assert blobs.get(conn, address) is None and not blobs.path(address).exists()
    assert blobs.put(conn, DATA, "application/pdf") == address
    assert blobs.get(conn, address) == DATA


def test_a_crash_before_the_drain_is_completed_by_the_next_drain(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    address = blobs.put(conn, DATA, "application/pdf")
    kept = blobs.put(conn, b"another synthetic file", "text/plain")
    with conn.transaction():
        blobs.destroy(conn, address)
    # the process stops here: committed, never drained. The key went at commit, so the file is unreadable
    assert blobs.get(conn, address) is None
    assert conn.execute("SELECT address FROM perception.blob_unlink").fetchall() == [(address,)]
    restarted = BlobStore(blobs.root, FAKE_ROOT_SECRET)
    assert restarted.drain_pending(conn) == 0
    assert not restarted.path(address).exists()
    assert conn.execute("SELECT count(*) FROM perception.blob_unlink").fetchone() == (0,)
    assert restarted.get(conn, kept) == b"another synthetic file"


def test_a_drain_twice_is_a_drain_once(conn: psycopg.Connection, blobs: BlobStore) -> None:
    address = blobs.put(conn, DATA, "application/pdf")
    kept = blobs.put(conn, b"another synthetic file", "text/plain")
    blobs.destroy(conn, address)
    assert blobs.drain_pending(conn) == 0
    after = files(blobs.root)
    assert blobs.drain_pending(conn) == 0
    assert files(blobs.root) == after == [blobs.path(kept)]
    # a queued removal whose file is already gone (removed by hand, or a drain that stopped after the unlink)
    conn.execute("INSERT INTO perception.blob_unlink (address) VALUES (%s)", (address,))
    assert blobs.drain_pending(conn) == 0
    assert files(blobs.root) == [blobs.path(kept)]


def test_a_drain_never_removes_a_file_stored_again(conn: psycopg.Connection, blobs: BlobStore) -> None:
    address = blobs.put(conn, DATA, "application/pdf")
    blobs.destroy(conn, address)  # committed; not drained yet
    assert blobs.put(conn, DATA, "application/pdf") == address  # takes the address off the queue
    assert blobs.drain_pending(conn) == 0
    assert blobs.get(conn, address) == DATA


def test_a_file_the_drain_cannot_remove_stays_queued(
    conn: psycopg.Connection, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    address = blobs.put(conn, DATA, "application/pdf")
    blobs.destroy(conn, address)

    def refuses(self: Path, missing_ok: bool = False) -> None:
        raise PermissionError("synthetic")

    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", refuses)
        assert blobs.drain_pending(conn) == 1
    assert conn.execute("SELECT count(*) FROM perception.blob_unlink").fetchone() == (1,)
    assert blobs.drain_pending(conn) == 0
    assert not blobs.path(address).exists()


def test_the_drain_refuses_to_run_inside_a_transaction(conn: psycopg.Connection, blobs: BlobStore) -> None:
    with conn.transaction(), pytest.raises(BlobError, match="blob_drain_in_transaction"):
        blobs.drain_pending(conn)


@pytest.mark.parametrize("damage", ["missing", "undecryptable"])
def test_a_put_writes_again_a_file_that_is_missing_or_does_not_open(
    conn: psycopg.Connection, blobs: BlobStore, damage: str
) -> None:
    address = blobs.put(conn, DATA, "application/pdf")
    if damage == "missing":
        blobs.path(address).unlink()
    else:
        blobs.path(address).write_bytes(b"\0" * 64)
    if damage == "missing":
        assert blobs.get(conn, address) is None
    else:
        with pytest.raises(BlobError, match="blob_unreadable"):
            blobs.get(conn, address)
    assert blobs.put(conn, DATA, "application/pdf") == address
    assert blobs.get(conn, address) == DATA
    assert conn.execute("SELECT count(*) FROM perception.blob").fetchone() == (1,)
    assert len(keys(conn)) == 1  # the fresh key replaced the old one


def test_the_root_is_0700_its_directories_0700_and_its_files_0600(
    tmp_path: Path, conn: psycopg.Connection
) -> None:
    old = os.umask(0o022)
    try:
        blobs = BlobStore(tmp_path / "fresh" / "root", FAKE_ROOT_SECRET)
        address = blobs.put(conn, DATA, "application/pdf")
    finally:
        os.umask(old)
    assert stat.S_IMODE(blobs.root.stat().st_mode) == 0o700
    assert stat.S_IMODE(blobs.path(address).parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(blobs.path(address).stat().st_mode) == 0o600
    assert blobs.root.stat().st_uid == os.geteuid()
    loose = tmp_path / "loose"
    loose.mkdir(mode=0o755)
    loose.chmod(0o755)
    BlobStore(loose, FAKE_ROOT_SECRET)
    assert stat.S_IMODE(loose.stat().st_mode) == 0o700  # an existing root is tightened


def test_a_root_owned_by_another_user_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "root").mkdir()
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(tmp_path / "root").st_uid + 1)
    with pytest.raises(BlobError, match="blob_root_not_owned"):
        BlobStore(tmp_path / "root", FAKE_ROOT_SECRET)


def test_the_keyed_address_migration_refuses_a_store_holding_blobs(bare: psycopg.Connection) -> None:
    by_name = {m.name: m for m in load_migrations()}
    keyed = by_name["0006_keyed_blob_addresses.sql"]
    bare.execute("CREATE SCHEMA perception")
    for m in load_migrations():
        if m.version < keyed.version:
            with bare.transaction():
                bare.execute(m.sql.encode())
    key_id = "00000000-0000-4000-8000-000000000001"
    bare.execute("INSERT INTO perception.blob_key (id, wrapped_key) VALUES (%s, %s)", (key_id, bytes(40)))
    bare.execute(
        "INSERT INTO perception.blob (digest, size, media_type, key_id) VALUES (%s, 1, 'text/plain', %s)",
        (hashlib.sha256(b"x").digest(), key_id),
    )
    with pytest.raises(psycopg.errors.RaiseException, match="plaintext blob digests"), bare.transaction():
        bare.execute(keyed.sql.encode())
    assert bare.execute("SELECT to_regclass('perception.blob_unlink')").fetchone() == (None,)
