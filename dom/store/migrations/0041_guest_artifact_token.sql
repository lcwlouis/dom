-- The stable identity of a guest desktop task's kept screenshots: a random token stored with the row, so the pictures are
-- never found by a task number that could be used again. Owner tasks have none; guest tasks get one when they are queued.
ALTER TABLE desktop_tasks ADD COLUMN artifact_token TEXT;
CREATE UNIQUE INDEX idx_desktop_artifact_token ON desktop_tasks (artifact_token) WHERE artifact_token IS NOT NULL;
PRAGMA user_version = 42;
