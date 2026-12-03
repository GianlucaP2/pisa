-- ==========================================================================================================
-- The perception store, seventeenth migration: party anchors (store/party.py, A1's rulings 2 and 4).
-- 1. `surprise` (migrations 0012, 0013) gains the kind `lookalike`, in the scope `matter`: a mail of the matter
--    whose sender's domain is a look-alike (perception/confusable.py: the Unicode skeleton of UTS #39, or one
--    edit, between two registrable domains) of a party domain known before it: an address facet a party
--    route or the user's word holds, or a carrier domain of the catalog. `node_a` is the matter (as for
--    `overdue`), `observation_a` the look-alike's mail; `node_b`, `facet_b`, `support_b` and
--    `observation_b` name the known party's facet and its earliest support, all four NULL when the catalog
--    is what knows it (`parties.toml`). `slot` is that facet's name (`email` or `domain`, a catalog code).
--    `idem` is a digest of the matter's id and the two registrable domains: one row per matter and pair.
--    The look-alike never anchors (party.py): the row records it for the user (the question manager, M6),
--    and is `cleared` when the pair no longer holds in a pass over the matter. It changes no grade or state.
-- 2. `binding` (migration 0009) gains the outcome `joined`: a field map's record that joined a matter
--    through an expectation (tools/fieldmap.py `joins`) and the matter it joined, so the corroboration pass
--    treats it as an association (store/copass.py): such a join (`party = "any"`) is never a structure fact
--    by itself. `weights_digest` is the digest of the join's declaration.
-- User data: none in the new columns or constraints. `idem` is a digest of ids and stored domains, deleted
-- with the row. Erasure: the row goes with `observation_a` or `observation_b` (as before).
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

ALTER TABLE surprise DROP CONSTRAINT surprise_kind_check;
ALTER TABLE surprise ADD CONSTRAINT surprise_kind_check CHECK (kind IN ('contradiction', 'overdue', 'lookalike'));
ALTER TABLE surprise ALTER COLUMN node_b DROP NOT NULL;
ALTER TABLE surprise DROP CONSTRAINT surprise_shape;
ALTER TABLE surprise ADD CONSTRAINT surprise_shape CHECK (
    (kind = 'contradiction' AND scope <> 'matter' AND node_b IS NOT NULL AND facet_a IS NOT NULL
        AND facet_b IS NOT NULL AND support_a IS NOT NULL AND support_b IS NOT NULL
        AND observation_a IS NOT NULL AND observation_b IS NOT NULL AND as_read IS NOT NULL
        AND expectation_id IS NULL AND due_at IS NULL AND state <> 'withdrawn')
    OR (kind = 'overdue' AND scope = 'matter' AND matter_id = node_a AND node_b IS NOT NULL
        AND expectation_id IS NOT NULL AND due_at IS NOT NULL AND facet_a IS NULL AND support_a IS NULL
        AND observation_a IS NULL)
    OR (kind = 'lookalike' AND scope = 'matter' AND matter_id = node_a AND observation_a IS NOT NULL
        AND facet_a IS NULL AND support_a IS NULL AND as_read IS NULL AND expectation_id IS NULL
        AND due_at IS NULL AND state <> 'withdrawn'
        AND ((node_b IS NULL AND facet_b IS NULL AND support_b IS NULL AND observation_b IS NULL)
             OR (node_b IS NOT NULL AND facet_b IS NOT NULL AND support_b IS NOT NULL
                 AND observation_b IS NOT NULL))));
COMMENT ON COLUMN surprise.slot IS 'the facet name the two values disagree on, or a look-alike''s known address facet: a catalog code';

ALTER TABLE binding DROP CONSTRAINT binding_outcome_check;
ALTER TABLE binding ADD CONSTRAINT binding_outcome_check
    CHECK (outcome IN ('bound', 'below_bar', 'ambiguous', 'no_candidate', 'joined'));
ALTER TABLE binding DROP CONSTRAINT binding_check;
ALTER TABLE binding ADD CONSTRAINT binding_check CHECK ((outcome IN ('bound', 'joined')) = (matter_id IS NOT NULL));
COMMENT ON COLUMN binding.matter_id IS 'the matter the binder proposed, or the one a record joined through an expectation: the row is deleted with it';
