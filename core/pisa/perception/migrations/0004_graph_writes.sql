-- ==========================================================================================================
-- The perception store, fourth migration: what the versioned graph writes need (store/graph.py).
-- 1. `edge.tx` and `facet.tx`: the transaction that wrote the version (its 64-bit id, which never wraps). A
--    version written by the transaction still open is not history yet: nobody else has seen it. The guard
--    lets that transaction rewrite it in place (its grade, status and maker's fields, never its key, its
--    version number or its system time), and still refuses to close it, so a transaction leaves at most one
--    new version per edge or facet (spec 3.2): a second change in the same transaction rewrites the first.
--    Committed versions stay as before: they can only be closed, and only erasure deletes them.
-- 2. `node.idem`: the digest of V11's inputs (the type, the key facets, the evidence set), so the same
--    creation twice finds the same node. The node's id is random, not that digest: the journal
--    (`change_log`) keeps ids for ever, and an id derived from content would outlive its erasure (spec 3.3
--    step 6). The digest lives on the node row and is deleted with it.
-- 3. `edge_relation`: the lookup of an edge by its relation (both ends, the type), any version, which
--    `create_edge` makes before it writes (an edge is one relation, whatever evidence each write brings).
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

ALTER TABLE edge ADD COLUMN tx xid8 NOT NULL DEFAULT pg_current_xact_id();
ALTER TABLE facet ADD COLUMN tx xid8 NOT NULL DEFAULT pg_current_xact_id();
ALTER TABLE node ADD COLUMN idem bytea UNIQUE CHECK (octet_length(idem) = 32);
COMMENT ON COLUMN edge.tx IS 'the transaction that wrote this version';
COMMENT ON COLUMN facet.tx IS 'the transaction that wrote this version';
COMMENT ON COLUMN node.idem IS 'a digest of user data (keys, evidence): deleted with the node';

CREATE INDEX edge_relation ON edge (from_id, to_id, type);

CREATE OR REPLACE FUNCTION versioned_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF current_setting('perception.erasing', true) = 'on' THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION 'append-only: only erasure deletes a version';
    END IF;
    IF OLD.tx = pg_current_xact_id() THEN
        IF NOT upper_inf(OLD.sys) OR NEW.sys <> OLD.sys OR NEW.tx <> OLD.tx
           OR (to_jsonb(NEW) - ARRAY['grade', 'confirmed_by', 'status', 'reason', 'agent', 'op_id'])
              <> (to_jsonb(OLD) - ARRAY['grade', 'confirmed_by', 'status', 'reason', 'agent', 'op_id']) THEN
            RAISE EXCEPTION 'append-only: one version per transaction, rewritten only in its grade and status';
        END IF;
        RETURN NEW;
    END IF;
    IF NOT upper_inf(OLD.sys) OR lower(NEW.sys) <> lower(OLD.sys)
       OR (to_jsonb(NEW) - 'sys') <> (to_jsonb(OLD) - 'sys') THEN
        RAISE EXCEPTION 'append-only: a version can only be closed';
    END IF;
    RETURN NEW;
END $$;
