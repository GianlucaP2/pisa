-- Contract 2.6: where each field of an approval came from (`ApprovalDetail.field_provenance`), whether a
-- plan (`run_plan`) made it, and whether it came after outside text. Written once, when the approval is made;
-- no code path updates it, and none of it is in the digest. A draft keeps its own, rewritten by every edit.
ALTER TABLE approvals
    ADD COLUMN field_provenance jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(field_provenance) = 'object'),
    ADD COLUMN via              text  NOT NULL DEFAULT 'chat' CHECK (via IN ('chat', 'code')),
    ADD COLUMN plan_id          text,
    ADD COLUMN after_outside    boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT approvals_plan_id_iff_code CHECK ((via = 'code') = (plan_id IS NOT NULL));

ALTER TABLE email_drafts
    ADD COLUMN field_provenance jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(field_provenance) = 'object');
