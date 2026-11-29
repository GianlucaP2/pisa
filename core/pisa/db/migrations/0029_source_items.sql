-- v0.1.7: the source layer. What a source said or changed (a mail, a chat turn, a calendar change) is one
-- `source_item`, cut into `source_chunk` rows with their author; what the extraction found in it is an
-- `item_event` (it replaces `mail_event`). The engine, the graph and the evidence name items, never messages.
-- Create, copy, drop: no view and no alias is left for the old names. The text of every source is kept 30
-- days (`purge_at`) by one nightly pass (`services/intake_purge.py`); what stays is ids, times, labels, codes.
-- Old mail keeps the cut the v2 rules made (`chunker` 1): the text is not re-cut.

-- --------------------------------------------------------------------------------------------------------
-- 1. The new tables
-- --------------------------------------------------------------------------------------------------------
CREATE TABLE source_item (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source      text NOT NULL CHECK (source ~ '^[a-z][a-z0-9_]{1,31}$'),
    source_ref  text NOT NULL,
    thread_ref  text,
    parent_ref  text,
    occurred_at timestamptz NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    purge_at    timestamptz NOT NULL,
    structured  jsonb,
    trust       text NOT NULL DEFAULT 'unknown' CHECK (trust IN ('owner', 'known', 'unknown', 'lookalike')),
    chunker     smallint NOT NULL DEFAULT 0,
    read_at     timestamptz,
    UNIQUE (source, source_ref)
);
CREATE INDEX source_item_thread ON source_item (source, thread_ref);
CREATE INDEX source_item_purge ON source_item (purge_at);

CREATE TABLE source_chunk (
    item_id uuid NOT NULL REFERENCES source_item (id) ON DELETE CASCADE,
    idx     smallint NOT NULL,
    seg     smallint NOT NULL,
    author  text NOT NULL CHECK (author IN ('owner', 'counterpart', 'third_party', 'unknown')),
    origin  text NOT NULL CHECK (origin IN ('new', 'quoted', 'forwarded', 'signature')),
    text    text,
    label   text,
    PRIMARY KEY (item_id, idx)
);

CREATE TABLE item_event (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    item_id      uuid NOT NULL REFERENCES source_item (id) ON DELETE CASCADE,
    entity_id    uuid REFERENCES entity (id) ON DELETE SET NULL,
    kind         text NOT NULL,
    playbook     text,
    status       text CHECK (status IN ('requested', 'promised', 'done', 'refused', 'tentative')),
    conditional  boolean NOT NULL DEFAULT false,
    actor        text NOT NULL DEFAULT 'other' CHECK (actor IN ('owner', 'other')),
    debtor       text NOT NULL DEFAULT 'none' CHECK (debtor IN ('owner', 'other', 'none')),
    counterparty text,
    refers_to    uuid REFERENCES item_event (id) ON DELETE SET NULL,
    chunk_ids    smallint[],
    quote        text,
    keys         jsonb,
    when_expr    text,
    occurred_at  timestamptz,
    confidence   text CHECK (confidence IN ('high', 'medium', 'low')),
    alt_kind     text,
    basis        text CHECK (char_length(basis) <= 120),
    tier         text CHECK (tier IN ('act', 'show', 'forse', 'hold')),
    grade        text CHECK (grade IN ('hard', 'structural', 'soft')),
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX item_event_item ON item_event (item_id);
CREATE INDEX item_event_entity ON item_event (entity_id) WHERE entity_id IS NOT NULL;
CREATE INDEX item_event_refers ON item_event (refers_to) WHERE refers_to IS NOT NULL;

-- --------------------------------------------------------------------------------------------------------
-- 2. Mail items: one for every stored message (the graph names them), the text as the v2 cut left it
-- --------------------------------------------------------------------------------------------------------
INSERT INTO source_item (source, source_ref, thread_ref, occurred_at, recorded_at, purge_at, trust, chunker,
                         read_at)
SELECT 'mail', m.id, m.thread_id, m.sent_at, m.fetched_at, m.fetched_at + interval '30 days',
       CASE WHEN m.owner_authored THEN 'owner' ELSE 'unknown' END,
       CASE WHEN m.new_text IS NULL THEN 0 ELSE 1 END,
       (SELECT min(a.recorded_at) FROM assertion a
         WHERE a.subject_kind = 'message' AND a.subject_id = m.id AND a.predicate = 'read')
FROM email_messages m;

INSERT INTO source_chunk (item_id, idx, seg, author, origin, text)
SELECT i.id, 0, 0, CASE WHEN m.owner_authored THEN 'owner' ELSE 'counterpart' END, 'new', m.new_text
FROM email_messages m JOIN source_item i ON i.source = 'mail' AND i.source_ref = m.id
WHERE m.new_text IS NOT NULL;

INSERT INTO source_chunk (item_id, idx, seg, author, origin, text)
SELECT i.id, 1, 1, 'unknown', 'quoted', m.quoted
FROM email_messages m JOIN source_item i ON i.source = 'mail' AND i.source_ref = m.id
WHERE m.new_text IS NOT NULL AND m.quoted IS NOT NULL AND m.quoted <> '';

-- --------------------------------------------------------------------------------------------------------
-- 3. Mail events keep their uuid, so every pointer to one maps one to one
-- --------------------------------------------------------------------------------------------------------
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM mail_event WHERE confidence IS NOT NULL) THEN
        RAISE EXCEPTION 'mail_event.confidence holds a value: it was never written, stop instead of losing it';
    END IF;
