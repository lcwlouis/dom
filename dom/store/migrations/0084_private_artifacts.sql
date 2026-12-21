-- Only owner DMs. The owner is also the source chat. See docs/concepts/artifacts.md.
CREATE TABLE IF NOT EXISTS artifacts (
    owner_id INTEGER NOT NULL,
    id TEXT NOT NULL,
    thread_id INTEGER,
    message_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('markdown','code')),
    language TEXT,
    current_version INTEGER NOT NULL,
    PRIMARY KEY (owner_id, id)
);

CREATE TABLE IF NOT EXISTS artifact_versions (
    owner_id INTEGER NOT NULL,
    id TEXT NOT NULL,
    version INTEGER NOT NULL,
    parent INTEGER,
    author TEXT NOT NULL CHECK(author IN ('owner','dom')),
    created_at TEXT NOT NULL,
    body TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    digest TEXT NOT NULL,
    operation_hash TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    PRIMARY KEY (owner_id, id, version),
    UNIQUE (owner_id, operation_hash),
    FOREIGN KEY (owner_id, id) REFERENCES artifacts ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS artifact_quota ON artifact_versions(owner_id, size_bytes);

-- Only a create can resurrect a deleted document. Keep no title, body, id or request hash.
CREATE TABLE IF NOT EXISTS artifact_deleted_creates (
    owner_id INTEGER NOT NULL,
    operation_hash TEXT NOT NULL,
    PRIMARY KEY (owner_id, operation_hash)
);

-- A NULL message_id is a send attempt without a confirmed Telegram receipt.
CREATE TABLE IF NOT EXISTS artifact_cards (
    owner_id INTEGER NOT NULL,
    id TEXT NOT NULL,
    version INTEGER NOT NULL,
    message_id INTEGER,
    PRIMARY KEY (owner_id, id, version),
    UNIQUE (owner_id, message_id),
    FOREIGN KEY (owner_id, id, version) REFERENCES artifact_versions ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS artifact_selections (
    owner_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    id TEXT NOT NULL,
    version INTEGER NOT NULL,
    PRIMARY KEY (owner_id, message_id),
    FOREIGN KEY (owner_id, id, version) REFERENCES artifact_versions ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS artifact_selection_target ON artifact_selections(owner_id, id, version);

PRAGMA user_version = 85;
