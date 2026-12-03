-- ==========================================================================================================
-- The perception store, twenty-first migration: an expectation keeps when the store first knew of it (W9).
-- `expectation.known_at` is the valid-time instant at which the store first held the row: the `now` of the
-- caller whose writes derived it (the simulated instant in the simulator, the real one in the product),
-- stamped by `store.overdue.know`, never a server clock. The expectation rebuild never changes it (a row
-- derived again keeps it; a row derived anew after it was gone is known anew). The overdue check reads it
-- for one thing: a wait first known after its grace ran out (an item ingested late) holds its alarm for its
-- pending question until the end of the user's day on which it was first known, not of the day its grace
-- ran out, so the question can come before the alarm; the valve still ends at most one user-day after first
-- knowledge, and the alarm fires after it. A row not stamped yet (null) keeps the valve of its grace's day.
-- User data: none. A time.
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

ALTER TABLE expectation ADD COLUMN known_at timestamptz;
COMMENT ON COLUMN expectation.known_at IS
    'the valid-time instant the store first knew of the row (the writer''s now, never a server clock)';
