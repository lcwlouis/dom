-- A call to a model with no known price is recorded with no cost (NULL), not as $0, and the spend caps count it at the
-- dearest known rate. `cost_usd` was NOT NULL, so the table is rebuilt with it nullable, keeping every row (and its
-- `settled` flag and `turn_id`) as it was.
ALTER TABLE usage RENAME TO usage_before_unpriced;
CREATE TABLE usage (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN (
        'chat', 'triage', 'media', 'memory', 'search', 'reflection', 'guard', 'desktop', 'escalation',
        'studio_voice', 'studio_image', 'studio_video', 'embedding', 'assistant', 'news', 'subscription'
    )),
    model TEXT NOT NULL,
    endpoint_host TEXT NOT NULL,
    chat_id INTEGER,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost_usd REAL,
    fallback INTEGER NOT NULL CHECK(fallback IN (0, 1)),
    settled INTEGER NOT NULL DEFAULT 0,
    turn_id INTEGER
);
INSERT INTO usage (id, at, kind, model, endpoint_host, chat_id, input_tokens, output_tokens, cost_usd, fallback, settled, turn_id)
    SELECT id, at, kind, model, endpoint_host, chat_id, input_tokens, output_tokens, cost_usd, fallback, settled, turn_id
    FROM usage_before_unpriced;
DROP TABLE usage_before_unpriced;
CREATE INDEX idx_usage_at ON usage(at);
CREATE INDEX idx_usage_turn ON usage(turn_id);

PRAGMA user_version = 43;
