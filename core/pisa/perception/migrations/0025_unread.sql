-- ==========================================================================================================
-- The perception store, twenty-fifth migration: `unread` (store/replay.py `mark_unread`, `EventIn.unread_before`).
-- One row per observation whose model answer was not the plan's schema, after the call's one retry: the item
-- is stored with an empty plan, and the row says the empty plan is "could not be read", not "shows nothing".
-- The replay holds as a proposal an opening step, on outside text alone, whose thread has such an item
-- captured earlier (the item may have held the matter's first word). The row is removed when the item is
-- stored again with a plan the model did give.
-- User data: none. An observation id. The row goes with its observation (erasure, retention).
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

CREATE TABLE unread (
    observation_id bytea PRIMARY KEY REFERENCES observation ON DELETE CASCADE
);
