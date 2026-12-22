-- Talk counts each side thread and pages a selected thread in message order.
-- Keep main-chat traffic out of this index.
CREATE INDEX IF NOT EXISTS idx_messages_thread ON messages(chat_id, thread_id, id)
    WHERE thread_id IS NOT NULL;

-- Tool discovery and the waiting list only need undecided cards. Completed
-- proposals can outnumber them by several orders of magnitude.
CREATE INDEX IF NOT EXISTS idx_proposals_pending_kind ON proposals(kind)
    WHERE status = 'pending';

-- The memory pass checks even settled corrections by the message that asked.
-- Keep legacy cards and unreadable JSON out of this lookup.
CREATE INDEX IF NOT EXISTS idx_proposals_memory_request ON proposals(json_extract(body_json, '$.request.message'))
    WHERE kind = 'memory_edit' AND json_valid(body_json) AND json_extract(body_json, '$.request.message') IS NOT NULL;

-- Look up current work without scanning the owner's completed history.
-- The implicit rowid is the last sort key for both reads.
CREATE INDEX IF NOT EXISTS idx_reminders_active_due ON reminders(chat_id, due_at)
    WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_desktop_active_chat ON desktop_tasks(chat_id)
    WHERE status IN ('queued', 'running', 'waiting_owner');

PRAGMA user_version = 86;
