-- What Dom started on his own (openers, check-ins, follow-ups), so the owner can rate each one: "good", or "not_this",
-- which keeps him from starting on that topic in that chat again. The words themselves stay in `messages` and `mind`:
-- what is deleted or forgotten there is gone here too.
CREATE TABLE IF NOT EXISTS started_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('opener', 'checkin', 'follow_up')),
    chat_id INTEGER NOT NULL,
    mind_id INTEGER,  -- the follow-up it checked back on
    goal_id INTEGER,  -- the goal it checked in on
    buttons_msg_id INTEGER,  -- the message in the owner's DM that carries its buttons
    sent_at TEXT NOT NULL,
    verdict TEXT CHECK (verdict IS NULL OR verdict IN ('good', 'not_this')),
    decided_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_started_messages_chat ON started_messages (chat_id, verdict);
CREATE INDEX IF NOT EXISTS idx_started_messages_mind ON started_messages (mind_id);
CREATE TABLE IF NOT EXISTS started_message_parts (
    message_id INTEGER PRIMARY KEY,  -- messages.id, which stays the same when a chat is upgraded or changes bot
    started_id INTEGER NOT NULL REFERENCES started_messages (id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_started_message_parts ON started_message_parts (started_id);

PRAGMA user_version = 87;
