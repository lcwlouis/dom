-- Side threads (docs/superpowers/specs/2026-12-08-side-threads.md): a short conversation started from one message of a
-- chat, with its own history. Its messages carry its id in `messages.thread_id`, as a forum topic's do: a negative id
-- is a reply chain Telegram never sees as a thread, a positive one a topic in a private chat. `anchor_msg_id` is the
-- main-chat message it started from; `summary` is the one line about where it stands that the main chat's turns read.
-- An older build ignores the table and reads a side thread's messages as a forum topic of their own.
CREATE TABLE side_threads (
    chat_id TEXT NOT NULL,
    thread_id INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('replies', 'topic')),
    anchor_msg_id INTEGER,
    title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 128),
    summary TEXT CHECK (summary IS NULL OR length(summary) <= 300),
    summary_at TEXT,
    origin TEXT NOT NULL CHECK (origin IN ('dashboard', 'telegram')),
    created_at TEXT NOT NULL,
    PRIMARY KEY (chat_id, thread_id),
    CHECK ((kind = 'replies') = (thread_id < 0))
);
CREATE INDEX idx_side_threads_anchor ON side_threads(chat_id, anchor_msg_id);

PRAGMA user_version = 66;
