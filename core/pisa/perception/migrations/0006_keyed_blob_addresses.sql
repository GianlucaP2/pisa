-- ==========================================================================================================
-- The perception store, sixth migration: blobs are addressed by a keyed hash, and their files are removed
-- only after commit.
-- 1. `blob.digest`, `part.blob_digest` and a blob part's `part.body_sha` hold the blob's address,
--    HMAC-SHA256(name key, sha-256 of the plaintext), not the sha-256 itself; a segment's `content_sha` that
--    hashes bytes, or a blob part's identity, is keyed the same way (`pisa.perception.store.ingest`). So a
--    backup of this database does not confirm that a known document is stored. The name key is derived from
--    the server's root secret, which SQL never sees: a store that already holds blobs or observations
--    cannot be converted here, and the migration refuses it rather than keep plaintext digests.
-- 2. `blob_unlink`: the files of blobs destroyed by a committed transaction, still to be removed. `destroy`
--    queues the address in its own transaction; `BlobStore.drain_pending` removes the file after commit and
--    then the row, one transaction each. A rollback leaves no queued row, so it never loses a file; a crash
--    before the drain leaves the row, and the next drain completes it. User data: none (addresses only).
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM blob) OR EXISTS (SELECT 1 FROM observation) THEN
        RAISE EXCEPTION 'perception 0006: the store holds plaintext blob digests; re-ingest into an empty store';
    END IF;
END
$$;

CREATE TABLE blob_unlink (
    address       bytea PRIMARY KEY CHECK (octet_length(address) = 32),         -- a destroyed blob's address
    queued_at     timestamptz NOT NULL DEFAULT now()
);

COMMENT ON COLUMN blob.digest IS
    'the address: HMAC-SHA256(name key, sha-256 of the plaintext), never the sha-256 itself';
COMMENT ON COLUMN part.blob_digest IS 'the blob''s address (blob.digest), never its plaintext sha-256';
COMMENT ON COLUMN part.body_sha IS
    'sha-256 of the text or canonical JSON; for a blob part, the blob''s address';
COMMENT ON COLUMN blob_unlink.address IS 'a destroyed blob''s address, its file still to be removed';
