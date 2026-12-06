-- Add job usage while preserving every existing cost, usage id and turn link.
ALTER TABLE usage RENAME TO usage_before_jobs;
CREATE TABLE usage (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN (
        'chat', 'triage', 'media', 'memory', 'search', 'reflection', 'guard', 'desktop', 'escalation',
        'studio_voice', 'studio_image', 'studio_video', 'embedding', 'assistant', 'news', 'subscription', 'job'
    )),
    model TEXT NOT NULL,
    endpoint_host TEXT NOT NULL,
    chat_id INTEGER,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost_usd REAL NOT NULL,
    fallback INTEGER NOT NULL CHECK(fallback IN (0, 1)),
    settled INTEGER NOT NULL DEFAULT 0,
    turn_id INTEGER,
    cost_estimated INTEGER NOT NULL DEFAULT 0,
    job_run_id INTEGER
);
INSERT INTO usage (id, at, kind, model, endpoint_host, chat_id, input_tokens, output_tokens, cost_usd, fallback, settled, turn_id, cost_estimated)
    SELECT id, at, kind, model, endpoint_host, chat_id, input_tokens, output_tokens, cost_usd, fallback, settled, turn_id, cost_estimated
    FROM usage_before_jobs;
DROP TABLE usage_before_jobs;
CREATE INDEX idx_usage_at ON usage(at);
CREATE INDEX idx_usage_turn ON usage(turn_id);

-- Keep job spend until the cost ledger ages out, even if the owner deletes the job or its preview.
CREATE INDEX idx_usage_job_day ON usage(at) WHERE job_run_id IS NOT NULL;
CREATE INDEX idx_usage_job_run ON usage(job_run_id) WHERE job_run_id IS NOT NULL;

-- Keep every proposal id (including deleted ids in the sequence), public id and foreign-key reference.
CREATE TABLE proposals_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK(kind IN ('soul_edit', 'memory_fact', 'skill', 'plugin', 'lan_address', 'memory_edit',
                                      'cross_chat', 'activity_draft', 'activity_level', 'reminder', 'desktop_task',
                                      'job')),
    title TEXT NOT NULL,
    body_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'approved', 'rejected', 'expired')),
    created_at TEXT NOT NULL,
    decided_at TEXT,
    source TEXT NOT NULL,
    public_id TEXT
);
INSERT INTO proposals_new SELECT id, kind, title, body_json, status, created_at, decided_at, source, public_id FROM proposals;
DELETE FROM sqlite_sequence WHERE name = 'proposals_new';
INSERT INTO sqlite_sequence (name, seq) SELECT 'proposals_new', seq FROM sqlite_sequence WHERE name = 'proposals';
DROP TABLE proposals;
ALTER TABLE proposals_new RENAME TO proposals;
CREATE UNIQUE INDEX idx_proposals_public_id ON proposals (public_id);
CREATE TRIGGER trg_proposals_public_id AFTER INSERT ON proposals WHEN NEW.public_id IS NULL
BEGIN
    UPDATE proposals SET public_id = 'p' || substr(lower(hex(randomblob(8))), 1, 15) WHERE id = NEW.id;
END;

CREATE TABLE jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    public_id TEXT,
    title TEXT NOT NULL,
    instruction TEXT NOT NULL,
    queries_json TEXT NOT NULL DEFAULT '[]',
    days INTEGER NOT NULL CHECK(days BETWEEN 1 AND 127),
    at TEXT NOT NULL,                       -- HH:MM local
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'paused')),
    paused_reason TEXT NOT NULL DEFAULT '' CHECK(paused_reason IN ('', 'owner', 'failures', 'setup')),
    failures INTEGER NOT NULL DEFAULT 0,    -- consecutive failed slots
    notified_at TEXT,                       -- the current run of failures was told to the owner
    source TEXT NOT NULL,                   -- 'dm' | 'dashboard' | 'import:<source>'
    proposal_id INTEGER REFERENCES proposals(id) ON DELETE SET NULL,
    active_since TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX idx_jobs_public_id ON jobs (public_id);
CREATE TRIGGER trg_jobs_public_id AFTER INSERT ON jobs WHEN NEW.public_id IS NULL
BEGIN UPDATE jobs SET public_id = 'j' || substr(lower(hex(randomblob(8))), 1, 15) WHERE id = NEW.id; END;
CREATE TABLE job_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER REFERENCES jobs(id) ON DELETE CASCADE,
    slot TEXT NOT NULL,                     -- local date 'YYYY-MM-DD', or 'preview:<iso>'
    state TEXT NOT NULL CHECK(state IN ('generating', 'deferred', 'delivering', 'sent', 'nothing', 'held',
                                        'failed', 'blocked', 'missed', 'off', 'preview')),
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
    -- A pending card can be previewed before a scheduled job exists.
    CHECK (job_id IS NOT NULL OR slot LIKE 'preview:%'),
    UNIQUE (job_id, slot)
);
CREATE INDEX idx_job_runs_started ON job_runs (started_at);
PRAGMA user_version = 56;
