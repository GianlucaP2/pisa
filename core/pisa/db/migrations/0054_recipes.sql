-- Recipes (0.1.20): skills pisa drafts for itself over the tools it already has, the runs that judge them,
-- the gaps it can't fill, and the night's consolidation log. Each row is his data: the `memory` family
-- erases them by age, and `pisa data export recipes` gives them to him.

-- One recipe a row: its whole `SKILL.md` (the catalog's format), only here (no file): the turn's skill index
-- reads the kept ones from these rows, like any skill. A removed one stays, so it is never
-- learned again.
CREATE TABLE recipes (
    name       text PRIMARY KEY CHECK (name ~ '^[a-z0-9]+(-[a-z0-9]+)*$' AND char_length(name) <= 64),
    status     text NOT NULL CHECK (status IN ('draft', 'kept', 'removed')),
    text       text NOT NULL CHECK (char_length(text) <= 8000),
    tools      text[] NOT NULL,  -- its `pisa.tools`, in order: what it is, without reading its text
    failed     text[] NOT NULL DEFAULT '{}',  -- the codes its last judgement failed with
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    kept_at    timestamptz,
    told_at    timestamptz,  -- the daily summary said it was learned
    removed_at timestamptz,
    removed_by text CHECK (removed_by IN ('owner', 'check')),
    CHECK ((status <> 'kept') OR (kept_at IS NOT NULL)),
    CHECK ((status <> 'removed') OR (removed_at IS NOT NULL AND removed_by IS NOT NULL))
);

-- A run of a recipe's steps through the normal turn path: the turn's reply (its message), the ordered calls
-- with their tool, result code and id, and their argument names with, per value, only codes (its kinds:
-- url, host, ip, email, key or none; a size class; a sha256 prefix; the connectors it names), never a value;
-- the approval, undo and correction events (each pointing back to a call), and the six checks' codes.
CREATE TABLE recipe_runs (
    id         uuid PRIMARY KEY,
    recipe     text NOT NULL REFERENCES recipes (name) ON DELETE CASCADE,
    message_id bigint REFERENCES messages (id) ON DELETE SET NULL,
    dry        boolean NOT NULL DEFAULT false,
    at         timestamptz NOT NULL,
    calls      jsonb NOT NULL,
    events     jsonb NOT NULL DEFAULT '[]',
    checks     jsonb NOT NULL DEFAULT '[]',
    judged_at  timestamptz
);
CREATE UNIQUE INDEX recipe_runs_once ON recipe_runs (recipe, message_id);
CREATE INDEX recipe_runs_at ON recipe_runs (at);

-- A request pisa had no skill for, or a recipe that would need what pisa can't add itself (a tool, a source,
-- a key, an egress): ids, the request's kind (a tool's name) and codes only. He sees them; never worked
-- around.
CREATE TABLE recipe_gaps (
    id         uuid PRIMARY KEY,
    kind       text NOT NULL CHECK (kind ~ '^[a-z][a-z0-9_]{0,63}$'),
    reason     text NOT NULL CHECK (reason IN ('no_skill', 'needs_tool', 'needs_source', 'needs_key',
                                               'needs_egress')),
    message_id bigint REFERENCES messages (id) ON DELETE SET NULL,
    recipe     text,
    at         timestamptz NOT NULL,
    filled_at  timestamptz
);
CREATE UNIQUE INDEX recipe_gaps_once ON recipe_gaps (message_id, reason) WHERE message_id IS NOT NULL;
CREATE UNIQUE INDEX recipe_gaps_recipe ON recipe_gaps (recipe, reason) WHERE message_id IS NULL;
CREATE INDEX recipe_gaps_at ON recipe_gaps (at);

-- Every change the night's consolidation made (codes and ids only), with what undoing it puts back.
CREATE TABLE consolidation_changes (
    id        uuid PRIMARY KEY,
    night     date NOT NULL,
    kind      text NOT NULL CHECK (kind IN ('taste_kept', 'exclusion_kept', 'memory_merged', 'recipe_drafted',
                                            'recipe_kept', 'recipe_removed')),
    ref       text NOT NULL,  -- the claim's id or the recipe's name
    before    jsonb NOT NULL,
    at        timestamptz NOT NULL,
    undone_at timestamptz
);
CREATE INDEX consolidation_changes_at ON consolidation_changes (at);
