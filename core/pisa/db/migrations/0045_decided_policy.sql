-- PK-2: an approval records the signing policy it was decided under (the kind asked for its class), beside the
-- kind of key that justified it (`decided_key_kind`). Under a policy above `device` an approved yes is a signed
-- one: the database refuses the row otherwise. Rows decided before this migration keep `decided_policy` NULL
-- (the policy then is unknown, and nothing is asserted about them): the constraint holds only where it is set.
ALTER TABLE approvals ADD COLUMN decided_policy text CHECK (decided_policy IN ('device', 'presence', 'biometric'));
ALTER TABLE approvals ADD CONSTRAINT approvals_signed_above_device_check
    CHECK (decided_policy IS NULL OR decided_policy = 'device'
           OR status NOT IN ('approved', 'done', 'failed') OR decided_auth = 'signed');
