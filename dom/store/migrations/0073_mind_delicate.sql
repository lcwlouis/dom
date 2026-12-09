-- A fourth care level for follow-ups, `delicate` (owner decision 2026-12-09): a job interview, a job change or
-- application, an exam, waiting on results. Said in a group, it may be checked back on only in that person's own DM.
-- SQLite can't widen a CHECK in place, so `mind` is rebuilt with its ids, indexes and AUTOINCREMENT counter. Foreign
-- keys are off while migrations run, so `cross_chat.mind_id` and `parent_id` keep pointing at the same ids.
CREATE TABLE mind_delicate (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('happening', 'ask', 'follow_up', 'news')),
    source_chat_id INTEGER NOT NULL,
    source_scope TEXT NOT NULL CHECK (source_scope IN ('owner_dm', 'group', 'friend_dm')),
    source_title TEXT NOT NULL DEFAULT '',
    source_msg_id INTEGER,
    said_by INTEGER,
    gist TEXT NOT NULL CHECK (length(gist) BETWEEN 1 AND 160),
    care TEXT NOT NULL DEFAULT 'plain' CHECK (care IN ('plain', 'personal', 'delicate', 'sensitive')),
    target_chat_id INTEGER,
    due_at TEXT,
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'acting', 'waiting', 'done', 'dropped')),
    why TEXT NOT NULL DEFAULT '',
    drop_reason TEXT,
    parent_id INTEGER REFERENCES mind(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    shadow INTEGER NOT NULL DEFAULT 0 CHECK (shadow IN (0, 1)),
    waited_at TEXT
);
INSERT INTO mind_delicate (
    id, kind, source_chat_id, source_scope, source_title, source_msg_id, said_by, gist, care, target_chat_id, due_at,
    state, why, drop_reason, parent_id, created_at, updated_at, expires_at, shadow, waited_at
)
SELECT
    id, kind, source_chat_id, source_scope, source_title, source_msg_id, said_by, gist, care, target_chat_id, due_at,
    state, why, drop_reason, parent_id, created_at, updated_at, expires_at, shadow, waited_at
FROM mind;
-- Keep the counter past a deleted last row, so a deleted item's id is never given again.
INSERT INTO sqlite_sequence (name, seq)
SELECT 'mind_delicate', 0 WHERE NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name = 'mind_delicate');
UPDATE sqlite_sequence SET seq = MAX(seq, COALESCE(
    (SELECT seq FROM sqlite_sequence WHERE name = 'mind'), 0
)) WHERE name = 'mind_delicate';
DROP TABLE mind;
ALTER TABLE mind_delicate RENAME TO mind;
CREATE INDEX idx_mind_open ON mind(state, expires_at);
CREATE INDEX idx_mind_source ON mind(source_chat_id);

PRAGMA user_version = 74;
