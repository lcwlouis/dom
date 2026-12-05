-- Allow a desktop task that waits for the owner's Approve as a proposal. Older releases read these rows
-- fine. Keep every proposal id (including deleted ids in the sequence), public id and foreign-key reference.
CREATE TABLE proposals_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK(kind IN ('soul_edit', 'memory_fact', 'skill', 'plugin', 'lan_address', 'memory_edit',
                                      'cross_chat', 'activity_draft', 'activity_level', 'reminder', 'desktop_task')),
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

PRAGMA user_version = 53;
