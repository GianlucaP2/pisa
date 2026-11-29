-- The generic playbook `matter` replaces `conversation_request`. The four states and four kinds of the old
-- playbook are the first of `matter`'s, so a storyline moves under the new name with nothing else changed.
-- No alias is kept: the name is replaced everywhere it was written.

UPDATE storyline SET kind = 'matter' WHERE kind = 'conversation_request';

-- the playbook an event was read as belonging to (the model's pick when the event was stored)
UPDATE item_event SET playbook = 'matter' WHERE playbook = 'conversation_request';

-- the log of changes and the facts kept about storylines name a playbook only inside their JSON
UPDATE storyline_change
SET before   = replace(before::text, '"conversation_request"', '"matter"')::jsonb,
    after    = replace(after::text, '"conversation_request"', '"matter"')::jsonb,
    evidence = replace(evidence::text, '"conversation_request"', '"matter"')::jsonb
WHERE before::text LIKE '%"conversation_request"%'
   OR after::text LIKE '%"conversation_request"%'
   OR evidence::text LIKE '%"conversation_request"%';

UPDATE assertion
SET value = replace(value::text, '"conversation_request"', '"matter"')::jsonb
WHERE value::text LIKE '%"conversation_request"%';
