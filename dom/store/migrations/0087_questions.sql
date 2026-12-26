-- One question the owner asked an approved friend (dom.questions): who asked it and in which message, the answers the
-- friend may pick, the deadline and, once Telegram confirmed it, the message carrying the buttons. `delivery_id` is the
-- outbound message in `cross_chat`; the report back is another `cross_chat` row, `source_message` = 'question:<id>'.
-- Additive: an older release ignores this table.
CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id INTEGER UNIQUE,
    owner_id INTEGER NOT NULL,     -- who asked; only they can get the report
    source TEXT NOT NULL,          -- versions of the message(s) they asked it in (dom.contextual.RequestStamp), no words
    chat_id INTEGER NOT NULL,      -- the friend's DM; only the person whose DM it is may answer
    friend TEXT NOT NULL,          -- what the owner calls that chat, as the report names them
    question TEXT NOT NULL,
    choices TEXT NOT NULL,         -- JSON list of labels, in button order
    closes_at TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'filed'
        CHECK (state IN ('filed', 'open', 'withheld', 'answered', 'expired', 'failed', 'cancelled')),
    message_id INTEGER,
    answer TEXT,
    offered INTEGER,               -- the choice a longer reply may send by itself, with its own button
    buttons_due INTEGER NOT NULL DEFAULT 0,  -- above 0: the buttons on the message are behind, for the worker to redraw
    revoked INTEGER NOT NULL DEFAULT 0,      -- the chat was closed to Dom since; never cleared
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_questions_chat ON questions (chat_id, state);
CREATE INDEX IF NOT EXISTS idx_questions_live ON questions (closes_at) WHERE state IN ('filed', 'open', 'withheld');

-- Blocked or unapproved, even for a moment, by any path: nothing waiting on that chat is sent, answered or reported,
-- however the chat comes back.
CREATE TRIGGER IF NOT EXISTS questions_revoked AFTER UPDATE OF authorization_status, reachable ON chats
WHEN NEW.authorization_status != 'approved' OR NEW.reachable = 0
BEGIN
    UPDATE questions SET revoked = 1, offered = NULL, buttons_due = buttons_due + (state IN ('open', 'withheld')),
        state = CASE WHEN state IN ('open', 'withheld') THEN 'cancelled' ELSE state END
    WHERE chat_id = CAST(NEW.chat_id AS INTEGER) AND revoked = 0;
END;

PRAGMA user_version = 88;
