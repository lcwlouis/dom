-- Only the owner tool loop opens a window. Subscription, guest and self-directed runs never do.
ALTER TABLE desktop_tasks ADD COLUMN revision_open INTEGER NOT NULL DEFAULT 0;
ALTER TABLE desktop_tasks ADD COLUMN revision_version INTEGER NOT NULL DEFAULT 0;
ALTER TABLE desktop_tasks ADD COLUMN revisions_json TEXT NOT NULL DEFAULT '[]';
PRAGMA user_version = 84;
