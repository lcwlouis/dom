-- Talk counts each side thread and pages a selected thread in message order.
-- Keep main-chat traffic out of this index.
CREATE INDEX IF NOT EXISTS idx_messages_thread ON messages(chat_id, thread_id, id)
    WHERE thread_id IS NOT NULL;

PRAGMA user_version = 86;
