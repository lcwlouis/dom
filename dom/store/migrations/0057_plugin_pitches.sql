-- Plugin pitches (plugins-as-builds spec §6): a pitch is a noticing of kind 'plugin'. Its card's "Build it" starts a
-- plugin build ('plugin_build'); "Not that" declines it ('declined'); a pitch made while pitches run in shadow is
-- kept as 'shadow' and never sent. SQLite can't widen a CHECK in place, so the table is rebuilt with its ids, public
-- ids, indexes, trigger and AUTOINCREMENT counter.
ALTER TABLE noticings RENAME TO noticings_before_plugin_pitches;
CREATE TABLE noticings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('deadline', 'help', 'followup', 'idea', 'plugin')),
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    action_kind TEXT NOT NULL DEFAULT 'chat'
        CHECK(action_kind IN ('chat', 'reminder', 'self_work', 'cross_chat', 'brief', 'plugin_build')),
    action_payload_json TEXT NOT NULL DEFAULT '{}',
    source_kind TEXT NOT NULL CHECK(source_kind IN ('owner_dm', 'group_paraphrase', 'memory', 'self_work', 'goal')),
    source_chat_id TEXT,
    source_msg_id INTEGER,
    source_label TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending', 'accepted', 'dismissed', 'declined', 'shadow')),
    outcome TEXT NOT NULL DEFAULT '',
    sent_as_opener_at TEXT,
    opener_msg_id INTEGER,
    created_at TEXT NOT NULL,
    decided_at TEXT,
    public_id TEXT
);
INSERT INTO noticings (
    id, day, kind, title, body, action_kind, action_payload_json, source_kind, source_chat_id, source_msg_id,
    source_label, status, outcome, sent_as_opener_at, opener_msg_id, created_at, decided_at, public_id
)
SELECT
    id, day, kind, title, body, action_kind, action_payload_json, source_kind, source_chat_id, source_msg_id,
    source_label, status, outcome, sent_as_opener_at, opener_msg_id, created_at, decided_at, public_id
FROM noticings_before_plugin_pitches;
-- Keep the counter past a deleted last row, so a deleted noticing's id is never given again.
INSERT INTO sqlite_sequence (name, seq)
SELECT 'noticings', 0 WHERE NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name = 'noticings');
UPDATE sqlite_sequence SET seq = MAX(seq, COALESCE(
    (SELECT seq FROM sqlite_sequence WHERE name = 'noticings_before_plugin_pitches'), 0
)) WHERE name = 'noticings';
DROP TABLE noticings_before_plugin_pitches;
CREATE INDEX idx_noticings_status ON noticings(status, id DESC);
CREATE INDEX idx_noticings_day ON noticings(day, id DESC);
CREATE INDEX idx_noticings_opener ON noticings(sent_as_opener_at);
CREATE INDEX idx_noticings_kind ON noticings(kind, created_at);
CREATE UNIQUE INDEX idx_noticings_public_id ON noticings (public_id);
CREATE TRIGGER trg_noticings_public_id AFTER INSERT ON noticings WHEN NEW.public_id IS NULL
BEGIN
    UPDATE noticings SET public_id = 'n' || substr(lower(hex(randomblob(8))), 1, 15) WHERE id = NEW.id;
END;

PRAGMA user_version = 58;
