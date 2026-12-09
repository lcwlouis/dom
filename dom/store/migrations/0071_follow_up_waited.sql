-- When a decided follow-up last waited for a moment (quiet hours, a busy chat, the day's budget...): a blocked item
-- waits until it expires (cross-chat initiative §3.3), so lateness (§6, "came due while Dom was down") counts from
-- here, not from its due time. Null for an item never blocked.
ALTER TABLE mind ADD COLUMN waited_at TEXT;

PRAGMA user_version = 72;
