-- ==========================================================================================================
-- The perception store, sixteenth migration: the indexes the candidate ranking's routes read
-- (store/candidates.py `rank`, spec 3.7 Q3 under its 100 ms bar). No table and no column changes.
-- 1. `actor_keys(actor_ids)`: the sender's ids of an observation as search tokens, "scheme:value" of each id
--    and "@domain" of each mailto id, lowercased (the same values the sender route compared row by row);
--    `obs_actor` indexes them (GIN), so a sender's address or domain finds its observations by index instead
--    of reading every support of a node.
-- 2. `obs_captured`: the observations by capture time, so the window route reads only the observations
--    within the widest window of the query's time and walks to the matters from them.
-- 3. `facet_node_all`: every version of a node's facets (`facet_node` holds the live ones only), so a card's
--    observations (those supporting the node or any of its facets) are two index lookups.
-- 4. `expect_missed`: the missed expectations (`expect_open` holds the open ones), which the ranking's open
--    sweep reads: a matter that awaits an event past its window is still a candidate of a late arrival.
-- User data: none in the definitions. The indexes hold what their columns hold (an address is user data:
-- it goes with its row, as the column does).
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

CREATE FUNCTION actor_keys(ids jsonb) RETURNS text[] LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT coalesce(array_agg(k ORDER BY k), '{}'::text[]) FROM (
        SELECT lower(x ->> 'scheme') || ':' || lower(x ->> 'value') AS k
        FROM jsonb_array_elements(CASE WHEN jsonb_typeof(ids) = 'array' THEN ids ELSE '[]' END) x
        UNION
        SELECT '@' || split_part(lower(x ->> 'value'), '@', 2)
        FROM jsonb_array_elements(CASE WHEN jsonb_typeof(ids) = 'array' THEN ids ELSE '[]' END) x
        WHERE lower(x ->> 'scheme') = 'mailto') t
    WHERE k IS NOT NULL
$$;

CREATE INDEX obs_actor ON observation USING gin (actor_keys(actor_ids));
CREATE INDEX obs_captured ON observation (t_captured);
CREATE INDEX facet_node_all ON facet (node_id);
CREATE INDEX expect_missed ON expectation (matter_id) WHERE state = 'missed';