END $$;

INSERT INTO item_event (id, item_id, entity_id, kind, actor, debtor, occurred_at, quote, created_at)
SELECT me.id, i.id, me.entity_id, me.kind, me.actor, me.debtor, me.occurred_at, me.quote, me.created_at
FROM mail_event me JOIN source_item i ON i.source = 'mail' AND i.source_ref = me.message_id;

-- --------------------------------------------------------------------------------------------------------
-- 4. Chat items: the owner's words of a turn were a storyline event with no message and an assertion
-- --------------------------------------------------------------------------------------------------------
CREATE TEMP TABLE chat_turn ON COMMIT DROP AS
SELECT DISTINCT ON (coalesce(a.value->>'turn', se.id::text))
       coalesce(a.value->>'turn', se.id::text) AS turn, se.occurred_at, se.created_at, a.recorded_at, a.quote
FROM storyline_event se
JOIN assertion a ON a.subject_kind = 'storyline_event' AND a.subject_id = se.id::text
                AND a.predicate = 'chat_evidence'
WHERE se.message_id IS NULL
ORDER BY coalesce(a.value->>'turn', se.id::text), a.recorded_at, se.id;

INSERT INTO source_item (source, source_ref, thread_ref, occurred_at, recorded_at, purge_at, trust, chunker,
                         read_at)
SELECT 'chat', t.turn, NULL, coalesce(t.occurred_at, t.created_at), t.recorded_at,
       t.recorded_at + interval '30 days', 'owner', 2, t.recorded_at
FROM chat_turn t;

INSERT INTO source_chunk (item_id, idx, seg, author, origin, text)
SELECT i.id, 0, 0, 'owner', 'new', t.quote
FROM chat_turn t JOIN source_item i ON i.source = 'chat' AND i.source_ref = t.turn;

INSERT INTO item_event (id, item_id, kind, actor, debtor, occurred_at, quote, chunk_ids, grade, created_at)
SELECT se.id, i.id, se.kind, 'owner',
       CASE WHEN a.value->>'debtor' IN ('owner', 'other', 'none') THEN a.value->>'debtor' ELSE 'none' END,
       se.occurred_at, a.quote, '{0}'::smallint[],
       CASE WHEN a.value->>'hard' = 'true' THEN 'hard' ELSE 'soft' END, se.created_at
FROM storyline_event se
JOIN assertion a ON a.subject_kind = 'storyline_event' AND a.subject_id = se.id::text
                AND a.predicate = 'chat_evidence' AND a.valid_to IS NULL
JOIN source_item i ON i.source = 'chat' AND i.source_ref = coalesce(a.value->>'turn', se.id::text)
WHERE se.message_id IS NULL;

DELETE FROM assertion WHERE predicate = 'chat_evidence';

