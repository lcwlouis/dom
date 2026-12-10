-- The chat the message an item rests on lives in. `source_chat_id` follows a group that became a supergroup (who may
-- hear it is decided there); the message keeps its old chat and its own number, and supergroup numbers start again
-- at 1, so the message is looked up here. Set when the item is noted and never moved.
ALTER TABLE mind ADD COLUMN source_msg_chat_id INTEGER;
UPDATE mind SET source_msg_chat_id = source_chat_id;
-- An item an earlier build already moved with its group: noted before the upgrade, its message is in the old chat.
UPDATE mind SET source_msg_chat_id = (
    SELECT CAST(m.old_chat_id AS INTEGER) FROM chat_migrations m
    WHERE m.new_chat_id = CAST(mind.source_chat_id AS TEXT) AND mind.created_at < m.migrated_at
    ORDER BY m.migrated_at LIMIT 1
)
WHERE EXISTS (
    SELECT 1 FROM chat_migrations m
    WHERE m.new_chat_id = CAST(mind.source_chat_id AS TEXT) AND mind.created_at < m.migrated_at
);

PRAGMA user_version = 77;
