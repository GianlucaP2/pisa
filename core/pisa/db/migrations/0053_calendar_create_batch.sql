-- A space's new events on one card (`calendar_create_batch`): one yes, signed over every event's draft, at the
-- floor of a single new event's card. Each event it creates is then its own `calendar_create` approval, done,
-- with its own Undo.
ALTER TABLE approvals DROP CONSTRAINT approvals_kind_check;
ALTER TABLE approvals ADD CONSTRAINT approvals_kind_check CHECK (kind IN ('calendar_create', 'calendar_move',
    'calendar_cancel', 'email_send', 'setting_change', 'calendar_create_batch')) NOT VALID;
ALTER TABLE approvals VALIDATE CONSTRAINT approvals_kind_check;
