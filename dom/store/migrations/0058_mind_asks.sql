-- Asks that close (cross-chat initiative, PR 1a). A ping to the owner is an ordinary `cross_chat` row; `mind_id` links it
-- to the `ask` item it carries, so the item follows the row's status. One item reaches one chat at most once. `shadow`
-- marks an item Dom only logged ("would have"): no turn is ever shown it. An older build ignores both columns.
ALTER TABLE cross_chat ADD COLUMN mind_id INTEGER REFERENCES mind(id) ON DELETE SET NULL;
CREATE UNIQUE INDEX idx_cross_chat_mind ON cross_chat(mind_id, target_chat_id) WHERE mind_id IS NOT NULL;
ALTER TABLE mind ADD COLUMN shadow INTEGER NOT NULL DEFAULT 0 CHECK (shadow IN (0, 1));

PRAGMA user_version = 59;
