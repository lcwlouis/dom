ALTER TABLE turns ADD COLUMN phase_timings TEXT;
ALTER TABLE turns ADD COLUMN build_active INTEGER;

-- A replay from an older user_version can already have this index, just as it can already have the columns above.
CREATE INDEX IF NOT EXISTS idx_desktop_build_active_at
    ON desktop_tasks(finished_at, started_at) WHERE project IS NOT NULL;

PRAGMA user_version = 82;
