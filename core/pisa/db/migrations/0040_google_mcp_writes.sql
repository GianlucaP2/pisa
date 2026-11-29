-- Google's Workspace MCP servers carry no client-chosen event id, no etag and no private event properties, so
-- Pisa keeps its own record of the events it writes. A create's row is written (and committed) before the
-- `create_event` call and completed with Google's event id after it: a retry that finds the row adopts the
-- event it made instead of making a second one. The sync reads `made_by_pisa` and the outside-text mark from it.
CREATE TABLE google_pisa_event (
    approval_id  uuid PRIMARY KEY,
    calendar_id  text NOT NULL,
    event_id     text,
    title        text NOT NULL,
    starts_at    timestamptz,
    outside      boolean NOT NULL DEFAULT false,
    created_at   timestamptz NOT NULL,
    completed_at timestamptz
);
CREATE INDEX google_pisa_event_event ON google_pisa_event (event_id) WHERE event_id IS NOT NULL;

-- The approvals the user gave on Google's own prompt for Pisa's background reads, which Google saves for 90
-- days: when each was granted, never a secret or a token. A reminder goes out before one expires; once one
-- has expired (or Google asks again), that product's sync pauses (`paused_at`) until the user answers.
CREATE TABLE google_saved_approvals (
    product     text PRIMARY KEY CHECK (product IN ('gmail', 'calendar')),
    granted_at  timestamptz,
    expires_at  timestamptz,
    reminded_at timestamptz,
    paused_at   timestamptz
);

-- Google's prompts for a background read that wait for the user's answer in the app (Google's title, message
-- and choices, and the request state its answer must carry back). Pisa never answers one by itself.
CREATE TABLE google_prompts (
    id          uuid PRIMARY KEY,
    product     text NOT NULL CHECK (product IN ('gmail', 'calendar')),
    prompt      jsonb NOT NULL,
    created_at  timestamptz NOT NULL,
    answered_at timestamptz,
    answer      text CHECK (answer IN ('allowed', 'saved', 'declined', 'expired'))
);
CREATE INDEX google_prompts_open ON google_prompts (product) WHERE answered_at IS NULL;

-- Where the user opens a draft in Gmail: the fallback when Google's prompt for a send can't be shown, or they
-- decline it (Google's own link when its server gives one).
ALTER TABLE email_drafts ADD COLUMN gmail_url text;
