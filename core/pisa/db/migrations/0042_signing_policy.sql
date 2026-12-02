-- ==========================================================================================================
-- v0.1.10 (contract 2.8): the signing policy (security review SG-1, SG-1b, SG-2)
-- ==========================================================================================================

-- A key's kind is proven, ordered device < presence < biometric. `biometric` and `presence`: a Secure Enclave
-- key whose kind App Attest proved (`proof = 'attest'`), or a key a key of at least that kind vouched for
-- (`vouch:<its key id>`). `device`: a software key, or a key with no proof. The Face ID keys stored so far were
-- registered by the app's Face ID path: they stay `biometric`, `proof = 'migrated'`. A server-made signer's row
-- (`pisa pair --signer`) is a device key: `device`.
-- A row written without a kind or a proof is the weakest: `device`, `none`.
ALTER TABLE phone_keys DROP CONSTRAINT phone_keys_kind_check;
ALTER TABLE phone_keys ALTER COLUMN kind SET DEFAULT 'device';
UPDATE phone_keys SET kind = 'device' WHERE kind = 'signer';
ALTER TABLE phone_keys ADD CONSTRAINT phone_keys_kind_check CHECK (kind IN ('device', 'presence', 'biometric'));
ALTER TABLE phone_keys ADD COLUMN proof text NOT NULL DEFAULT 'migrated'
    CHECK (proof IN ('attest', 'migrated', 'none', 'signer') OR proof LIKE 'vouch:%');
ALTER TABLE phone_keys ALTER COLUMN proof SET DEFAULT 'none';
-- App Attest's proof: when, the attested key's identifier (an attestation proves one key, once) and Apple's
-- receipt, kept for a later fraud check.
ALTER TABLE phone_keys ADD COLUMN attested_at timestamptz;
ALTER TABLE phone_keys ADD COLUMN attest_key_id bytea UNIQUE;
ALTER TABLE phone_keys ADD COLUMN attest_receipt bytea;

-- A challenge names the policy version and the kind it was issued under, and the device that asked; an
-- `attest` challenge is the client data of an App Attest attestation.
ALTER TABLE phone_challenges DROP CONSTRAINT phone_challenges_action_check;
ALTER TABLE phone_challenges ADD CONSTRAINT phone_challenges_action_check
    CHECK (action IN ('autonomy', 'add_key', 'skill', 'approval', 'device', 'attest'));
ALTER TABLE phone_challenges ADD COLUMN policy_version bigint;
ALTER TABLE phone_challenges ADD COLUMN floor text CHECK (floor IN ('device', 'presence', 'biometric'));
ALTER TABLE phone_challenges ADD COLUMN device_id uuid REFERENCES devices (id) ON DELETE CASCADE;
CREATE INDEX phone_challenges_attest ON phone_challenges (device_id, created_at) WHERE (action = 'attest');

-- The policy: one row. `floors` maps each action class but `account` to a kind; a floor counts only above
-- the minimum. `version` grows at every change. One lowering may wait 24 h (`pending_*`), cancellable.
-- `raise_offered_at`: when the one-time offer to raise a headless server's minimum was sent (its first
-- presence-or-better key).
CREATE TABLE signing_policy (
    id                   smallint PRIMARY KEY CHECK (id = 1),
    minimum              text NOT NULL CHECK (minimum IN ('device', 'presence', 'biometric')),
    floors               jsonb NOT NULL,
    version              bigint NOT NULL CHECK (version >= 1),
    pending_id           uuid,
    pending_change       jsonb,
    pending_by           uuid,
    pending_at           timestamptz,
    pending_effective_at timestamptz,
    raise_offered_at     timestamptz,
    updated_at           timestamptz NOT NULL,
    CHECK ((pending_id IS NULL) = (pending_change IS NULL)
           AND (pending_id IS NULL) = (pending_at IS NULL)
           AND (pending_id IS NULL) = (pending_effective_at IS NULL))
);
-- A server with a Face ID key: `presence`, with sends, money, egress (where the user's words and data go:
-- model servers, providers, connectors, Google), the policy, keys and erasure at `presence`. A
-- server without one (headless only): `device` everywhere, so nobody loses the use of their own data.
INSERT INTO signing_policy (id, minimum, floors, version, updated_at)
SELECT 1,
       CASE WHEN strong THEN 'presence' ELSE 'device' END,
       CASE WHEN strong THEN '{"send": "presence", "money": "presence", "egress": "presence", '
                             '"caps_raise": "device", "ai_tier": "device", "saved_approval": "device", '
                             '"keys": "presence", "policy": "presence", "erase": "presence"}'::jsonb
            ELSE '{"send": "device", "money": "device", "egress": "device", "caps_raise": "device", '
                 '"ai_tier": "device", "saved_approval": "device", "keys": "device", "policy": "device", '
                 '"erase": "device"}'::jsonb
       END,
       1, now()
FROM (SELECT EXISTS (SELECT 1 FROM phone_keys k JOIN devices d ON d.id = k.device_id
                     WHERE k.kind = 'biometric' AND d.revoked_at IS NULL) AS strong) s;

-- A signed approval records `signed` and the signing key's kind, never a blanket `biometric` (SG-1b). The
-- approvals signed so far are `signed`, with the kind unknown.
ALTER TABLE approvals DROP CONSTRAINT approvals_decided_auth_check;
UPDATE approvals SET decided_auth = 'signed' WHERE decided_auth = 'biometric';
ALTER TABLE approvals ADD CONSTRAINT approvals_decided_auth_check
    CHECK (decided_auth IN ('tap', 'voice', 'signed', 'words', 'autonomy:tell', 'autonomy:silent'));
ALTER TABLE approvals ADD COLUMN decided_key_kind text CHECK (decided_key_kind IN ('device', 'presence', 'biometric'));

-- The Google tier's log names the kind that signed: a presence key is no Face ID key.
ALTER TABLE google_ai_tier_log DROP CONSTRAINT google_ai_tier_log_via_check;
ALTER TABLE google_ai_tier_log ADD CONSTRAINT google_ai_tier_log_via_check
    CHECK (via IN ('face_id', 'presence_key', 'device_key', 'session', 'host'));
