-- ==========================================================================================================
-- The perception store, eighth migration: what code's corroboration pass writes (store/copass.py, spec 3.5).
-- 1. `support.route`: for a support the pass adds, the structure fact it rests on: `thread` (one item names
--    the other as its thread, or both name one thread), `parent` (one replies to the other), `uid` (two
--    revisions of one record of one source), `soft_key` (the same key stated by a structured record a field
--    map read and by an independent observation). NULL for every other support.
-- 2. `support.partner_observation` and `partner_segment`: a structure fact ties two spans of two
--    observations. The support's own `observation_id` and `segment_id` are the edge's side; these are the
--    other side. Both sides are foreign keys that cascade, so the erasure of either observation, or of
--    either segment, deletes the support with it: a structure support never outlives one of its two ends.
--    An eraser must also regrade the targets of the supports whose partner it deletes (spec 3.3 step 4).
-- 3. A route is set only on a support code added (`structure`, or the `key_match` a soft key earns), and
--    then always with both partner columns.
-- User data: none in the new columns. Codes and ids only.
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

ALTER TABLE support ADD COLUMN route text CHECK (route IN ('thread', 'parent', 'uid', 'soft_key'));
ALTER TABLE support ADD COLUMN partner_observation bytea REFERENCES observation ON DELETE CASCADE;
ALTER TABLE support ADD COLUMN partner_segment bytea REFERENCES segment ON DELETE CASCADE;
ALTER TABLE support ADD CONSTRAINT support_route_partner CHECK (
    (route IS NULL AND partner_observation IS NULL AND partner_segment IS NULL)
    OR (route IS NOT NULL AND partner_observation IS NOT NULL AND partner_segment IS NOT NULL
        AND added_by = 'code' AND kind IN ('structure', 'key_match') AND segment_id IS NOT NULL
        AND partner_observation <> observation_id));

CREATE INDEX support_partner_obs ON support (partner_observation) WHERE partner_observation IS NOT NULL;
CREATE INDEX support_partner_seg ON support (partner_segment) WHERE partner_segment IS NOT NULL;

COMMENT ON COLUMN support.route IS 'the structure fact a code support of the corroboration pass rests on';
COMMENT ON COLUMN support.partner_observation IS 'the other end of a structure fact: the support dies with it';
COMMENT ON COLUMN support.partner_segment IS 'the span at the other end of a structure fact: the support dies with it';
