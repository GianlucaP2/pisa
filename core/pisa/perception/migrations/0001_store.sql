-- ==========================================================================================================
-- The perception store, first migration: evidence (blob, observation, part, segment, description), the graph
-- (node, facet, edge, support), derived state (matter_state, matter_head, expectation, question), the replay
-- cache (model_output) and the journal (change_log), in the schema `perception`.
-- Columns that hold user data say so in their comment ("user data: purged by retention").
-- There is no vector table here: the migration that adds an encoder creates it.
-- ==========================================================================================================
CREATE EXTENSION IF NOT EXISTS btree_gist WITH SCHEMA public;
CREATE SCHEMA IF NOT EXISTS perception;
SET LOCAL search_path = perception, public;

-- L0: evidence. Rows are written once; text and blobs are purged at expiry; erasure deletes rows.
CREATE TABLE blob (
    digest    bytea PRIMARY KEY CHECK (octet_length(digest) = 32),  -- sha-256 of the plaintext
    size      bigint NOT NULL,
    media_type text NOT NULL,
    key_id    uuid,                                                 -- the per-blob key, destroyed on erasure
    stored_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE observation (
    id            bytea PRIMARY KEY CHECK (octet_length(id) = 32),
    source        text NOT NULL,
    type          text NOT NULL,
    sense         text NOT NULL,
    subject       text NOT NULL,
    revision      text NOT NULL DEFAULT '',
    thread_ref    text,
    parent_ref    text,
    deleted       boolean NOT NULL DEFAULT false,
    supersedes    bytea REFERENCES observation ON DELETE SET NULL,
    t_valid       tstzrange NOT NULL,
    t_captured    timestamptz NOT NULL,
    t_ingested    timestamptz NOT NULL DEFAULT clock_timestamp(),
    clock         jsonb NOT NULL,
    actor_role    text NOT NULL CHECK (actor_role IN ('owner', 'counterpart', 'third_party', 'system', 'unknown')),
    actor_ids     jsonb NOT NULL DEFAULT '[]',
    actor_name    text,
    proof         text NOT NULL,
    proof_ref     text,
    trust         text NOT NULL CHECK (trust IN ('owner_proven', 'owner_likely', 'known', 'outside', 'lookalike')),
    privacy       jsonb NOT NULL,
    origin_tags   text[] NOT NULL DEFAULT '{}',
    retention_class text NOT NULL,
    retain_until  timestamptz,
    purged_at     timestamptz,
    adapter       text NOT NULL,
    adapter_version int NOT NULL,
    channel       text NOT NULL,                                    -- where it came from; erasure and retention go by it
    account_class text NOT NULL CHECK (account_class IN ('personal', 'work')),
    UNIQUE (source, subject, revision)
);
CREATE INDEX obs_thread ON observation (thread_ref) WHERE thread_ref IS NOT NULL;
CREATE INDEX obs_valid ON observation USING gist (t_valid);
CREATE INDEX obs_expiry ON observation (retain_until) WHERE purged_at IS NULL;
CREATE INDEX obs_tags ON observation USING gin (origin_tags);
CREATE INDEX obs_channel ON observation (channel, account_class);

CREATE TABLE part (
    observation_id bytea NOT NULL REFERENCES observation ON DELETE CASCADE,
    part_id       text NOT NULL,
    role          text NOT NULL,
    media_type    text NOT NULL,
    fidelity      text NOT NULL CHECK (fidelity IN ('source', 'rendition', 'decoded', 'reading')),
    blob_digest   bytea REFERENCES blob,
    body          text,                                             -- inline text or canonical JSON; NULL after expiry
    body_sha      bytea NOT NULL,
    derived_from  text,
    parent_part   text,
    generator     jsonb,
    source_part   text,
    name_shown    text,
    lang          text,
    PRIMARY KEY (observation_id, part_id)
);

CREATE TABLE segment (
    id            bytea PRIMARY KEY,                                -- sha256(observation_id, part_id, canonical selector)
    observation_id bytea NOT NULL,
    part_id       text NOT NULL,
    idx           int NOT NULL,
    kind          text NOT NULL,
    selector      jsonb NOT NULL,
    author        text NOT NULL,
    origin        text NOT NULL,
    outside       boolean NOT NULL,
    instruction   boolean NOT NULL DEFAULT false,
    quote_of      bytea REFERENCES segment ON DELETE SET NULL,
    content_sha   bytea NOT NULL,
    lang          text,
    FOREIGN KEY (observation_id, part_id) REFERENCES part ON DELETE CASCADE
);
CREATE INDEX seg_obs ON segment (observation_id, idx);
CREATE INDEX seg_sha ON segment (content_sha);
CREATE INDEX part_blob ON part (blob_digest) WHERE blob_digest IS NOT NULL;

CREATE TABLE description (
    id            bytea PRIMARY KEY,                                -- sha256(segment_id, kind, generator, version, input)
    segment_id    bytea NOT NULL REFERENCES segment ON DELETE CASCADE,
    kind          text NOT NULL,
    fidelity      text NOT NULL CHECK (fidelity IN ('rendition', 'decoded', 'reading')),
    value         jsonb,
    lang          text,
    partial       boolean NOT NULL DEFAULT false,
    engine_score  real,
    agent         text NOT NULL CHECK (agent IN ('code', 'model', 'device', 'owner')),
    generator     text NOT NULL,
    generator_version text NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX desc_seg ON description (segment_id, kind);

-- The graph. node: entities, events, matters. facet: identity keys and attributes. edge: every relation.
-- support: what each of them rests on.
CREATE TABLE node (
    id            uuid PRIMARY KEY,
    type          text NOT NULL,                                    -- catalog/types/nodes.toml
    class         text NOT NULL CHECK (class IN ('entity', 'event', 'matter')),
    made_by       text NOT NULL CHECK (made_by IN ('model', 'code', 'owner')),
    agent         text,
    canonical_id  uuid NOT NULL REFERENCES node DEFERRABLE INITIALLY DEFERRED,  -- = id unless merged through same_as
    status        text NOT NULL DEFAULT 'provisional' CHECK (status IN ('provisional', 'confirmed', 'retired')),
    valid         tstzrange,                                        -- when an event happened
    attrs         jsonb NOT NULL DEFAULT '{}',                      -- catalog-checked codes, no free text
    created_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
    op_id         uuid NOT NULL
);
CREATE INDEX node_type ON node (type);
CREATE INDEX node_canon ON node (canonical_id);
CREATE INDEX node_when ON node USING gist (valid) WHERE class = 'event';

CREATE TABLE facet (
    id            uuid NOT NULL,
    ver           int NOT NULL,
    node_id       uuid NOT NULL REFERENCES node ON DELETE CASCADE,
    strength      text NOT NULL CHECK (strength IN ('key', 'structure', 'name', 'attribute', 'appearance')),
    name          text NOT NULL,
    issuer        text NOT NULL DEFAULT '',
    value_norm    text NOT NULL,
    value_shown   text,
    made_by       text NOT NULL CHECK (made_by IN ('model', 'code', 'owner')),
    valid         tstzrange NOT NULL DEFAULT tstzrange(NULL, NULL),
    sys           tstzrange NOT NULL DEFAULT tstzrange(now(), NULL),
    op_id         uuid NOT NULL,
    PRIMARY KEY (id, ver),
    EXCLUDE USING gist (id WITH =, sys WITH &&)
);
CREATE UNIQUE INDEX facet_live_key ON facet (name, issuer, value_norm) WHERE strength = 'key' AND upper_inf(sys);  -- one live holder per hard key
CREATE INDEX facet_lookup ON facet (name, value_norm) WHERE upper_inf(sys);
CREATE INDEX facet_node ON facet (node_id) WHERE upper_inf(sys);

CREATE TABLE edge (
    edge_id       uuid NOT NULL,                                    -- one row per version; the current one has an open sys
    ver           int NOT NULL,
    from_id       uuid NOT NULL REFERENCES node ON DELETE CASCADE,
    to_id         uuid NOT NULL REFERENCES node ON DELETE CASCADE,
    CHECK (from_id <> to_id),
    type          text NOT NULL,
    label         text,                                             -- free for related_to, a role code for role, else NULL
    made_by       text NOT NULL CHECK (made_by IN ('model', 'code', 'owner')),
    agent         text,
    grade         text NOT NULL CHECK (grade IN ('hypothesis', 'corroborated', 'confirmed')),
    confirmed_by  text CHECK (confirmed_by IN ('key', 'owner')),
    CHECK ((grade = 'confirmed') = (confirmed_by IS NOT NULL)),
    status        text NOT NULL DEFAULT 'live' CHECK (status IN ('live', 'proposed', 'retracted', 'rejected')),
    reason        text,                                             -- the maker's reason: derived; never logged
    valid         tstzrange NOT NULL DEFAULT tstzrange(NULL, NULL), -- when the relation holds in the world
    sys           tstzrange NOT NULL DEFAULT tstzrange(now(), NULL),-- when this version was the current belief
    op_id         uuid NOT NULL,
    PRIMARY KEY (edge_id, ver),
    EXCLUDE USING gist (edge_id WITH =, sys WITH &&)
);
CREATE UNIQUE INDEX edge_live ON edge (edge_id) WHERE upper_inf(sys);
CREATE INDEX edge_asof ON edge USING gist (sys);
CREATE INDEX edge_out ON edge (from_id, type) INCLUDE (to_id, grade, edge_id) WHERE upper_inf(sys) AND status = 'live';
CREATE INDEX edge_in ON edge (to_id, type) INCLUDE (from_id, grade, edge_id) WHERE upper_inf(sys) AND status = 'live';

CREATE TABLE support (
    id            uuid PRIMARY KEY,                                 -- prov:wasDerivedFrom for every node, facet and edge
    target_kind   text NOT NULL CHECK (target_kind IN ('node', 'facet', 'edge')),
    target_id     uuid NOT NULL,
    kind          text NOT NULL CHECK (kind IN ('evidence', 'key_match', 'structure', 'owner')),
    added_by      text NOT NULL CHECK (added_by IN ('model', 'code', 'owner')),
    turn_id       uuid,
    observation_id bytea NOT NULL REFERENCES observation ON DELETE CASCADE,  -- for kind 'owner': the owner's answer
    segment_id    bytea REFERENCES segment ON DELETE CASCADE,
    sub_selector  jsonb,
    slot          text,
    quote         text,                                             -- copied from the source by code, NULL after expiry
    quote_sha     bytea,
    as_read       boolean NOT NULL DEFAULT false,                   -- the quote is a reading
    state         text NOT NULL DEFAULT 'resolved' CHECK (state IN ('resolved', 'expired')),
    added_at      timestamptz NOT NULL DEFAULT now(),
    op_id         uuid NOT NULL
);
CREATE INDEX support_target ON support (target_kind, target_id);
CREATE INDEX support_obs ON support (observation_id);

-- Derived state: caches of the replay, never evidence.
CREATE TABLE matter_state (
    matter_id     uuid NOT NULL REFERENCES node ON DELETE CASCADE,
    seq           int NOT NULL,
    event_id      uuid NOT NULL REFERENCES node ON DELETE CASCADE,
    edge_id       uuid NOT NULL,
    t_event       timestamptz NOT NULL,
    from_state    text NOT NULL,
    to_state      text NOT NULL,
    applied       boolean NOT NULL,
    reasons       text[] NOT NULL,
    PRIMARY KEY (matter_id, seq)
);

CREATE TABLE matter_head (
    matter_id     uuid PRIMARY KEY REFERENCES node ON DELETE CASCADE,
    playbook      text NOT NULL,
    playbook_digest bytea NOT NULL,
    state         text NOT NULL,
    standing      text NOT NULL CHECK (standing IN ('provisional', 'confirmed')),
    status        text NOT NULL CHECK (status IN ('open', 'closed', 'archived')),
    who_owes      text,
    replay_sha    bytea NOT NULL,
    replayed_at   timestamptz NOT NULL
);

CREATE TABLE expectation (
    id            uuid PRIMARY KEY,
    matter_id     uuid NOT NULL REFERENCES node ON DELETE CASCADE,
    rule_ref      text NOT NULL,
    event_type    text NOT NULL,
    from_role     text,
    time_window   tstzrange NOT NULL,
    senses        text[] NOT NULL,
    cues          jsonb NOT NULL,
    on_miss       text NOT NULL CHECK (on_miss IN ('ask', 'remind', 'ignore')),
    state         text NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'met', 'missed', 'cancelled')),
    met_by        uuid REFERENCES node ON DELETE SET NULL
);
CREATE INDEX expect_open ON expectation USING gist (time_window) WHERE state = 'open';

