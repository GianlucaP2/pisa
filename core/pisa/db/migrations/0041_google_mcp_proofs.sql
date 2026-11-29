-- v0.1.8: what Pisa's Google ledger proves, and the Google prompt notices told once.
-- A row of `google_pisa_event` is a create's (Google's id from its answer to Pisa's own create_event: the one
-- proof that an undo may delete the event) or a move's (Pisa changed the user's event: never deleted by an
-- undo). Before this migration only a move's rows had an empty title and no start.
ALTER TABLE google_pisa_event
    ADD COLUMN made text NOT NULL DEFAULT 'create' CHECK (made IN ('create', 'move'));
UPDATE google_pisa_event SET made = 'move' WHERE title = '' AND starts_at IS NULL;

-- The read a saved approval was given for (a saved approval covers reads only, never a write or a send).
ALTER TABLE google_saved_approvals ADD COLUMN tool text;

-- The approval whose closing (the user's no, or its lapse) was told for this draft: told once per approval.
ALTER TABLE email_drafts ADD COLUMN handoff_told uuid;
