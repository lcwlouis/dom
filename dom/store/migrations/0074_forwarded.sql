-- Whether a stored message was forwarded (or came through an inline bot, or quotes another chat): not its sender's own
-- words, so never passed on as their news (dom.pass_on). Rows from before this read as not forwarded.
ALTER TABLE messages ADD COLUMN forwarded INTEGER NOT NULL DEFAULT 0;

PRAGMA user_version = 75;
