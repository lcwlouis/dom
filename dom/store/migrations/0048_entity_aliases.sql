-- Earlier names of renamed place, project and goal notes (dom/entity_ops.py). A note keeps its lines, tags, links and
-- photo when the owner renames it; its old key stays here so a reference that still names it (a former file, a journal
-- archive, a bookmark, an older prompt) resolves to the note it became. One row per old key, always pointing at the
-- current key: a later rename updates the rows that pointed at the old name. Additive; nothing existing changes.

CREATE TABLE IF NOT EXISTS entity_aliases (
    kind TEXT NOT NULL CHECK (kind IN ('place', 'project', 'goal')),
    old_key TEXT NOT NULL,
    new_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (kind, old_key)
);

PRAGMA user_version = 49;
