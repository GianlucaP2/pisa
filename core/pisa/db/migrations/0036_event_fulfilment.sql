-- What meets the ask a request event opens, as the extraction said: the user writes back, does a step the
-- matter already expects, sends a document, or pays (`acts.FULFILMENTS`). NULL: not stated, or not an ask.
-- The replay reads it: an ask met by a step the playbook declares `discharges` is a note on that step.
ALTER TABLE item_event
    ADD COLUMN fulfilled_by text CHECK (fulfilled_by IN ('reply', 'step', 'document', 'payment'));
