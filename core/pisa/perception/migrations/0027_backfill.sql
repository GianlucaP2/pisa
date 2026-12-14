-- ==========================================================================================================
-- The perception store, twenty-seventh migration: the one read of the past days (D-188; live/queue.py,
-- live/state.py, services/perception_live.py).
-- 1. `live` gains the past-days read's own state, one read for each opt-in (`set_on` clears it):
--    `backfill_days` (1 to 30, what the user signed), `backfill_at` (when it was queued), `backfill_mails`
--    (how many mails it stated before it ran), `backfill_cap_eur` (its own cap: the count times the item cap)
--    and `backfill_stopped` (`cap` when the cap ended it, `fetch_failed` when the window
--    could not be fetched, `stopped` when the user stopped it; a code only).
-- 2. `intake.backfill` marks the rows that read adds, so they run on its own cap, not the day's, and so a
--    matter they settled inside the window is not asked about (`questions.refresh`).
-- User data: none. Counts, codes, amounts and times.
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

ALTER TABLE live
    ADD COLUMN backfill_days smallint CHECK (backfill_days BETWEEN 1 AND 30),
    ADD COLUMN backfill_at timestamptz,
    ADD COLUMN backfill_mails integer CHECK (backfill_mails >= 0),
    ADD COLUMN backfill_cap_eur numeric(12, 6) CHECK (backfill_cap_eur >= 0),
    ADD COLUMN backfill_stopped text CHECK (backfill_stopped IN ('cap', 'fetch_failed', 'stopped'));
ALTER TABLE intake ADD COLUMN backfill boolean NOT NULL DEFAULT false;
COMMENT ON COLUMN live.backfill_days IS 'the days the user signed for the one past-days read; null: none yet in this opt-in';
COMMENT ON COLUMN intake.backfill IS 'a row of the past-days read: it runs on its own cap';