-- --------------------------------------------------------------------------------------------------------
-- 5. The storyline's events point at the item (the evidence) and at the event (the sentence)
-- --------------------------------------------------------------------------------------------------------
ALTER TABLE storyline_event ADD COLUMN item_id uuid REFERENCES source_item (id) ON DELETE SET NULL;
ALTER TABLE storyline_event ADD COLUMN event_id uuid REFERENCES item_event (id) ON DELETE SET NULL;

UPDATE storyline_event SET event_id = mail_event_id WHERE mail_event_id IS NOT NULL;
UPDATE storyline_event se SET item_id = i.id
FROM source_item i WHERE i.source = 'mail' AND i.source_ref = se.message_id;
UPDATE storyline_event se SET item_id = e.item_id, event_id = se.id
FROM item_event e WHERE se.message_id IS NULL AND e.id = se.id;

ALTER TABLE storyline_event DROP COLUMN mail_event_id;
ALTER TABLE storyline_event DROP COLUMN message_id;
CREATE INDEX storyline_event_item ON storyline_event (item_id) WHERE item_id IS NOT NULL;
CREATE INDEX storyline_event_event ON storyline_event (event_id) WHERE event_id IS NOT NULL;

-- --------------------------------------------------------------------------------------------------------
-- 6. A task's reasons point at the event; the text ref is the item's id
-- --------------------------------------------------------------------------------------------------------
ALTER TABLE task_evidence ADD COLUMN event_id uuid REFERENCES item_event (id) ON DELETE SET NULL;
UPDATE task_evidence SET event_id = mail_event_id WHERE mail_event_id IS NOT NULL;
UPDATE task_evidence te SET event_id = e.id
FROM item_event e WHERE te.message_id LIKE 'chat:%' AND e.id::text = substr(te.message_id, 6);
UPDATE task_evidence te SET message_id = i.id::text
FROM source_item i WHERE i.source = 'mail' AND i.source_ref = te.message_id;
UPDATE task_evidence te SET message_id = e.item_id::text
FROM item_event e WHERE te.message_id LIKE 'chat:%' AND e.id::text = substr(te.message_id, 6);
ALTER TABLE task_evidence DROP COLUMN mail_event_id;
CREATE INDEX task_evidence_event ON task_evidence (event_id) WHERE event_id IS NOT NULL;

-- --------------------------------------------------------------------------------------------------------
-- 7. The graph: a message node becomes an item node (an injective map, so no key collides)
-- --------------------------------------------------------------------------------------------------------
UPDATE life_edge e SET src_kind = 'item', src_id = i.id::text
FROM source_item i WHERE e.src_kind = 'message' AND i.source = 'mail' AND i.source_ref = e.src_id;
UPDATE life_edge e SET dst_kind = 'item', dst_id = i.id::text
FROM source_item i WHERE e.dst_kind = 'message' AND i.source = 'mail' AND i.source_ref = e.dst_id;
UPDATE entity_key k SET message_id = i.id::text
FROM source_item i WHERE i.source = 'mail' AND i.source_ref = k.message_id;

-- the values that name a message or a chat turn name its item
UPDATE assertion a SET value = (a.value - 'message') || jsonb_build_object('item', i.id::text)
FROM source_item i WHERE a.predicate IN ('proposed_transition', 'proposed_change')
  AND i.source = 'mail' AND i.source_ref = a.value->>'message';
UPDATE assertion a SET value = jsonb_set(a.value, '{evidence}', to_jsonb(i.id::text))
FROM source_item i WHERE a.predicate = 'action' AND i.source IN ('mail', 'chat')
  AND i.source_ref = a.value->>'evidence';

