-- The chat window and the Talk page read one chat by row id (docs/superpowers/specs/2026-12-08-stage6-optimisation.md
-- §4.4). A (chat_id, id) index gives that order without a temporary sort. idx_messages_chat_msg_id goes: the unique
-- (chat_id, msg_id) index from 0003 serves every lookup by message id.
CREATE INDEX IF NOT EXISTS idx_messages_chat_id ON messages(chat_id, id);
DROP INDEX IF EXISTS idx_messages_chat_msg_id;

-- The search row is rewritten only when a column it holds, or whether the message is deleted, changes. Marking a
-- message seen, storing a media description or settling a command leaves it alone.
DROP TRIGGER IF EXISTS messages_au;
CREATE TRIGGER messages_au AFTER UPDATE OF text, chat_id, visibility_scope, sender_handle, sender_name, is_deleted
ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, chat_id, visibility_scope, sender_handle, sender_name, text)
    VALUES ('delete', old.id, old.chat_id, old.visibility_scope, old.sender_handle, old.sender_name, old.text);
    INSERT INTO messages_fts(rowid, chat_id, visibility_scope, sender_handle, sender_name, text)
    SELECT new.id, new.chat_id, new.visibility_scope, new.sender_handle, new.sender_name, new.text
    WHERE new.is_deleted = 0;
END;

PRAGMA user_version = 71;
