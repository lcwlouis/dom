-- Linked videos (watch_video): what was fetched about each video, keyed by the video alone; how many new videos each
-- chat has had fetched, for the daily limits; and which links each chat has really watched.
CREATE TABLE video_cache (url TEXT PRIMARY KEY, report_json TEXT NOT NULL, expires_at TEXT NOT NULL);
CREATE TABLE video_fetches (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, at TEXT NOT NULL);
CREATE INDEX idx_video_fetches_at ON video_fetches(at);
CREATE TABLE video_watched (chat_id TEXT NOT NULL, url TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY (chat_id, url));
PRAGMA user_version = 53;
