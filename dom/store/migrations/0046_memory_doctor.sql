-- The memory doctor (dom/memory_doctor.py). `doctor_findings` holds each problem it found once, by a key from its kind
-- and the exact line, so a fix the owner rejected is never proposed again: a note edit filed as a proposal
-- (`proposal_id`), or, for two lines that disagree, a question to the owner in the DM (`message_id`, `asked_at`).
-- `doctor_verdicts` keeps Jev's answers by the text it judged, so a later run pays only for lines it hasn't seen.
-- New tables only: every existing row stays as it is.
CREATE TABLE IF NOT EXISTS doctor_findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    file TEXT NOT NULL,
    line TEXT NOT NULL,
    other_file TEXT,
    other_line TEXT,
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    proposal_id INTEGER,
    message_id INTEGER,
    created_at TEXT NOT NULL,
    asked_at TEXT,
    settled_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_doctor_findings_status ON doctor_findings(status);
CREATE TABLE IF NOT EXISTS doctor_verdicts (
    key TEXT PRIMARY KEY,
    verdict TEXT NOT NULL,
    at TEXT NOT NULL
);
PRAGMA user_version = 47;
