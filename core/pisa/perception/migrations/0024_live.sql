-- ==========================================================================================================
-- The perception store, the live loop's queue and state (live/, design 1.2).
-- `live` is one row of settings (never content; written by the first "on", none before it): whether reading is on, the instant it started (no mail sent
-- before it is read), a high-water mark over the synced mail, the last full hour the hour pass ran for, and
-- the code that paused the loop. `intake` is the queue: one row per source item (a mail's Gmail id, which
-- is an id of user data: the eraser deletes the rows of the mail it erases, `store/erase.py`). A state, never
-- text; `code` says why an item was skipped or failed.
-- The plan cache is `model_output` (0001): its key is (input_sha, prompt_version, slot), written before the
-- plan runs and deleted in the transaction that stores it; `kept_at` ages a plan the night deletes.
-- The roles' grants come from 0022's default privileges. User data: `intake.source_ref`.
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

CREATE TABLE live (
    one           boolean PRIMARY KEY DEFAULT true CHECK (one),
    enabled       boolean NOT NULL DEFAULT false,
    started_at    timestamptz,      -- the opt-in instant: no mail sent before it is read
    stopped_at    timestamptz,
    enqueued_thru timestamptz,      -- high-water mark over email_messages.fetched_at
    hour_checked  timestamptz,      -- the last full hour the hour pass ran for
    paused        jsonb             -- {code, since}: codes only
);

CREATE TABLE intake (
    sense          text NOT NULL,
    source_ref     text NOT NULL,
    sent_at        timestamptz NOT NULL,
    enqueued_at    timestamptz NOT NULL,
    state          text NOT NULL CHECK (state IN ('pending', 'done', 'skipped', 'failed')),
    code           text,
    attempts       smallint NOT NULL DEFAULT 0,
    next_try       timestamptz,
    observation_id bytea REFERENCES observation ON DELETE SET NULL,
    done_at        timestamptz,
    PRIMARY KEY (sense, source_ref)
);
CREATE INDEX intake_pending ON intake (sent_at, source_ref) WHERE state = 'pending';
CREATE INDEX intake_observation ON intake (observation_id) WHERE observation_id IS NOT NULL;
COMMENT ON COLUMN intake.source_ref IS 'user data: erased with the mail it names';

ALTER TABLE model_output ADD COLUMN kept_at timestamptz NOT NULL DEFAULT now();
