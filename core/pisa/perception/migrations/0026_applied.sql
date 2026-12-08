-- ==========================================================================================================
-- The perception store, twenty-sixth migration: the `applied` card (contract 2.10; store/replay.py,
-- store/questions.py, live/reply.py).
-- 1. `question.kind` gains `applied`: a step the owner's key promotion applied with no question
--    (`replay.BY_KEY_PROMOTION`), shown as one card that asks nothing and offers one reply, `undo`. `about`
--    names the matter, the step's `part_of` edge and its event; `options` the state the step led to. It is
--    released at once, outside the day's budget, and expires as the other questions do.
-- 2. `question.reply` gains `undo`: the user took the promoted step back. The card is decided (`answered`),
--    and from then on the replay holds that step as if the promotion had not applied it.
-- 3. `question.undone_by`: the op id (the signed challenge's nonce) of that undo, so the same undo again
--    answers its first result.
-- User data: none. Ids, codes and times.
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

ALTER TABLE question DROP CONSTRAINT question_kind_check;
ALTER TABLE question ADD CONSTRAINT question_kind_check CHECK (kind IN (
    'link', 'identity', 'overdue', 'contradiction', 'confirm_step', 'confirm_matter', 'lookalike', 'applied'));
ALTER TABLE question DROP CONSTRAINT question_reply_check;
ALTER TABLE question ADD CONSTRAINT question_reply_check
    CHECK (reply IN ('yes', 'no', 'not_now', 'never', 'undo'));
ALTER TABLE question ADD COLUMN undone_by text;
COMMENT ON COLUMN question.reply IS 'the user''s reply: a code (yes, no, not_now, never; undo for an applied card)';
COMMENT ON COLUMN question.undone_by IS 'an applied card''s signed undo: its op id (the challenge nonce)';
