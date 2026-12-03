-- ==========================================================================================================
-- The perception store, twelfth migration: surprises (store/contradiction.py, spec 4.3 and 7's M5 row).
-- `surprise`: what code found that the store's own rows disagree on. Kind `contradiction`: two live facets
-- of a slot the catalog says is single-valued (`single` in types/nodes.toml: a key that names a thing, an
-- attribute that describes it), with different normalized values, each stated by its own support, the two
-- supports from independent observations (spec 3.5's independence), in one scope:
--   `entity`: one entity cluster (the nodes of one canonical id);
--   `role`:   the entities one matter binds in one role, attributes only (a second key in a role is a
--             second thing: identity's business, not a contradiction);
--   `event`:  one event, or the events code holds to be one (a `same_event` tie, migration 0010).
-- The row names the scope by a digest of its ids (`scope_key`), the slot (the facet's name, a catalog code),
-- the two facets, their nodes and the two supports; it holds no value and no text. `as_read` marks a pair in
-- which a side rests on a reading (a transcript, scene text): readings may contradict, and say so. `idem`
-- (a digest of the scope, the slot, the issuer and the two values) keeps one row per disagreement however
-- many supports state each value. A row whose disagreement no longer holds (a facet gone, an expired
-- support, a split) is `cleared`, and opens again if it comes back. A surprise never changes a grade or a
-- state: no grade, replay, candidate route or binder reads this table.
-- Erasure: the row goes with either support, either observation and either node.
-- User data: none in the columns; `idem` and `scope_key` are digests of ids and stored values, deleted with
-- the rows they name.
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

CREATE TABLE surprise (
    id              uuid PRIMARY KEY,
    kind            text NOT NULL CHECK (kind IN ('contradiction')),
    scope           text NOT NULL CHECK (scope IN ('entity', 'role', 'event')),
    scope_key       bytea NOT NULL CHECK (octet_length(scope_key) = 32),
    matter_id       uuid REFERENCES node ON DELETE SET NULL,
    slot            text NOT NULL,
    node_a          uuid NOT NULL REFERENCES node ON DELETE CASCADE,
    node_b          uuid NOT NULL REFERENCES node ON DELETE CASCADE,
    facet_a         uuid NOT NULL,
    facet_b         uuid NOT NULL,
    support_a       uuid NOT NULL REFERENCES support ON DELETE CASCADE,
    support_b       uuid NOT NULL REFERENCES support ON DELETE CASCADE,
    observation_a   bytea NOT NULL REFERENCES observation ON DELETE CASCADE,
    observation_b   bytea NOT NULL REFERENCES observation ON DELETE CASCADE,
    as_read         boolean NOT NULL,
    state           text NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'cleared')),
    idem            bytea NOT NULL UNIQUE CHECK (octet_length(idem) = 32),
    detected_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
    cleared_at      timestamptz,
    op_id           uuid NOT NULL,
    CHECK (facet_a <> facet_b AND support_a <> support_b AND observation_a <> observation_b),
    CHECK ((state = 'cleared') = (cleared_at IS NOT NULL))
);
CREATE INDEX surprise_scope ON surprise (scope_key);
CREATE INDEX surprise_matter ON surprise (matter_id) WHERE matter_id IS NOT NULL;
CREATE INDEX surprise_node_a ON surprise (node_a);
CREATE INDEX surprise_node_b ON surprise (node_b);
CREATE INDEX surprise_support_a ON surprise (support_a);
CREATE INDEX surprise_support_b ON surprise (support_b);
CREATE INDEX surprise_observation_a ON surprise (observation_a);
CREATE INDEX surprise_observation_b ON surprise (observation_b);

COMMENT ON COLUMN surprise.slot IS 'the facet name the two values disagree on: a catalog code';
COMMENT ON COLUMN surprise.scope_key IS 'a digest of the scope''s ids: the cluster, the matter and role, or the events';
COMMENT ON COLUMN surprise.idem IS 'a digest of the scope, slot, issuer and the two stored values: deleted with the row';
COMMENT ON COLUMN surprise.as_read IS 'a side rests on a reading (a transcript, scene text)';