-- the extraction ran: `read_at` says it (an assertion served only the re-triage's filter)
DELETE FROM assertion WHERE subject_kind = 'message' AND predicate = 'read';
UPDATE assertion a SET subject_kind = 'item', subject_id = i.id::text
FROM source_item i WHERE a.subject_kind = 'message' AND i.source = 'mail' AND i.source_ref = a.subject_id;
UPDATE assertion a SET source_ref = i.id::text
FROM source_item i WHERE a.source = 'mail' AND i.source = 'mail' AND i.source_ref = a.source_ref;

-- --------------------------------------------------------------------------------------------------------
-- 8. Drop what the new tables replace
-- --------------------------------------------------------------------------------------------------------
DROP TABLE mail_event;
ALTER TABLE email_messages DROP COLUMN new_text;
ALTER TABLE email_messages DROP COLUMN quoted;
ALTER TABLE email_messages DROP COLUMN cut_version;

-- --------------------------------------------------------------------------------------------------------
-- 9. The closed lists become shapes: the catalog, not the schema, names the sources and the kinds
-- --------------------------------------------------------------------------------------------------------
ALTER TABLE entity DROP CONSTRAINT entity_source_check, DROP CONSTRAINT entity_kind_check;
ALTER TABLE entity ADD CONSTRAINT entity_source_shape CHECK (source ~ '^[a-z][a-z0-9_]{1,31}$'),
                   ADD CONSTRAINT entity_kind_shape CHECK (kind ~ '^[a-z][a-z0-9_]{1,31}$');
ALTER TABLE entity_key DROP CONSTRAINT entity_key_key_kind_check;
ALTER TABLE entity_key ADD CONSTRAINT entity_key_kind_shape CHECK (key_kind ~ '^[a-z][a-z0-9_]{1,31}$');
ALTER TABLE orgs DROP CONSTRAINT orgs_source_check, DROP CONSTRAINT orgs_kind_check;
ALTER TABLE orgs ADD CONSTRAINT orgs_source_shape CHECK (source ~ '^[a-z][a-z0-9_]{1,31}$'),
                 ADD CONSTRAINT orgs_kind_shape CHECK (kind ~ '^[a-z][a-z0-9_]{1,31}$');
ALTER TABLE life_edge DROP CONSTRAINT life_edge_source_check;
ALTER TABLE life_edge ADD CONSTRAINT life_edge_source_shape CHECK (source ~ '^[a-z][a-z0-9_]{1,31}$');
ALTER TABLE assertion DROP CONSTRAINT assertion_source_check;
ALTER TABLE assertion ADD CONSTRAINT assertion_source_shape CHECK (source ~ '^[a-z][a-z0-9_]{1,31}$');
ALTER TABLE storyline DROP CONSTRAINT storyline_source_check;
ALTER TABLE storyline ADD CONSTRAINT storyline_source_shape CHECK (source ~ '^[a-z][a-z0-9_]{1,31}$');

-- --------------------------------------------------------------------------------------------------------
-- 10. The storyline's log: one row for each change an item made to a storyline. Codes and ids only, never
-- text, so it lives as long as its storyline. The truth stays the replay of the events that are not undone.
-- --------------------------------------------------------------------------------------------------------
CREATE TABLE storyline_change (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    storyline_id       uuid NOT NULL REFERENCES storyline (id) ON DELETE CASCADE,
    item_id            uuid REFERENCES source_item (id) ON DELETE SET NULL,
    event_id           uuid REFERENCES item_event (id) ON DELETE SET NULL,
    storyline_event_id uuid REFERENCES storyline_event (id) ON DELETE SET NULL,
    kind               text NOT NULL CHECK (kind IN ('opened', 'state', 'closed', 'task_created', 'task_done',
                                                     'task_cancelled', 'held', 'effect', 'undone')),
    before             jsonb,
    after              jsonb,
    reason             text NOT NULL CHECK (reason ~ '^[a-z][a-z0-9_]{1,47}$'),
    evidence           jsonb,
    decided_by         text NOT NULL CHECK (decided_by IN ('code', 'owner')),
    recorded_at        timestamptz NOT NULL DEFAULT now(),
    undone_at          timestamptz,
    undone_by          text CHECK (undone_by IN ('owner', 'code'))
);
CREATE INDEX storyline_change_recent ON storyline_change (recorded_at) WHERE undone_at IS NULL;
CREATE INDEX storyline_change_story ON storyline_change (storyline_id, recorded_at);
CREATE INDEX storyline_change_event ON storyline_change (storyline_event_id) WHERE storyline_event_id IS NOT NULL;

ANALYZE source_item;
ANALYZE source_chunk;
ANALYZE item_event;
