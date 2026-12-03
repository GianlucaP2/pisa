-- ==========================================================================================================
-- The perception store, ninth migration: what the binder decided (store/binder.py, spec 3.5).
-- `binding`: one row per structured observation a field map would have opened a new matter for, with the
-- binder's outcome: `bound` (it proposed `matter_id`, and the record's event joined it by a code-made
-- hypothesis), `below_bar`, `ambiguous` (the best did not lead the next by the margin) or `no_candidate`
-- (a new matter was opened as before). It keeps the best candidate's score and feature codes, the next
-- one's score, how many candidates were scored, and the digest of the weights used, so "why was this record
-- joined to that matter?" has an answer in codes. The row goes with its observation (erasure) and with the
-- matter it names.
-- User data: none. Ids, codes, scores and a digest only.
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

CREATE TABLE binding (
    observation_id  bytea PRIMARY KEY REFERENCES observation ON DELETE CASCADE,
    matter_id       uuid REFERENCES node ON DELETE CASCADE,
    outcome         text NOT NULL CHECK (outcome IN ('bound', 'below_bar', 'ambiguous', 'no_candidate')),
    score           double precision,
    runner_up       double precision,
    features        text[] NOT NULL DEFAULT '{}',
    candidates      int NOT NULL CHECK (candidates >= 0),
    weights_digest  bytea NOT NULL CHECK (octet_length(weights_digest) = 32),
    decided_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((outcome = 'bound') = (matter_id IS NOT NULL))
);
CREATE INDEX binding_matter ON binding (matter_id) WHERE matter_id IS NOT NULL;

COMMENT ON COLUMN binding.matter_id IS 'the matter the binder proposed: the row is deleted with it';
