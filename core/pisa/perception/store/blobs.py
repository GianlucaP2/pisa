"""The blob store: content-addressed files, each encrypted with its own key, the keys wrapped under the root
secret.

**Addresses.** A blob is addressed by a keyed hash of its plaintext's sha-256, never by the sha-256 itself:
`address = HMAC-SHA256(name key, sha-256 of the plaintext)`. The address is what the database holds
(`blob.digest`, `part.blob_digest`, and `part.body_sha` of a blob part) and what names the file:
`<root>/<hex[:2]>/<hex>`. So neither a backup of the database nor a listing of the files confirms that a
known document is stored: its sha-256 cannot be looked up without the root secret. The plaintext sha-256
exists only in memory and in the observation JSON the adapters produce (`blob.digest` there, which the
observation's id hashes); `address` turns it into the stored form. The file holds `nonce (12 bytes) ||
AES-256-GCM ciphertext and tag`, with the address as associated data, so a file moved under another name does
not decrypt; a read recomputes the address from the plaintext and refuses a mismatch.

**Keys.** Each blob has its own random AES-256 key. It is stored in `perception.blob_key.wrapped_key` only
wrapped (AES key wrap, RFC 3394) under the wrapping key. The wrapping key and the name key are derived from
the server's root secret (`PISA_SECRETS_KEY`, the Fernet key `pisa.settings.Settings.secrets_key` loads) with
HKDF-SHA256, each under its own `info` string (`WRAP_INFO`, `NAME_INFO`); neither is ever stored. So a backup
of the database and the files opens nothing without the root secret, and with another root secret no key
unwraps and no address can be computed. Changing the root secret makes every stored blob unreadable.

**The root** is created with mode 0700 and must be owned by the user the server runs as (`blob_root_not_owned`
otherwise); its shard directories are 0700 and its files 0600.

- `put` writes the row, the wrapped key and the file inside the caller's transaction and returns the address.
  Bytes live once per address. When the row exists and its file reads back, nothing is written; when the file
  is missing or does not decrypt, it is written again under a fresh key. The file is written encrypted to a
  temporary name and renamed, so no plaintext ever touches the disk. If the transaction rolls back, a file
  written for a new row stays behind with no key: unreadable, and replaced by the next `put` of those bytes.
- `get` reads, unwraps, decrypts and checks the address; `None` when the blob is not there (or its file is
  gone); `BlobError("blob_key_unwrap_failed")` when a stored key does not unwrap (another root secret).
- `destroy` deletes the row and the key in the caller's transaction, and queues the file's removal in
  `perception.blob_unlink`, in the same transaction. The file is removed only after commit, by
  `drain_pending`: a transaction that rolls back after a `destroy` keeps the row, the key, the file and no
  queued removal, so the blob is whole and can be stored again. A part that still names the blob makes
  `destroy` fail (the foreign key), so a blob is only destroyed once nothing uses it.
- `drain_pending` removes the queued files, one committed transaction each, and returns how many are left
  (a file it could not remove stays queued). The owner of the store calls it at start (a crash between a
  commit and the drain leaves the queue, never a readable blob: the key went at commit) and after each commit
  that destroyed blobs, until it returns 0. A drain twice is the same as once. A `put` of the same bytes
  takes the address off the queue in its own transaction, so a late drain never removes a file written again.

**Erasure is cryptographic.** Destroying a blob deletes its key: the file, and any copy of it, can no longer
be decrypted. A database backup, WAL or a file backup made before the erase still holds the wrapped key and
the encrypted file; with the root secret they open. The erasure is complete only once every backup and
archived WAL taken before it has expired or been rotated out.

Nothing here logs; errors carry codes and never bytes or keys.
"""

import base64
import binascii
import hashlib
import hmac
import os
import secrets
import tempfile
import uuid
from pathlib import Path

import psycopg
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.keywrap import InvalidUnwrap, aes_key_unwrap, aes_key_wrap
from psycopg import pq
from pydantic import SecretStr

_NONCE = 12
WRAP_INFO = b"pisa.perception.blob.wrap-key.v1"
NAME_INFO = b"pisa.perception.blob.file-name.v1"
WRAPPED_SIZE = 40  # the AES key wrap of a 32-byte key
_DIR_MODE = 0o700  # the root and its shard directories; files are 0600 (mkstemp)


