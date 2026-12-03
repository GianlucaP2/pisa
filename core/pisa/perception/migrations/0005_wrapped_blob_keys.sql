-- ==========================================================================================================
-- The perception store, fifth migration: per-blob keys are stored wrapped, never in the clear.
-- `blob_key.key` (a raw AES-256 key) becomes `blob_key.wrapped_key`: the same key wrapped with AES key wrap
-- (RFC 3394, 40 bytes) under a key derived from the server's root secret (HKDF-SHA256; see
-- `pisa.perception.store.blobs`). With it, blob files are named by an HMAC of the digest under a second
-- derived key, not by the digest. So a backup of this database and of the blob files decrypts nothing
-- without the root secret. User data: none in this table (keys only); a row is deleted with its blob.
-- A store that already holds raw keys cannot be converted here (SQL never sees the root secret) and its
-- files have the old names: the migration refuses it rather than leave keys in the clear.
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM blob_key) THEN
        RAISE EXCEPTION 'perception 0005: blob_key holds unwrapped keys; re-ingest into an empty store';
    END IF;
END
$$;

ALTER TABLE blob_key RENAME COLUMN key TO wrapped_key;
ALTER TABLE blob_key DROP CONSTRAINT blob_key_key_check;
ALTER TABLE blob_key ADD CONSTRAINT blob_key_wrapped_key_check CHECK (octet_length(wrapped_key) = 40);
COMMENT ON COLUMN blob_key.wrapped_key IS
    'the per-blob AES-256 key, AES-KW-wrapped under a key derived from the root secret; deleted on erasure';
