-- ==========================================================================================================
-- The perception store, seventh migration: what the model tools remember within one turn (tools/turn.py).
-- 1. `turn`: one model turn that calls the graph tools (an extraction call, a chat turn, the nightly pass on
--    one matter). It holds the turn's kind, the observation under read (if any), whether its context holds
--    outside text (spec 4.2 V12), and what the turn has spent of its budget (V2, `catalog/budgets.toml`).
--    A spend is one conditional UPDATE, so two calls of one turn running at once can never both take the
--    last unit. The row lives while the turn does: `end_turn` deletes it with what hangs from it.
-- 2. `turn_segment`: the segments the turn's context showed, or a read tool returned in it (V3: a pointer
--    names a segment "shown in this call or returned by a read tool in this turn"). A segment id is derived
--    from content, so the row goes with the segment (an erasure deletes it).
-- 3. `turn_ref`: the node and edge ids the turn showed (candidate cards, read results, the nodes and edges it
--    made): the ids a call may name (the model never invents an id). They are random ids, not content.
-- 4. `facet.strength` gains `soft`: a key the catalog declares whose type has no standard validator (V7's
--    key guard) is stored `soft` until it is corroborated. A soft key is no hard key: it is not unique
--    (`facet_live_key` is for `key` only), it confirms no edge and accepts no merge.
-- User data: none in the new tables. Ids, codes and counts only.
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

CREATE TABLE turn (
    id              uuid PRIMARY KEY,
    kind            text NOT NULL CHECK (kind IN ('extraction', 'chat', 'nightly')),
    observation_id  bytea REFERENCES observation ON DELETE SET NULL,   -- the observation under read
    outside         boolean NOT NULL,                                  -- its context holds outside text
    nodes           int NOT NULL DEFAULT 0 CHECK (nodes >= 0),         -- spent this turn
    edges           int NOT NULL DEFAULT 0 CHECK (edges >= 0),
    merges          int NOT NULL DEFAULT 0 CHECK (merges >= 0),
    reads           int NOT NULL DEFAULT 0 CHECK (reads >= 0),
    started_at      timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX turn_obs ON turn (observation_id) WHERE observation_id IS NOT NULL;

CREATE TABLE turn_segment (
    turn_id     uuid NOT NULL REFERENCES turn ON DELETE CASCADE,
    segment_id  bytea NOT NULL REFERENCES segment ON DELETE CASCADE,
    how         text NOT NULL CHECK (how IN ('shown', 'read')),
    PRIMARY KEY (turn_id, segment_id)
);
CREATE INDEX turn_segment_seg ON turn_segment (segment_id);

CREATE TABLE turn_ref (
    turn_id  uuid NOT NULL REFERENCES turn ON DELETE CASCADE,
    kind     text NOT NULL CHECK (kind IN ('node', 'edge')),
    ref      uuid NOT NULL,
    PRIMARY KEY (turn_id, kind, ref)
);

ALTER TABLE facet DROP CONSTRAINT facet_strength_check;
ALTER TABLE facet ADD CONSTRAINT facet_strength_check
    CHECK (strength IN ('key', 'soft', 'structure', 'name', 'attribute', 'appearance'));

COMMENT ON COLUMN turn.observation_id IS 'the observation under read: nulled by its erasure';
COMMENT ON COLUMN turn_segment.segment_id IS 'a segment the turn showed or read: deleted with the segment';