class BlobError(RuntimeError):
    """A blob that cannot be stored or read as asked; the message is a code."""


def digest_of(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _derive(root: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(root)


def derive_subkey(secrets_key: SecretStr | None, info: bytes) -> bytes | None:
    """A 32-byte subkey of the server's root secret (HKDF-SHA256 under `info`, as the blob store derives its
    own); None when no valid root secret is set."""
    if secrets_key is None or not secrets_key.get_secret_value():
        return None
    try:
        root = base64.urlsafe_b64decode(secrets_key.get_secret_value().encode())
    except (binascii.Error, ValueError):
        return None
    return _derive(root, info) if len(root) == 32 else None


class BlobKeys:
    """The two keys derived from the root secret (the wrapping key and the file-name key); never stored."""

    def __init__(self, secrets_key: SecretStr | None) -> None:
        if secrets_key is None or not secrets_key.get_secret_value():
            raise BlobError("secrets_key_missing")
        try:
            root = base64.urlsafe_b64decode(secrets_key.get_secret_value().encode())
        except (binascii.Error, ValueError):
            raise BlobError("secrets_key_invalid") from None
        if len(root) != 32:
            raise BlobError("secrets_key_invalid")
        self._wrap = _derive(root, WRAP_INFO)
        self._name = _derive(root, NAME_INFO)

    def address(self, digest: bytes) -> bytes:
        """The stored address of a plaintext sha-256: HMAC-SHA256 under the name key (32 bytes)."""
        return hmac.new(self._name, digest, hashlib.sha256).digest()

    def wrap(self, key: bytes) -> bytes:
        return aes_key_wrap(self._wrap, key)

    def unwrap(self, wrapped: bytes) -> bytes:
        try:
            return aes_key_unwrap(self._wrap, wrapped)
        except (InvalidUnwrap, ValueError):
            raise BlobError("blob_key_unwrap_failed") from None


class BlobStore:
    def __init__(self, root: Path, secrets_key: SecretStr | None) -> None:
        self.root = Path(root)
        self._keys = BlobKeys(secrets_key)
        self.root.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
        if self.root.stat().st_uid != os.geteuid():
            raise BlobError("blob_root_not_owned")
        self.root.chmod(_DIR_MODE)  # mkdir's mode is masked by the umask, and an existing root keeps its own

    def address(self, digest: bytes) -> bytes:
        """The stored address of the blob whose plaintext has the sha-256 `digest`."""
        return self._keys.address(digest)

    def path(self, address: bytes) -> Path:
        name = address.hex()
        return self.root / name[:2] / name

    def has(self, conn: psycopg.Connection, address: bytes) -> bool:
        row = conn.execute("SELECT 1 FROM perception.blob WHERE digest = %s", (address,)).fetchone()
        return row is not None

    def put(self, conn: psycopg.Connection, data: bytes, media_type: str) -> bytes:
        """Store `data` (once per address) and return its address. Runs in the caller's transaction."""
        address = self.address(digest_of(data))
        # a removal still queued for this address would remove the file written now; a drain removing it at
        # this moment holds the queue row, and this waits for it
        conn.execute("DELETE FROM perception.blob_unlink WHERE address = %s", (address,))
        row = conn.execute(
            "SELECT b.key_id, k.wrapped_key FROM perception.blob b "
            "LEFT JOIN perception.blob_key k ON k.id = b.key_id WHERE b.digest = %s FOR UPDATE OF b",
            (address,),
        ).fetchone()
        if row is not None:
            if row[1] is not None and self._readable(bytes(row[1]), address):
                return address
            self._rewrite(conn, address, row[0], data)  # the row is there, its file is not, or does not open
            return address
        key_id = uuid.uuid4()
        key = AESGCM.generate_key(bit_length=256)
        conn.execute(
            "INSERT INTO perception.blob_key (id, wrapped_key) VALUES (%s, %s)",
            (key_id, self._keys.wrap(key)),
        )
        inserted = conn.execute(
            "INSERT INTO perception.blob (digest, size, media_type, key_id) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (digest) DO NOTHING RETURNING digest",
            (address, len(data), media_type, key_id),
        ).fetchone()
        if inserted is None:  # another transaction stored it first: keep its key and file
            conn.execute("DELETE FROM perception.blob_key WHERE id = %s", (key_id,))
            return address
        self._write(self.path(address), seal(key, address, data))
        return address

    def get(self, conn: psycopg.Connection, address: bytes) -> bytes | None:
        row = conn.execute(
            "SELECT k.wrapped_key FROM perception.blob b JOIN perception.blob_key k ON k.id = b.key_id "
            "WHERE b.digest = %s",
            (address,),
        ).fetchone()
        if row is None:
            return None
        key = self._keys.unwrap(bytes(row[0]))
        try:
            sealed = self.path(address).read_bytes()
        except FileNotFoundError:
            return None
        data = open_sealed(key, address, sealed)
        if self.address(digest_of(data)) != address:
            raise BlobError("blob_digest_mismatch")
        return data

    def destroy(self, conn: psycopg.Connection, address: bytes) -> bool:
        """Delete the row and the key, and queue the file's removal for `drain_pending` (after commit). False
        when there was no such blob."""
        row = conn.execute(
            "DELETE FROM perception.blob WHERE digest = %s RETURNING key_id", (address,)
        ).fetchone()
        if row is None:
            return False
        if row[0] is not None:
            conn.execute("DELETE FROM perception.blob_key WHERE id = %s", (row[0],))
        conn.execute(
            "INSERT INTO perception.blob_unlink (address) VALUES (%s) ON CONFLICT (address) DO NOTHING",
            (address,),
        )
        return True

    def drain_pending(self, conn: psycopg.Connection) -> int:
        """Remove the files whose blobs were destroyed by committed transactions; returns how many are still
        queued (0 when done). `conn` must not be inside a transaction: each removal commits on its own."""
        if conn.info.transaction_status != pq.TransactionStatus.IDLE:
            raise BlobError("blob_drain_in_transaction")
        queued = [
            bytes(r[0])
            for r in conn.execute("SELECT address FROM perception.blob_unlink ORDER BY queued_at, address")
        ]
        left = 0
        for address in queued:
            try:
                with conn.transaction():
                    taken = conn.execute(
                        "DELETE FROM perception.blob_unlink WHERE address = %s RETURNING address", (address,)
                    ).fetchone()
                    if taken is None or self.has(conn, address):
                        continue  # drained already, or stored again: the file is the new blob's
                    self.path(address).unlink(missing_ok=True)  # the queue row goes only if this succeeds
            except OSError:
                left += 1
        return left

    def _readable(self, wrapped: bytes, address: bytes) -> bool:
        try:
            data = open_sealed(self._keys.unwrap(wrapped), address, self.path(address).read_bytes())
        except (BlobError, OSError):
            return False
        return self.address(digest_of(data)) == address

    def _rewrite(
        self, conn: psycopg.Connection, address: bytes, key_id: uuid.UUID | None, data: bytes
    ) -> None:
        """Write the file of a stored row again, under a fresh key that replaces the row's."""
        key = AESGCM.generate_key(bit_length=256)
        new_id = uuid.uuid4()
        conn.execute(
            "INSERT INTO perception.blob_key (id, wrapped_key) VALUES (%s, %s)",
            (new_id, self._keys.wrap(key)),
        )
        conn.execute("UPDATE perception.blob SET key_id = %s WHERE digest = %s", (new_id, address))
        if key_id is not None:
            conn.execute("DELETE FROM perception.blob_key WHERE id = %s", (key_id,))
        self._write(self.path(address), seal(key, address, data))

    def _write(self, path: Path, sealed: bytes) -> None:
        path.parent.mkdir(mode=_DIR_MODE, exist_ok=True)
        path.parent.chmod(_DIR_MODE)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")  # 0600
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(sealed)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


def seal(key: bytes, address: bytes, data: bytes) -> bytes:
    """One blob file's content: a fresh nonce and the AES-256-GCM ciphertext, the address as associated
    data."""
    nonce = secrets.token_bytes(_NONCE)
    return nonce + AESGCM(key).encrypt(nonce, data, address)


def open_sealed(key: bytes, address: bytes, sealed: bytes) -> bytes:
    """Decrypt one blob file's content with its unwrapped key; `BlobError("blob_unreadable")` when the key or
    the address is wrong. The caller checks the plaintext against the address (`BlobStore.get`)."""
    try:
        return AESGCM(key).decrypt(sealed[:_NONCE], sealed[_NONCE:], address)
    except (InvalidTag, ValueError):
        raise BlobError("blob_unreadable") from None
