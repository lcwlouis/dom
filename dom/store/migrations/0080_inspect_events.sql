-- Safe, typed build/task inspector observations per desktop task attempt.
-- Keyed by (task_id, attempt, seq) with monotonic seq per (task_id, attempt) and bounded retention pruned on write.
-- Never stores raw paths, shell output, source, prompts, secrets, or model scratch text.
CREATE TABLE IF NOT EXISTS inspect_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    task_id INTEGER NOT NULL REFERENCES desktop_tasks(id) ON DELETE CASCADE,
    attempt INTEGER NOT NULL DEFAULT 1 CHECK(attempt >= 1),
    seq INTEGER NOT NULL CHECK(seq >= 1),
    kind TEXT NOT NULL,
    phase TEXT NOT NULL,
    outcome TEXT NOT NULL,
    artifact_kind TEXT,
    reason TEXT,
    recorded_at TEXT NOT NULL,
    UNIQUE(task_id, attempt, seq)
);
CREATE INDEX IF NOT EXISTS idx_inspect_events_task_attempt
    ON inspect_events (chat_id, task_id, attempt, seq DESC);

ALTER TABLE desktop_tasks ADD COLUMN attempt INTEGER NOT NULL DEFAULT 1;

PRAGMA user_version = 81;
