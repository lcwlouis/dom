-- Owner slash commands and their replies recorded in the transcript without entering the LLM window or unread count.
ALTER TABLE messages ADD COLUMN is_command INTEGER NOT NULL DEFAULT 0;
PRAGMA user_version = 51;
