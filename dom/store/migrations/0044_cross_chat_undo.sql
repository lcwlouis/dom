-- A message Dom drafted in the owner's DM goes out by itself after a short undo window. `send_after` is when it may go
-- (NULL for every other row; until the preview is shown it only holds the window's length, filing time plus window), `preview_msg_id` is the owner's DM preview with its Cancel button until that is settled.
ALTER TABLE cross_chat ADD COLUMN send_after TEXT;
ALTER TABLE cross_chat ADD COLUMN preview_msg_id INTEGER;
PRAGMA user_version = 45;
