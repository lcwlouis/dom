-- One question the owner asked an approved friend (dom.questions): what was asked, the answers they may pick, the
-- deadline and, once Telegram confirmed it, the message carrying the buttons. `delivery_id` is the outbound message in
-- `cross_chat`; the report back to the owner is another `cross_chat` row, `source_message` = 'question:<id>'.
-- Additive: an older release ignores this table.
CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id INTEGER UNIQUE,
    chat_id INTEGER NOT NULL,      -- the friend's DM; only the person whose DM it is may answer
    friend TEXT NOT NULL,          -- what the owner calls that chat, as the report names them
    question TEXT NOT NULL,
    choices TEXT NOT NULL,         -- JSON list of labels, in button order
    closes_at TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'filed'
        CHECK (state IN ('filed', 'open', 'withheld', 'answered', 'expired', 'failed', 'cancelled')),
    message_id INTEGER,
    answer TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_questions_chat ON questions (chat_id, state);
CREATE INDEX IF NOT EXISTS idx_questions_live ON questions (closes_at) WHERE state IN ('filed', 'open', 'withheld');

PRAGMA user_version = 88;
