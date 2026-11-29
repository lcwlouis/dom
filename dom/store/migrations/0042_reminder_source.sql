-- Where a reminder came from ("import:<service>" for one the import organizer made from an approved fact, empty for
-- the rest), so the same reminder at the same time from the same source is never created twice.
ALTER TABLE reminders ADD COLUMN source TEXT NOT NULL DEFAULT '';
PRAGMA user_version = 43;
