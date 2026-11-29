-- A swept ghost (a reservation its call never settled) counts at its estimate for the rest of its local day,
-- then the settle job prices it: `swept_settled`, at the slot's p90 of settled calls over 30 days, or at a
-- floor when the slot has too few. `settle_basis` says which. Never at the worst-case estimate.
ALTER TABLE llm_calls DROP CONSTRAINT llm_calls_status_check;
ALTER TABLE llm_calls
    ADD CONSTRAINT llm_calls_status_check
    CHECK (status IN ('reserved', 'settled', 'failed', 'swept', 'swept_settled'));
ALTER TABLE llm_calls
    ADD COLUMN settle_basis text CHECK (settle_basis IN ('slot_p90', 'floor'));
