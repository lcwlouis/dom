-- What Dom has going on across his chats (cross-chat initiative §2.1): one row per item. `happening` is what Dom just
-- did in a group or friend's DM (the elsewhere line); `ask`, `follow_up` and `news` come with later builds.
-- `source_scope` and `source_title` are the source chat's scope and title when the item was noted, so who may hear it
-- is decided from the row alone. `said_by` is a Telegram user id, never a name. Rows are kept 30 days for the log.
CREATE TABLE mind (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('happening', 'ask', 'follow_up', 'news')),
    source_chat_id INTEGER NOT NULL,
    source_scope TEXT NOT NULL CHECK (source_scope IN ('owner_dm', 'group', 'friend_dm')),
    source_title TEXT NOT NULL DEFAULT '',
    source_msg_id INTEGER,
    said_by INTEGER,
    gist TEXT NOT NULL CHECK (length(gist) BETWEEN 1 AND 160),
    care TEXT NOT NULL DEFAULT 'plain' CHECK (care IN ('plain', 'personal', 'sensitive')),
    target_chat_id INTEGER,
    due_at TEXT,
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'acting', 'waiting', 'done', 'dropped')),
    why TEXT NOT NULL DEFAULT '',
    drop_reason TEXT,
    parent_id INTEGER REFERENCES mind(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX idx_mind_open ON mind(state, expires_at);
CREATE INDEX idx_mind_source ON mind(source_chat_id);

PRAGMA user_version = 58;
