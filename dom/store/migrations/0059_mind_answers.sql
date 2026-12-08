-- The answer goes back (cross-chat initiative, PR 1d). The owner's answer to an ask is an ordinary `message` row linked
-- to the item, like its ping. A cancelled or refused delivery no longer counts against "one item reaches one chat once",
-- so Dom may try again; `unsent_at` is when the owner took a sent message back (Unsend). An older build ignores both.
DROP INDEX idx_cross_chat_mind;
CREATE UNIQUE INDEX idx_cross_chat_mind ON cross_chat(mind_id, target_chat_id) WHERE mind_id IS NOT NULL AND status != 'dropped';
ALTER TABLE cross_chat ADD COLUMN unsent_at TEXT;

PRAGMA user_version = 60;
