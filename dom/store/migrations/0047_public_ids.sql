-- Opaque public ids (dom/public_id.py). Everything that leaves Dom as a handle (a Telegram button, a link, an API id, a
-- model argument, a folder name) names a row by `public_id`: a kind letter and 15 random hex characters. The integer
-- key stays the internal key, so no join or foreign key changes. Additive only: one column, one unique index and one
-- trigger per table, and every existing row is backfilled.
--
-- `id_cutover` holds each table's largest id at this migration: a plain integer in an old button or link is honoured
-- only up to it, so a number this code never issued (after a restore from a backup, or on another home) is refused.
--
-- The trigger gives every row inserted without a public id one, so an insert from older code (a rollback to v0.9.1)
-- leaves no row without a handle.
--
-- `self_tasks` is the one table whose key is a plain INTEGER PRIMARY KEY (the others are AUTOINCREMENT), so SQLite
-- reuses a number there once every row from it up has been deleted. A second trigger lowers its cutover below such a
-- reused number: the old button that carried it named a task that is gone, and must never reach its newcomer. Nothing
-- still there is lost (every row from it up was deleted).

ALTER TABLE proposals ADD COLUMN public_id TEXT;
ALTER TABLE desktop_tasks ADD COLUMN public_id TEXT;
ALTER TABLE self_tasks ADD COLUMN public_id TEXT;
ALTER TABLE reminders ADD COLUMN public_id TEXT;
ALTER TABLE goals ADD COLUMN public_id TEXT;
ALTER TABLE noticings ADD COLUMN public_id TEXT;
ALTER TABLE secret_requests ADD COLUMN public_id TEXT;

UPDATE proposals SET public_id = 'p' || substr(lower(hex(randomblob(8))), 1, 15) WHERE public_id IS NULL;
UPDATE desktop_tasks SET public_id = 'd' || substr(lower(hex(randomblob(8))), 1, 15) WHERE public_id IS NULL;
UPDATE self_tasks SET public_id = 's' || substr(lower(hex(randomblob(8))), 1, 15) WHERE public_id IS NULL;
UPDATE reminders SET public_id = 'r' || substr(lower(hex(randomblob(8))), 1, 15) WHERE public_id IS NULL;
UPDATE goals SET public_id = 'g' || substr(lower(hex(randomblob(8))), 1, 15) WHERE public_id IS NULL;
UPDATE noticings SET public_id = 'n' || substr(lower(hex(randomblob(8))), 1, 15) WHERE public_id IS NULL;
UPDATE secret_requests SET public_id = 'k' || substr(lower(hex(randomblob(8))), 1, 15) WHERE public_id IS NULL;

CREATE UNIQUE INDEX idx_proposals_public_id ON proposals (public_id);
CREATE UNIQUE INDEX idx_desktop_tasks_public_id ON desktop_tasks (public_id);
CREATE UNIQUE INDEX idx_self_tasks_public_id ON self_tasks (public_id);
CREATE UNIQUE INDEX idx_reminders_public_id ON reminders (public_id);
CREATE UNIQUE INDEX idx_goals_public_id ON goals (public_id);
CREATE UNIQUE INDEX idx_noticings_public_id ON noticings (public_id);
CREATE UNIQUE INDEX idx_secret_requests_public_id ON secret_requests (public_id);

CREATE TABLE id_cutover (tbl TEXT PRIMARY KEY, max_id INTEGER NOT NULL);
INSERT INTO id_cutover (tbl, max_id) SELECT 'proposals', COALESCE(MAX(id), 0) FROM proposals;
INSERT INTO id_cutover (tbl, max_id) SELECT 'desktop_tasks', COALESCE(MAX(id), 0) FROM desktop_tasks;
INSERT INTO id_cutover (tbl, max_id) SELECT 'self_tasks', COALESCE(MAX(id), 0) FROM self_tasks;
INSERT INTO id_cutover (tbl, max_id) SELECT 'reminders', COALESCE(MAX(id), 0) FROM reminders;
INSERT INTO id_cutover (tbl, max_id) SELECT 'goals', COALESCE(MAX(id), 0) FROM goals;
INSERT INTO id_cutover (tbl, max_id) SELECT 'noticings', COALESCE(MAX(id), 0) FROM noticings;
INSERT INTO id_cutover (tbl, max_id) SELECT 'secret_requests', COALESCE(MAX(id), 0) FROM secret_requests;

CREATE TRIGGER trg_proposals_public_id AFTER INSERT ON proposals WHEN NEW.public_id IS NULL
BEGIN
    UPDATE proposals SET public_id = 'p' || substr(lower(hex(randomblob(8))), 1, 15) WHERE id = NEW.id;
END;

CREATE TRIGGER trg_desktop_tasks_public_id AFTER INSERT ON desktop_tasks WHEN NEW.public_id IS NULL
BEGIN
    UPDATE desktop_tasks SET public_id = 'd' || substr(lower(hex(randomblob(8))), 1, 15) WHERE id = NEW.id;
END;

CREATE TRIGGER trg_self_tasks_public_id AFTER INSERT ON self_tasks WHEN NEW.public_id IS NULL
BEGIN
    UPDATE self_tasks SET public_id = 's' || substr(lower(hex(randomblob(8))), 1, 15) WHERE id = NEW.id;
END;

CREATE TRIGGER trg_reminders_public_id AFTER INSERT ON reminders WHEN NEW.public_id IS NULL
BEGIN
    UPDATE reminders SET public_id = 'r' || substr(lower(hex(randomblob(8))), 1, 15) WHERE id = NEW.id;
END;

CREATE TRIGGER trg_goals_public_id AFTER INSERT ON goals WHEN NEW.public_id IS NULL
BEGIN
    UPDATE goals SET public_id = 'g' || substr(lower(hex(randomblob(8))), 1, 15) WHERE id = NEW.id;
END;

CREATE TRIGGER trg_noticings_public_id AFTER INSERT ON noticings WHEN NEW.public_id IS NULL
BEGIN
    UPDATE noticings SET public_id = 'n' || substr(lower(hex(randomblob(8))), 1, 15) WHERE id = NEW.id;
END;

CREATE TRIGGER trg_secret_requests_public_id AFTER INSERT ON secret_requests WHEN NEW.public_id IS NULL
BEGIN
    UPDATE secret_requests SET public_id = 'k' || substr(lower(hex(randomblob(8))), 1, 15) WHERE id = NEW.id;
END;

PRAGMA user_version = 48;

CREATE TRIGGER trg_self_tasks_reused_key AFTER INSERT ON self_tasks
WHEN NEW.id <= (SELECT max_id FROM id_cutover WHERE tbl = 'self_tasks')
BEGIN
    UPDATE id_cutover SET max_id = NEW.id - 1 WHERE tbl = 'self_tasks';
END;

