-- Plugin pages shared into a chat (plugins-as-builds spec §7): the share a Mini App link carries. The link gives no
-- rights of its own: each open is checked against this row, the viewer's Telegram sign-in and the chat.
CREATE TABLE plugin_shares (
    id TEXT PRIMARY KEY,                -- random, 128 bits, URL-safe: the Mini App's start parameter
    plugin TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    scope TEXT NOT NULL CHECK (scope IN ('owner_dm', 'friend_dm', 'group')),
    posted_by TEXT NOT NULL,           -- who asked for it: the owner, or Dom in his own turn
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    chat_instance TEXT                 -- pinned on the first open: a link forwarded elsewhere opens nothing
);

CREATE INDEX idx_plugin_shares_chat ON plugin_shares(chat_id, expires_at);
CREATE INDEX idx_plugin_shares_plugin ON plugin_shares(plugin);

PRAGMA user_version = 59;
