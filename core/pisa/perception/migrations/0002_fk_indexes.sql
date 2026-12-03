-- ==========================================================================================================
-- The perception store, second migration: indexes on the referencing side of foreign keys, measured on the
-- 10^6-edge bench (sim/reports/m2-bench.md).
-- 1. Erasure: deleting an observation cascades to its segments, and every deleted segment is looked up in
--    `support.segment_id` and `segment.quote_of`; without an index each lookup scans the table. The same holds
--    for `observation.supersedes`, `question.answer_observation`, `model_output.observation_id` and
--    `matter_state.event_id`.
-- 2. "As believed on day D" (a node's edges at a past system time): `edge_out` and `edge_in` cover only the
--    current versions, so a read of closed versions needs plain indexes on both ends.
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

CREATE INDEX support_segment ON support (segment_id) WHERE segment_id IS NOT NULL;
CREATE INDEX seg_quote_of ON segment (quote_of) WHERE quote_of IS NOT NULL;
CREATE INDEX obs_supersedes ON observation (supersedes) WHERE supersedes IS NOT NULL;
CREATE INDEX question_answer ON question (answer_observation) WHERE answer_observation IS NOT NULL;
CREATE INDEX model_output_obs ON model_output (observation_id) WHERE observation_id IS NOT NULL;
CREATE INDEX matter_state_event ON matter_state (event_id);
CREATE INDEX edge_from_all ON edge (from_id);
CREATE INDEX edge_to_all ON edge (to_id);
