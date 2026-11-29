-- v0.1.7: the tiers. Every kept event gets a lane (act, show, forse, hold) from the decision table
-- (`catalog/tiers.toml`); the lane and its reason code are kept on the event. A Forse item is the user's
-- question about one event, with four answers; a sender rule is the user's "always for this sender".

-- Where the event was judged to belong, the reason code of its lane, the soft signals the gate raised and
-- where its words came from. A held event is judged again from these when its thread moves.
ALTER TABLE item_event ADD COLUMN reason text CHECK (char_length(reason) <= 64);
ALTER TABLE item_event ADD COLUMN storyline_id uuid REFERENCES storyline (id) ON DELETE SET NULL;
ALTER TABLE item_event ADD COLUMN flags text[] NOT NULL DEFAULT '{}';
ALTER TABLE item_event ADD COLUMN origin text NOT NULL DEFAULT 'new' CHECK (origin IN ('new', 'forwarded'));
CREATE INDEX item_event_held ON item_event (item_id) WHERE tier = 'hold';

-- An event of the `show` lane is on its storyline as a proposed change: it is not replayed until the user says
-- yes.
ALTER TABLE storyline_event ADD COLUMN shown boolean NOT NULL DEFAULT false;

CREATE TABLE forse_item (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    event_id           uuid NOT NULL UNIQUE REFERENCES item_event (id) ON DELETE CASCADE,
    state              text NOT NULL DEFAULT 'open'
                       CHECK (state IN ('open', 'snoozed', 'accepted', 'rejected', 'expired')),
    why                text[] NOT NULL DEFAULT '{}',
    created_at         timestamptz NOT NULL DEFAULT now(),
    answered_at        timestamptz,
    action             text CHECK (action IN ('yes', 'no', 'not_now', 'always_sender')),
    reason             text CHECK (reason IN ('not_a_request', 'already_done', 'wrong_person', 'wrong_date',
                                              'wrong_kind', 'other')),
    until              timestamptz,
    resurface          text CHECK (resurface IN ('thread_moves', 'at')),
    storyline_event_id uuid REFERENCES storyline_event (id) ON DELETE SET NULL,
    CHECK ((action = 'no') = (reason IS NOT NULL))
);
CREATE INDEX forse_item_state ON forse_item (state, created_at DESC);

-- "Always for this sender": codes and an address, no text of any message. `muted` is the user's no for a sender.
CREATE TABLE sender_rule (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    address    text NOT NULL UNIQUE CHECK (address = lower(address) AND char_length(address) <= 320),
    rule       text NOT NULL CHECK (rule IN ('trusted', 'muted')),
    forse_id   uuid REFERENCES forse_item (id) ON DELETE SET NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- The apps read the lane and the storylines again when they change (`pisa.app.changed`).
CREATE TRIGGER forse_item_today_changed AFTER INSERT OR UPDATE OR DELETE ON forse_item
    FOR EACH STATEMENT EXECUTE FUNCTION pisa_today_changed();
CREATE TRIGGER storyline_today_changed AFTER INSERT OR UPDATE OR DELETE ON storyline
    FOR EACH STATEMENT EXECUTE FUNCTION pisa_today_changed();
