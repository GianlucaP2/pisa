-- Contract 2.6: the Google AI tier declaration (who declared which tier, and when), the notices the user
-- may cancel, and the mute of an alert the phone holds.

-- One row a change of `google_ai_tier`, never changed or removed: the record of who declared what (GDPR
-- Art. 5(2)). It holds no text of the user's: the tiers, the declaring device (its id and name as they
-- were; the device may be unpaired later) and how it was signed. `host`: the operator's own `pisa setup`.
-- `session`: a lowering, which needs no signature.
CREATE TABLE google_ai_tier_log (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tier        text NOT NULL CHECK (tier IN ('unknown', 'free', 'free_eea_own_use', 'paid')),
    previous    text NOT NULL CHECK (previous IN ('unknown', 'free', 'free_eea_own_use', 'paid')),
    device_id   uuid,
    device_name text CHECK (char_length(device_name) <= 100),
    via         text NOT NULL CHECK (via IN ('face_id', 'device_key', 'session', 'host')),
    declared_at timestamptz NOT NULL DEFAULT now()
);

CREATE FUNCTION google_ai_tier_log_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'the Google AI tier log is append-only' USING ERRCODE = 'restrict_violation';
END
$$;
CREATE TRIGGER google_ai_tier_log_append_only BEFORE UPDATE OR DELETE ON google_ai_tier_log
    FOR EACH ROW EXECUTE FUNCTION google_ai_tier_log_append_only();

-- A notice the user cancelled before it reached them (`DELETE /v1/notices/{id}`): the row stays as a history
-- row (delivered_via 'none'), the 03:30 prune removes it later.
ALTER TABLE notifications ADD COLUMN cancelled_at timestamptz;

-- An alert the phone holds itself that the user cancelled: the next schedule leaves it out, so the phone
-- gets a `pisa.notify.cancel` for it, and the server's own notice for it is not sent. `fire_at` lets the
-- row go once its moment is past.
CREATE TABLE notice_mutes (
    id         text PRIMARY KEY CHECK (id ~ '^[A-Za-z0-9_-]{1,64}$'),
    fire_at    timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);
