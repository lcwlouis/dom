-- job_runs is the schedule's journal. Legacy in-flight rows have no dispatch or delivery receipts.
CREATE TABLE job_runs_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER REFERENCES jobs(id) ON DELETE CASCADE,
    slot TEXT NOT NULL,                     -- local date 'YYYY-MM-DD', or 'preview:<iso>'
    state TEXT NOT NULL CHECK(state IN ('generating', 'deferred', 'delivering', 'sent', 'nothing', 'held',
                                        'failed', 'uncertain', 'blocked', 'missed', 'off', 'preview')),
    attempts INTEGER NOT NULL DEFAULT 0,
    deferrals INTEGER NOT NULL DEFAULT 0,
    claim_seq INTEGER NOT NULL DEFAULT 0,
    retry_at TEXT,
    detail TEXT NOT NULL DEFAULT '',        -- one line: why
    output TEXT,                            -- sent, held or preview text
    draft_json TEXT,                        -- vetted bubble texts waiting for deferred delivery
    turn_id INTEGER,
    cost_usd REAL NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    job_revision TEXT,
    job_title TEXT,
    owner_id INTEGER,
    due_at TEXT,
    work_started INTEGER NOT NULL DEFAULT 0,
    recovered INTEGER NOT NULL DEFAULT 0,
    delivery_expected INTEGER,
    delivery_ids TEXT NOT NULL DEFAULT '[]',
    -- A pending card can be previewed before a scheduled job exists.
    CHECK (job_id IS NOT NULL OR slot LIKE 'preview:%'),
    UNIQUE (job_id, slot)
);
INSERT INTO job_runs_new (
    id, job_id, slot, state, attempts, deferrals, claim_seq, retry_at, detail, output, draft_json, turn_id,
    cost_usd, started_at, finished_at, work_started
)
SELECT id, job_id, slot,
       CASE WHEN state = 'deferred' AND detail = 'interrupted before delivery' THEN 'generating' ELSE state END,
       attempts, deferrals, claim_seq, retry_at, detail, output,
       CASE WHEN state = 'generating' OR detail = 'interrupted before delivery' THEN NULL ELSE draft_json END,
       turn_id, cost_usd, started_at, finished_at, state = 'generating' OR detail = 'interrupted before delivery'
FROM job_runs;
-- A legacy deferral has no dispatch checkpoint. Missing usage or a zero balance cannot
-- prove that work never started. Without a draft, route it through interrupted-work
-- recovery, even when a retry was due. A vetted draft can still resume delivery.
UPDATE job_runs_new SET state = 'generating', work_started = 1, retry_at = NULL
WHERE state = 'deferred' AND draft_json IS NULL;
-- Usage and held-notice records keep their run ids even after a job run is deleted.
UPDATE sqlite_sequence SET seq = MAX(seq, COALESCE((SELECT seq FROM sqlite_sequence WHERE name = 'job_runs'), 0))
WHERE name = 'job_runs_new';
INSERT INTO sqlite_sequence (name, seq)
SELECT 'job_runs_new', seq FROM sqlite_sequence WHERE name = 'job_runs'
AND NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name = 'job_runs_new');
DROP TABLE job_runs;
ALTER TABLE job_runs_new RENAME TO job_runs;
CREATE INDEX idx_job_runs_started ON job_runs (started_at);
PRAGMA user_version = 83;
