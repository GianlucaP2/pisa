-- ==========================================================================================================
-- The perception store, twentieth migration: a missed expectation keeps when it was missed (W8-1).
-- `expectation.missed_at` (migration 0013) was set only while the row is `missed`. It now stays on a row that
-- was missed and later became `met` or `cancelled` (a later step met it, or the matter left the state that
-- awaited it), as the instant the overdue check found it missed. So undoing that step (erasing the user's yes
-- that made it, store/answers.py) re-derives the row as awaited and the rebuild finds it `missed` again at the
-- same instant (store/expectation.py): the world is what it was before the answer, byte for byte. A `missed`
-- row still has `missed_at`. No reader takes `missed_at` for a state.
-- User data: none. A time.
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

ALTER TABLE expectation DROP CONSTRAINT expectation_missed_at;
ALTER TABLE expectation ADD CONSTRAINT expectation_missed_at CHECK (state <> 'missed' OR missed_at IS NOT NULL);
COMMENT ON COLUMN expectation.missed_at IS
    'when the overdue check found the row missed; kept once it is met or cancelled, so an undo restores it';
