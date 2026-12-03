-- ==========================================================================================================
-- The perception store, expiry's guard (store/expire.py, design 4.2).
-- Expiry nulls the text a retention period has run out for: `facet.value_shown`, `edge.reason` and
-- `edge.label` of a free label. The two tables are append-only (`versioned_guard`: a version can only be
-- closed), so expiry needs its own way in, as erasure has: the setting `perception.expiring = 'on'` lets an
-- UPDATE change exactly those three columns to NULL and nothing else. Every version of a row is emptied, the
-- history kept. User data: none added; this removes it.
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

CREATE OR REPLACE FUNCTION versioned_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF current_setting('perception.erasing', true) = 'on' THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION 'append-only: only erasure deletes a version';
    END IF;
    IF current_setting('perception.expiring', true) = 'on' THEN
        IF (to_jsonb(NEW) - ARRAY['value_shown', 'reason', 'label'])
               <> (to_jsonb(OLD) - ARRAY['value_shown', 'reason', 'label'])
           OR (to_jsonb(NEW) -> 'value_shown' IS DISTINCT FROM to_jsonb(OLD) -> 'value_shown'
               AND coalesce(jsonb_typeof(to_jsonb(NEW) -> 'value_shown'), 'null') <> 'null')
           OR (to_jsonb(NEW) -> 'reason' IS DISTINCT FROM to_jsonb(OLD) -> 'reason'
               AND coalesce(jsonb_typeof(to_jsonb(NEW) -> 'reason'), 'null') <> 'null')
           OR (to_jsonb(NEW) -> 'label' IS DISTINCT FROM to_jsonb(OLD) -> 'label'
               AND coalesce(jsonb_typeof(to_jsonb(NEW) -> 'label'), 'null') <> 'null') THEN
            RAISE EXCEPTION 'append-only: expiry only empties the shown text';
        END IF;
        RETURN NEW;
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
