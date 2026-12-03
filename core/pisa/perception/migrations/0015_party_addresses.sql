-- ==========================================================================================================
-- The perception store, fifteenth migration: the addresses of a matter's parties (store/party.py, A1's
-- ruling b). Code writes an `email` or `domain` facet of an entity a matter binds, from structure only, with a
-- `structure` support that names its source in `route`:
-- - `recipient`: the user's own sent mail (an `owner_proven` observation) was sent to this address (its
--   `header` part); the support's observation is that mail;
-- - `authenticated`: a mail whose `From` the user's own receiving server authenticated with an aligned pass
--   (RFC 8601 `Authentication-Results`, RFC 7489 3.1: `trust.proof_ref`) came from this address; the
--   support's observation is that mail.
-- Neither ties two spans, so neither has a partner end (migration 0008's pair is for edge routes) nor a
-- segment: the observation itself (its header part, its sender and the server's verdict) is the evidence,
-- and the support dies with it. A facet route is only ever code's `structure` support of a facet.
-- Whether a facet is an anchor (`party_key` reads only anchors) is a function of these supports, never a
-- stored flag: a `recipient` support, two `authenticated` supports from two different mails (two
-- Message-IDs), or the owner's yes (an `owner` support, M6).
-- User data: none in the changed constraints. Codes and ids only.
-- ==========================================================================================================
SET LOCAL search_path = perception, public;

ALTER TABLE support DROP CONSTRAINT support_route_check;
ALTER TABLE support ADD CONSTRAINT support_route_check
    CHECK (route IN ('thread', 'parent', 'uid', 'soft_key', 'same_event', 'party_key',
                     'recipient', 'authenticated'));

ALTER TABLE support DROP CONSTRAINT support_route_partner;
ALTER TABLE support ADD CONSTRAINT support_route_partner CHECK (
    (route IS NULL AND partner_observation IS NULL AND partner_segment IS NULL)
    OR (route IN ('recipient', 'authenticated') AND partner_observation IS NULL AND partner_segment IS NULL
        AND added_by = 'code' AND kind = 'structure' AND target_kind = 'facet')
    OR (route NOT IN ('recipient', 'authenticated') AND partner_observation IS NOT NULL
        AND partner_segment IS NOT NULL AND added_by = 'code' AND kind IN ('structure', 'key_match')
        AND segment_id IS NOT NULL AND partner_observation <> observation_id));

COMMENT ON COLUMN support.route IS 'the structure fact a code support rests on: an edge route of the corroboration pass, or a facet route of the party addresses';
