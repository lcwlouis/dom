-- Earlier casual reminders could be marked fired by a reply that never mentioned them.
ALTER TABLE reminders ADD COLUMN delivery_confirmed INTEGER NOT NULL DEFAULT 0;
UPDATE reminders SET delivery_confirmed = 1 WHERE fired_at IS NOT NULL AND importance != 'casual';
PRAGMA user_version = 52;
