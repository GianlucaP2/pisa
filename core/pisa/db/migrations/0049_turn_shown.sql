-- What a turn showed, kept with its reply so a relaunched app can redraw it (D-184): the present frames as
-- sent (kind, object_id, revision, and the ref or the data), a JSON array; NULL when the turn showed nothing.
-- `spoken`: the message was said in a talk (the voice's turn), not typed.
ALTER TABLE messages ADD COLUMN shown jsonb CHECK (shown IS NULL OR jsonb_typeof(shown) = 'array');
ALTER TABLE messages ADD COLUMN spoken boolean NOT NULL DEFAULT false;
