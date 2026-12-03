-- ==========================================================================================================
-- The perception store, tenth migration: mention links and event agreement (store/mentions.py,
-- store/copass.py, spec 3.5).
-- 1. `mention`: a segment tied by code, after a plan runs, to a known entity it mentions: `route` `stated`
--    (it states the entity's live key, soft key or name facet whole; `facet` is that facet's name, a code
--    such as `order_number`) or `author` (it is the words of the observation's actor, whom the store knows
--    by structure; `facet` is empty). A mention is evidence that the span names the entity, and nothing
--    more: it is not a support, so no grade, no key, no merge, no candidate route and no evidence locality
--    reads it. One row per (entity node, segment). `as_read` marks a mention found in a reading (a
--    transcript, scene text). The row goes with its node, its observation and its segment (erasure by
--    provenance).
-- 2. `support.route` gains `same_event`: two event nodes of one kind in one matter, from two independent
--    observations that share a structural tie (the same key value stated in both, the same record id, the
--    same thread), are one event; code's corroboration pass gives each of their `part_of` edges a
--    `structure` support whose other end is the other edge's span (migration 0008's partner columns).
-- User data: none in the new columns. Ids and codes only.
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

CREATE TABLE mention (
    node_id         uuid NOT NULL REFERENCES node ON DELETE CASCADE,
    segment_id      bytea NOT NULL REFERENCES segment ON DELETE CASCADE,
    observation_id  bytea NOT NULL REFERENCES observation ON DELETE CASCADE,
    route           text NOT NULL CHECK (route IN ('stated', 'author')),
    facet           text NOT NULL,
    as_read         boolean NOT NULL DEFAULT false,
    added_by        text NOT NULL DEFAULT 'code' CHECK (added_by = 'code'),
    added_at        timestamptz NOT NULL DEFAULT clock_timestamp(),
    op_id           uuid NOT NULL,
    PRIMARY KEY (node_id, segment_id),
    CONSTRAINT mention_route_facet CHECK ((route = 'author') = (facet = ''))
);
CREATE INDEX mention_segment ON mention (segment_id);
CREATE INDEX mention_observation ON mention (observation_id);

COMMENT ON COLUMN mention.route IS 'how code found the mention: stated (a facet value whole) or author';
COMMENT ON COLUMN mention.facet IS 'the facet name whose value the span states: a code';
COMMENT ON COLUMN mention.as_read IS 'the mention was found in a reading, never in source text';

ALTER TABLE support DROP CONSTRAINT support_route_check;
ALTER TABLE support ADD CONSTRAINT support_route_check
    CHECK (route IN ('thread', 'parent', 'uid', 'soft_key', 'same_event'));