CREATE TABLE question (
    id            uuid PRIMARY KEY,
    kind          text NOT NULL CHECK (kind IN ('link', 'identity', 'overdue', 'contradiction')),
    about         jsonb NOT NULL,                                   -- [{kind, id}], the doubts it settles
    options       jsonb NOT NULL,
    value         real NOT NULL,
    cost          real NOT NULL,
    ask_window    tstzrange,
    channel       text,
    state         text NOT NULL DEFAULT 'candidate' CHECK (state IN ('candidate', 'released', 'answered', 'expired', 'dismissed')),
    answer_observation bytea REFERENCES observation ON DELETE SET NULL,
    created_at    timestamptz NOT NULL DEFAULT now()
);

-- The replay cache.
CREATE TABLE model_output (
    input_sha     bytea,
    prompt_version text,
    slot          text,
    output        jsonb NOT NULL,
    observation_id bytea REFERENCES observation ON DELETE CASCADE,
    PRIMARY KEY (input_sha, prompt_version, slot)
);

-- The journal: append-only; ids, codes, hashes; never text.
CREATE TABLE change_log (
    seq           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at            timestamptz NOT NULL DEFAULT clock_timestamp(),
    op_id         uuid NOT NULL,
    turn_id       uuid,
    actor         text NOT NULL CHECK (actor IN ('model', 'code', 'owner')),
    agent         text,
    tool          text,
    op            text NOT NULL,
    target_kind   text,
    target_id     uuid,
    codes         text[] NOT NULL DEFAULT '{}',
    before_sha    bytea,
    after_sha     bytea
);
REVOKE UPDATE, DELETE ON change_log FROM PUBLIC;

