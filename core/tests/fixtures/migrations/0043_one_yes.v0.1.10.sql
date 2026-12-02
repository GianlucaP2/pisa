-- ==========================================================================================================
-- v0.1.10 (contract 2.8): one yes, then act
-- ==========================================================================================================

-- `latch`: the approval's digest of its action (`pisa-approval-digest/2`, what the phone shows and signs), made
-- when the approval is. A second ask for the same action finds this row and gets its state: never a second
-- question, never a second run.
ALTER TABLE approvals ADD COLUMN latch text;

-- How an approved action ended: `done`; `failed` with a code; `handed_over` (the user finishes it in the
-- provider's own app, "open the draft in Gmail"). `failure_code`: `not_done` and `auth` prove nothing happened
-- (one Retry may run it, with the same yes, while the approval is unexpired); `changed` (it changed after the
-- yes) and `outcome_unknown` (nothing proves it didn't happen: read back, never run again) never retry.
ALTER TABLE approvals ADD COLUMN end_state text CHECK (end_state IN ('done', 'failed', 'handed_over'));
ALTER TABLE approvals ADD COLUMN failure_code text
    CHECK (failure_code IN ('not_done', 'auth', 'changed', 'outcome_unknown'));
ALTER TABLE approvals ADD CONSTRAINT approvals_failure_code_iff_failed
    CHECK ((end_state = 'failed') = (failure_code IS NOT NULL)) NOT VALID;
-- the one Retry, once used
ALTER TABLE approvals ADD COLUMN retried_at timestamptz;

-- The rows so far: an end as their status says; a failure of then is one nothing proves did not happen.
UPDATE approvals SET end_state = status WHERE status IN ('done', 'failed');
UPDATE approvals SET failure_code = 'outcome_unknown' WHERE status = 'failed';
ALTER TABLE approvals VALIDATE CONSTRAINT approvals_failure_code_iff_failed;
