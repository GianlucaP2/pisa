-- Spaces: one lasting surface a topic or a task (a trip, a project, a week of meetings). pisa composes its
-- blocks; the owner ticks, reorders and removes them; every change is an op with its inverse (history, undo).
-- A space keeps words and times, and of a place only pisa's place id (a Google place's: Google's terms keep
-- only its place_id); never mail text. `ai_label`: the machine-made label shown on it (EU AI Act Art. 50).
CREATE TABLE spaces (
    id uuid PRIMARY KEY,
    title text NOT NULL CHECK (length(title) BETWEEN 1 AND 120),
    revision integer NOT NULL DEFAULT 0 CHECK (revision >= 0),
    ai_label text NOT NULL CHECK (length(ai_label) BETWEEN 1 AND 120),
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);
CREATE INDEX spaces_updated_at_idx ON spaces (updated_at DESC);
-- A block, with its stable id (an op names it), its optional group (a day, a lane of the page) and its
-- place in the space's order. `body` is the block's own fields (its type included), as code checked them.
CREATE TABLE space_blocks (
    space_id uuid NOT NULL REFERENCES spaces (id) ON DELETE CASCADE,
    block_id text NOT NULL CHECK (length(block_id) BETWEEN 1 AND 40),
    grp text CHECK (grp IS NULL OR length(grp) BETWEEN 1 AND 40),
    position integer NOT NULL CHECK (position >= 0),
    body jsonb NOT NULL CHECK (jsonb_typeof(body) = 'object'),
    PRIMARY KEY (space_id, block_id)
);
-- The history: one row an op. `revision` is the space's revision the op made; a change of several ops is
-- one revision. `actor`: pisa (a turn, `turn_id`) or the owner (the app). A turn's ops are one undo group
-- (its turn_id), an owner's change its own. `inverse` undoes the op; `undone` marks an op undone, `undo` an op
-- that undid another.
CREATE TABLE space_ops (
    space_id uuid NOT NULL REFERENCES spaces (id) ON DELETE CASCADE,
    revision integer NOT NULL CHECK (revision >= 1),
    n smallint NOT NULL CHECK (n >= 0),
    actor text NOT NULL CHECK (actor IN ('pisa', 'owner')),
    turn_id text CHECK (turn_id IS NULL OR length(turn_id) BETWEEN 1 AND 64),
    op jsonb NOT NULL CHECK (jsonb_typeof(op) = 'object'),
    inverse jsonb NOT NULL CHECK (jsonb_typeof(inverse) = 'array'),
    undone boolean NOT NULL DEFAULT false,
    undo boolean NOT NULL DEFAULT false,
    at timestamptz NOT NULL,
    PRIMARY KEY (space_id, revision, n)
);
