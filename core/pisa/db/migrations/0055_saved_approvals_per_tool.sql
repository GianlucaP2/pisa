-- One row per (product, tool): Google saves an approval per tool, so each read has its own dates, 90-day
-- re-check and pause. A row's `tool` stays what it was; '' is a row naming none (a pause for a question pisa
-- can't show, or a save of before the tool was recorded). A waiting re-check now names its row's tool.
UPDATE google_prompts SET prompt = google_prompts.prompt || jsonb_build_object('tool', coalesce(a.tool, ''))
    FROM google_saved_approvals a
    WHERE google_prompts.product = a.product AND google_prompts.prompt ? 'recheck'
      AND google_prompts.answered_at IS NULL;

UPDATE google_saved_approvals SET tool = '' WHERE tool IS NULL;
ALTER TABLE google_saved_approvals ALTER COLUMN tool SET DEFAULT '';
ALTER TABLE google_saved_approvals ALTER COLUMN tool SET NOT NULL;
ALTER TABLE google_saved_approvals DROP CONSTRAINT google_saved_approvals_pkey;
ALTER TABLE google_saved_approvals ADD PRIMARY KEY (product, tool);
