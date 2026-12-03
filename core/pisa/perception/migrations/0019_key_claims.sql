-- ==========================================================================================================
-- The perception store, nineteenth migration: the key-claim surprise (store/keyclaim.py; A1's M5 ruling 9).
-- `surprise` (migrations 0012, 0013, 0017) gains the kind `key_claim`, in the scope `matter`: a key match whose
-- claim the matter's state contradicts. A live `part_of` edge holds a counting code `key_match` support, and
-- the replay holds the step its event claims (`unexpected`: no rule takes it from the state; `outside_only`:
-- it would close the matter or move money on outside text alone; `hypothesis`: its grade without the key
-- matches on outside text cannot advance the matter). The key match may grade the edge; it never moves a
-- state, and this row says so. The row names the matter (`node_a`, also `matter_id`), the event (`node_b`),
-- the key match (`support_a`) and its observation (`observation_a`), the claimed event kind (`slot`, a
-- catalog code) and nothing else: no value, no text. One row per edge (`idem`, a digest of the edge id); it
-- is rebuilt with the matter's replay: a step the replay no longer holds clears it, and it opens again if
-- the step is held again. Like every surprise, no grade, replay, candidate route or binder reads it.
-- Erasure: the row goes with the matter, the event, the key match support and its observation.
-- `support.state` gains `held` (A1's collision rule): a code key fact (`soft_key`: its `structure` support and
-- its `key_match`) into a matter whose members state conflicting values for one slot, or into an edge whose
-- step the matter's state contradicts, is kept but counts for no grade while that holds (store/copass.py);
-- the pass sets it back to `resolved` when it no longer holds. A held key fact can be a key claim's
-- `support_a`.
-- User data: none. Ids, codes and a digest of an id.
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

ALTER TABLE support DROP CONSTRAINT support_state_check;
ALTER TABLE support ADD CONSTRAINT support_state_check CHECK (state IN ('resolved', 'expired', 'held'));

ALTER TABLE surprise DROP CONSTRAINT surprise_kind_check;
ALTER TABLE surprise ADD CONSTRAINT surprise_kind_check
    CHECK (kind IN ('contradiction', 'overdue', 'lookalike', 'key_claim'));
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
                 AND observation_b IS NOT NULL)))
    OR (kind = 'key_claim' AND scope = 'matter' AND matter_id = node_a AND node_b IS NOT NULL
        AND support_a IS NOT NULL AND observation_a IS NOT NULL AND facet_a IS NULL AND facet_b IS NULL
        AND support_b IS NULL AND observation_b IS NULL AND expectation_id IS NULL AND due_at IS NULL
        AND state <> 'withdrawn'));
