ALTER TABLE turns ADD COLUMN phase_timings TEXT;
ALTER TABLE turns ADD COLUMN build_active INTEGER;

CREATE INDEX idx_desktop_build_active_at ON desktop_tasks(finished_at, started_at) WHERE project IS NOT NULL;

PRAGMA user_version = 82;
