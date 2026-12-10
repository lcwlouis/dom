-- The local time a repeating reminder was asked for, kept only while a clock gap (a spring-forward) has moved its due
-- time off it; NULL means due_at's own local time. Each occurrence is resolved from it, so one gap can't shift the rest.
ALTER TABLE reminders ADD COLUMN wall_time TEXT;

PRAGMA user_version = 76;
