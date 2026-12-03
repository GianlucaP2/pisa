-- ==========================================================================================================
-- The perception store, eighteenth migration: the question manager and the user's answers (spec 3.5, 4.4's
-- owner tools row, 7's M6 row; store/questions.py, store/answers.py).
-- 1. `question.kind` gains `confirm_matter` (the one tap that confirms a matter the user opened and its key
--    facts) and `lookalike` (a look-alike sender's surprise). `about` lists the doubts a question settles,
--    each {kind, id}: `edge` (a held step's `part_of` edge, or a proposed `same_as` edge), `standing` (a
--    provisional matter), `surprise` (a contradiction, an overdue or a look-alike), and the context the
--    question names (`matter`, `node`), which settles nothing by itself.
-- 2. The question's life, in codes and times: `released_at` (the manager released it within the day's
--    budget), `expires_at` (unanswered by then, it expires and its doubts stay "still proposed"),
--    `answered_at`, `reply` (yes, no, not_now, never) and `choice` (the side the user picked of a
--    contradiction: a or b). `answer_observation` (migration 0001) is the user's answer: an `owner_proven`
--    observation. A `not_now` puts the question back to `candidate` with `ask_window` starting later; a
--    `never` dismisses it for good.
-- 3. `support.verdict`: an `owner` support says yes or no. A yes (or no verdict: an attestation) counts for
--    the grade (`confirmed` by the owner); a no counts nothing and holds the edge `rejected` while it stands.
--    Erasing the answer removes the support, and the regrade undoes the verdict.
-- 4. `absence`: the user's no to an overdue question, an owner-confirmed absence: the awaited event has not
--    happened. It names the matter, the expectation's line (`rule_ref`) and the event that opened it
--    (`opened_by`), and rests on the answer's observation: the expectation rebuild (store.expectation) arms
--    the line again with the window and the follow-up its playbook names (`after_no`), and the erasure of
--    the answer deletes the row, so the rebuild undoes it.
-- User data: none. Ids, codes and times. `choice` and `reply` are codes; the answer's own observation holds
-- what the user tapped, under its retention class (`owner_statement`).
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

ALTER TABLE question DROP CONSTRAINT question_kind_check;
ALTER TABLE question ADD CONSTRAINT question_kind_check CHECK (kind IN (
    'link', 'identity', 'overdue', 'contradiction', 'confirm_step', 'confirm_matter', 'lookalike'));
ALTER TABLE question ADD COLUMN released_at timestamptz;
ALTER TABLE question ADD COLUMN expires_at timestamptz;
ALTER TABLE question ADD COLUMN answered_at timestamptz;
ALTER TABLE question ADD COLUMN reply text CHECK (reply IN ('yes', 'no', 'not_now', 'never'));
ALTER TABLE question ADD COLUMN choice text CHECK (choice IN ('a', 'b'));
ALTER TABLE question ADD CONSTRAINT question_released
    CHECK (state NOT IN ('released', 'answered', 'expired') OR released_at IS NOT NULL);
ALTER TABLE question ADD CONSTRAINT question_answered
    CHECK ((state = 'answered') = (reply IS NOT NULL AND answered_at IS NOT NULL) OR state = 'dismissed');
CREATE INDEX question_state ON question (state, released_at);
COMMENT ON COLUMN question.reply IS 'the user''s reply: a code (yes, no, not_now, never)';
COMMENT ON COLUMN question.choice IS 'a contradiction''s side the user picked: a code (a, b)';

ALTER TABLE support ADD COLUMN verdict text
    CHECK (verdict IS NULL OR (kind = 'owner' AND verdict IN ('yes', 'no')));
COMMENT ON COLUMN support.verdict IS 'an owner support''s yes or no (NULL: an attestation, counted as yes)';

CREATE TABLE absence (
    id              uuid PRIMARY KEY,
    matter_id       uuid NOT NULL REFERENCES node ON DELETE CASCADE,
    expectation_id  uuid NOT NULL,
    rule_ref        text NOT NULL,
    opened_by       uuid NOT NULL REFERENCES node ON DELETE CASCADE,
    observation_id  bytea NOT NULL REFERENCES observation ON DELETE CASCADE,
    said_at         timestamptz NOT NULL
);
CREATE INDEX absence_matter ON absence (matter_id);
CREATE INDEX absence_opened_by ON absence (opened_by);
CREATE INDEX absence_observation ON absence (observation_id);
COMMENT ON COLUMN absence.observation_id IS 'the user''s answer: the absence goes with it';
