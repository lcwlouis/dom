-- Viewer uploads for plugin pages (plugins-as-builds spec §7): the files live in <home>/plugin-uploads/<plugin>/<chat>/
-- (never in backups); a row says whose chat, which viewer id, what kind and how big. They go with the plugin.
CREATE TABLE plugin_uploads (
    id TEXT PRIMARY KEY,
    plugin TEXT NOT NULL REFERENCES plugins(name) ON DELETE CASCADE,
    chat_id TEXT NOT NULL,
    viewer TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('png', 'jpeg', 'webp', 'pdf')),
    size INTEGER NOT NULL CHECK (size > 0),
    created_at TEXT NOT NULL
);

CREATE INDEX idx_plugin_uploads_chat ON plugin_uploads(plugin, chat_id, created_at);

PRAGMA user_version = 65;
