-- ==========================================================================================================
-- The perception store, fourteenth migration: stated times (perception/when.py, spec 4.2 V10).
-- A `when` pointer names words (or a record's field); code resolves them through the product's ICU path
-- against the observation's capture time and the user's zone, or keeps them as words. The support of slot
-- `when` now holds what code resolved:
--   `when_valid`     the stated period ([start, end) in UTC; an instant is [t, t]); NULL when the words did not
--                    resolve (they stay words: `quote` and `quote_sha` as before);
--   `when_precision` instant, day, week, month or year.
-- An event whose kind does not schedule a time (it reports what happened) takes the stated period as its
-- `node.valid`, so the replay orders "yesterday" in a chat before the mail that came first. The replay's
-- `when_time_or_key_changed` guard compares these periods (by structure), and the words' hashes only where
-- neither side resolved.
-- User data: none. A time code derived by code from the quoted words, kept with the row like `node.valid`
-- (rows, selectors and hashes stay until erasure; the words expire with `quote`), and deleted with the support.
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

ALTER TABLE support ADD COLUMN when_valid tstzrange;
ALTER TABLE support ADD COLUMN when_precision text
    CHECK (when_precision IN ('instant', 'day', 'week', 'month', 'year'));
ALTER TABLE support ADD CONSTRAINT support_when_check
    CHECK ((when_valid IS NULL) = (when_precision IS NULL) AND (when_valid IS NULL OR slot = 'when'));

COMMENT ON COLUMN support.when_valid IS 'the period a when pointer states, resolved by code; NULL: words kept';
COMMENT ON COLUMN support.when_precision IS 'the stated period''s precision: a code';
