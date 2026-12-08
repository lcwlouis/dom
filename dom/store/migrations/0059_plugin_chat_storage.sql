-- Plugin storage per chat (plugins-as-builds spec §7, decision 6): an offline storage plugin used in a friend's DM or
-- a group keeps 64 KB of JSON for that chat alone. The owner's DM and panels keep using plugin_storage.
CREATE TABLE plugin_chat_storage (
    name TEXT NOT NULL REFERENCES plugins(name) ON DELETE CASCADE,
    chat_id TEXT NOT NULL,
    value_json TEXT NOT NULL CHECK(json_valid(value_json) AND length(CAST(value_json AS BLOB)) <= 65536),
    PRIMARY KEY (name, chat_id)
);

PRAGMA user_version = 60;
