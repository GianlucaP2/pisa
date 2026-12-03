-- ==========================================================================================================
-- The perception store, thirteenth migration: expectations, overdue surprises and the priming record
-- (store/expectation.py and store/overdue.py; spec 3.6, 5.2 and 7's M5 row, T5.3 and T5.4).
-- 1. `expectation` (migration 0001) is rebuilt from every replay: per state a matter enters, the playbook's
--    expected events (`expect`). `opened_by` is the event whose step entered the state (the window counts
--    from it); `moves_state` copies the playbook's flag (false: an expected check, such as a calendar row).
--    `time_window` may be unbounded above: a window the code cannot resolve yet (a stated date, a facet's
--    time) awaits with no due time and is never missed. `state` is `open`, `met` (by `met_by`, an event of
--    the matter), `cancelled` (the matter left the state first) or `missed` (the overdue check found its
--    window ended: only the check sets it; a later rebuild keeps it until an event meets it).
-- 2. `surprise` (migration 0012) gains the kind `overdue`, in the scope `matter`: an expectation past its
--    window, with `on_miss` other than `ignore`. The row names the matter (`node_a`, also `matter_id`), the
--    event that opened the expectation (`node_b`: the row goes with either), the expectation
--    (`expectation_id`), the expected event kind (`slot`, a catalog code) and the due time (`due_at`). A late
--    arrival that meets it **withdraws** it: `state = 'withdrawn'`, `withdrawn_at` (the transaction that saw
--    it met) and `met_by` (the event). A row whose expectation is no longer derived is `cleared`. The
--    contradiction columns are now required of contradictions only.
-- 3. `priming`: the priming set of an extraction call (record-only: never shown to a model yet), one row
--    per (observation, expectation): the open expectation of the observation's sense whose window holds its
--    time, its matter, the expected event kind, the cue paths (catalog codes) and the live facets the cues
--    name (ids, never values).
-- 4. `expectation` (never written before), `matter_state` and `matter_head` are emptied: they are caches of the replay, and every matter is
--    replayed again at the next nightly pass (`replay.stale`), which builds its expectations.
-- User data: none. Ids, codes, times and digests of ids.
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

DELETE FROM expectation;
ALTER TABLE expectation ADD COLUMN opened_by uuid NOT NULL REFERENCES node ON DELETE CASCADE;
ALTER TABLE expectation ADD COLUMN moves_state boolean NOT NULL;
ALTER TABLE expectation ADD COLUMN missed_at timestamptz;
ALTER TABLE expectation ADD CONSTRAINT expectation_missed_at
    CHECK ((state = 'missed') = (missed_at IS NOT NULL));
CREATE INDEX expectation_matter ON expectation (matter_id);
CREATE INDEX expectation_opened_by ON expectation (opened_by);
CREATE INDEX expectation_met_by ON expectation (met_by) WHERE met_by IS NOT NULL;
COMMENT ON COLUMN expectation.event_type IS 'the expected event kind, or alternatives "a|b": catalog codes';
COMMENT ON COLUMN expectation.opened_by IS 'the event whose step entered the state the window counts from';

ALTER TABLE surprise DROP CONSTRAINT surprise_kind_check;
ALTER TABLE surprise ADD CONSTRAINT surprise_kind_check CHECK (kind IN ('contradiction', 'overdue'));
ALTER TABLE surprise DROP CONSTRAINT surprise_scope_check;
ALTER TABLE surprise ADD CONSTRAINT surprise_scope_check CHECK (scope IN ('entity', 'role', 'event', 'matter'));
ALTER TABLE surprise DROP CONSTRAINT surprise_state_check;
ALTER TABLE surprise ADD CONSTRAINT surprise_state_check CHECK (state IN ('open', 'cleared', 'withdrawn'));
ALTER TABLE surprise ALTER COLUMN facet_a DROP NOT NULL;
ALTER TABLE surprise ALTER COLUMN facet_b DROP NOT NULL;
ALTER TABLE surprise ALTER COLUMN support_a DROP NOT NULL;
ALTER TABLE surprise ALTER COLUMN support_b DROP NOT NULL;
ALTER TABLE surprise ALTER COLUMN observation_a DROP NOT NULL;
ALTER TABLE surprise ALTER COLUMN observation_b DROP NOT NULL;
ALTER TABLE surprise ALTER COLUMN as_read DROP NOT NULL;
ALTER TABLE surprise ADD COLUMN expectation_id uuid;
ALTER TABLE surprise ADD COLUMN due_at timestamptz;
ALTER TABLE surprise ADD COLUMN withdrawn_at timestamptz;
ALTER TABLE surprise ADD COLUMN met_by uuid REFERENCES node ON DELETE SET NULL;
ALTER TABLE surprise ADD CONSTRAINT surprise_shape CHECK (
    (kind = 'contradiction' AND scope <> 'matter' AND facet_a IS NOT NULL AND facet_b IS NOT NULL
        AND support_a IS NOT NULL AND support_b IS NOT NULL AND observation_a IS NOT NULL
        AND observation_b IS NOT NULL AND as_read IS NOT NULL AND expectation_id IS NULL AND due_at IS NULL
        AND state <> 'withdrawn')
    OR (kind = 'overdue' AND scope = 'matter' AND matter_id = node_a AND expectation_id IS NOT NULL
        AND due_at IS NOT NULL AND facet_a IS NULL AND support_a IS NULL AND observation_a IS NULL));
ALTER TABLE surprise ADD CONSTRAINT surprise_withdrawn
    CHECK ((state = 'withdrawn') = (withdrawn_at IS NOT NULL) AND (met_by IS NULL OR state = 'withdrawn'));
CREATE INDEX surprise_expectation ON surprise (expectation_id) WHERE expectation_id IS NOT NULL;
CREATE INDEX surprise_met_by ON surprise (met_by) WHERE met_by IS NOT NULL;
COMMENT ON COLUMN surprise.expectation_id IS 'an overdue: the expectation past its window (no key: rebuilt rows)';
COMMENT ON COLUMN surprise.met_by IS 'a withdrawn overdue: the event whose late arrival met the expectation';

CREATE TABLE priming (
    observation_id  bytea NOT NULL REFERENCES observation ON DELETE CASCADE,
    expectation_id  uuid NOT NULL,
    matter_id       uuid NOT NULL REFERENCES node ON DELETE CASCADE,
    event_type      text NOT NULL,
    cues            text[] NOT NULL,
    facets          uuid[] NOT NULL,
    recorded_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (observation_id, expectation_id)
);
CREATE INDEX priming_matter ON priming (matter_id);
COMMENT ON COLUMN priming.cues IS 'the expectation''s cue paths: catalog codes';
COMMENT ON COLUMN priming.facets IS 'the live facets the cues name when recorded: ids, never values';

DELETE FROM matter_state;
DELETE FROM matter_head;
