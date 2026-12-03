-- ==========================================================================================================
-- The perception store, third migration: what ingest needs beyond 0001 (0002 is the foreign-key indexes).
-- 1. The source's key (source, subject, revision) is no longer unique. One mail through two channels is two
--    observations (the channel is hashed into the id), and a source can change an item without a new
--    revision (an edited draft, a record that reuses its number): each is a capture of its own and is
--    stored whatever arrives first, where a unique key would have kept only the first. Identity is the id.
-- 2. A revision that arrives before the observation it supersedes waits in `supersedes_pending` until that
--    one arrives; ingest then fills `observation.supersedes` and drops the wait. Arrival order never changes
--    the rows once both are in.
-- 3. The per-blob keys live in `blob_key`, in the database, never under the blob root: destroying a blob
--    deletes its row, its key and its file, so a copy of the file is unreadable.
-- 4. `same_capture`: the observations of one mail (the same RFC 5322 Message-ID, which the mail adapter
--    makes the subject) seen through another channel or another account (the same source and channel with
--    another id is the item changed in place, not a second copy). A view: nothing is written for it, so it
--    cannot depend on arrival order, and an erased observation leaves it with the observation.
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

ALTER TABLE observation DROP CONSTRAINT observation_source_subject_revision_key;
CREATE INDEX obs_source_key ON observation (source, subject, revision);
CREATE INDEX obs_mail_id ON observation (subject) WHERE sense = 'mail';

CREATE TABLE supersedes_pending (
    observation_id bytea PRIMARY KEY REFERENCES observation ON DELETE CASCADE,  -- the later revision, stored
    supersedes    bytea NOT NULL CHECK (octet_length(supersedes) = 32)          -- the earlier one, not yet in
);
CREATE INDEX supersedes_wait ON supersedes_pending (supersedes);

CREATE TABLE blob_key (
    id            uuid PRIMARY KEY,
    key           bytea NOT NULL CHECK (octet_length(key) = 32)                 -- AES-256-GCM; deleted on erasure
);
ALTER TABLE blob ADD CONSTRAINT blob_key_id_fkey FOREIGN KEY (key_id) REFERENCES blob_key;

CREATE VIEW same_capture AS
SELECT a.id AS observation_id, b.id AS other_id, a.channel AS channel, b.channel AS other_channel
FROM observation a
JOIN observation b ON b.sense = 'mail' AND b.subject = a.subject
    AND (b.source, b.channel) <> (a.source, a.channel)
WHERE a.sense = 'mail';