-- Versioned tables are append-only: a version can only be closed; only the eraser deletes.
CREATE FUNCTION versioned_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF current_setting('perception.erasing', true) = 'on' THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION 'append-only: only erasure deletes a version';
    END IF;
    IF NOT upper_inf(OLD.sys) OR lower(NEW.sys) <> lower(OLD.sys)
       OR (to_jsonb(NEW) - 'sys') <> (to_jsonb(OLD) - 'sys') THEN
        RAISE EXCEPTION 'append-only: a version can only be closed';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER edge_guard BEFORE UPDATE OR DELETE ON edge FOR EACH ROW EXECUTE FUNCTION versioned_guard();
CREATE TRIGGER facet_guard BEFORE UPDATE OR DELETE ON facet FOR EACH ROW EXECUTE FUNCTION versioned_guard();

-- Columns that hold user data: the retention service nulls or deletes them at expiry.
COMMENT ON COLUMN observation.actor_name IS 'user data: purged by retention';
COMMENT ON COLUMN part.body IS 'user data: purged by retention';
COMMENT ON COLUMN part.name_shown IS 'user data: purged by retention';
COMMENT ON COLUMN description.value IS 'user data: purged by retention';
COMMENT ON COLUMN support.quote IS 'user data: purged by retention';
COMMENT ON COLUMN facet.value_shown IS 'user data: purged by retention';
COMMENT ON COLUMN edge.reason IS 'user data: purged by retention';
COMMENT ON COLUMN edge.label IS 'user data: purged by retention';
COMMENT ON COLUMN model_output.output IS 'user data: purged by retention';
