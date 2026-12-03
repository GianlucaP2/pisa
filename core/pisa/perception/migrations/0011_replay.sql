-- ==========================================================================================================
-- The perception store, eleventh migration: the matter state replay (store/replay.py, spec 3.6).
-- 1. `question.kind` gains `confirm_step`: a step the replay held because a terminal or money-moving
--    transition needs a `confirmed` link (V14, the D-152 rule) becomes a question candidate. Its `about`
--    names the matter, the `part_of` edge and the event ([{kind, id}]); its `options` are codes
--    ([{"code": "confirm", "to": <state>}, {"code": "reject"}]); `value` and `cost` are 0 until the question
--    manager prices it (M6).
-- `matter_state` and `matter_head` (migration 0001) hold the replay's records and head unchanged: ids, codes,
-- times and hashes, no user data. `matter_state.reasons` is the outcome (`applied`, or the held reason:
-- restates, again, opens, context, unexpected, outside_only, needs_confirmation, hypothesis), then the rule
-- (`rule.<i>`) and the edge's grade.
-- 2. `support.route` gains `party_key` (A1's ruling b, store/copass.py): one soft key of the matter's side stated
--    whole in two independent mails, both from the matter's own party or carrier by structure (the sender's
--    authenticated domain, else its address, against the party's `email` or `domain` facet). It
--    corroborates and never confirms.
-- User data: none. Ids and codes only.
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

ALTER TABLE question DROP CONSTRAINT question_kind_check;
ALTER TABLE question ADD CONSTRAINT question_kind_check
    CHECK (kind IN ('link', 'identity', 'overdue', 'contradiction', 'confirm_step'));
CREATE INDEX question_about ON question USING gin (about jsonb_path_ops);

ALTER TABLE support DROP CONSTRAINT support_route_check;
ALTER TABLE support ADD CONSTRAINT support_route_check
    CHECK (route IN ('thread', 'parent', 'uid', 'soft_key', 'same_event', 'party_key'));
