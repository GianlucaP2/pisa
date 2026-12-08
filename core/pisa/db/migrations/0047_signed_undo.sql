-- Contract 2.10 (A1, 0.1.16): an undo is signed as its approval's yes is. `phone_challenges` issues the `undo`
-- challenge (`pisa-undo/1`); an approval records how it was undone (`undone_auth`: `signed`, or `device` for an
-- unsigned undo, which counts only at that policy) and the kind of key that justified it (`undone_key_kind`).
-- Every undone row says how: rows undone before this migration are `legacy` (how is unknown, the 0.1.15 undo by
-- a held key included), and `legacy` is allowed only on a row undone before the time this migration ran (fixed
-- in the constraint when it runs: a CHECK can't call now()). Under a recorded policy above `device` an undone
-- approval was undone signed, unless it is `legacy`: the database refuses the row otherwise.
ALTER TABLE phone_challenges DROP CONSTRAINT phone_challenges_action_check;
ALTER TABLE phone_challenges ADD CONSTRAINT phone_challenges_action_check
    CHECK (action IN ('autonomy', 'add_key', 'skill', 'approval', 'undo', 'device', 'attest'));
ALTER TABLE approvals ADD COLUMN undone_auth text CHECK (undone_auth IN ('device', 'signed', 'legacy'));
ALTER TABLE approvals ADD COLUMN undone_key_kind text CHECK (undone_key_kind IN ('device', 'presence', 'biometric'));
UPDATE approvals SET undone_auth = 'legacy' WHERE undone_at IS NOT NULL;
ALTER TABLE approvals ADD CONSTRAINT approvals_undone_auth_recorded_check
    CHECK (undone_at IS NULL OR undone_auth IS NOT NULL);
ALTER TABLE approvals ADD CONSTRAINT approvals_undone_signed_above_device_check
    CHECK (decided_policy IS NULL OR decided_policy = 'device'
           OR undone_at IS NULL OR undone_auth IN ('signed', 'legacy'));
DO $$
BEGIN
    EXECUTE format(
        'ALTER TABLE approvals ADD CONSTRAINT approvals_undone_legacy_before_check '
        'CHECK (undone_auth <> %L OR undone_at < %L::timestamptz)',
        'legacy',
        -- a row undone at or after the clock (a skewed clock) is still before its own backfill
        greatest(now(), (SELECT max(undone_at) + interval '1 microsecond' FROM approvals))
    );
END
$$;
