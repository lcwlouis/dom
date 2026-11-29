-- Protected Active Context (docs/superpowers/specs/2026-11-29-protected-active-context.md, section 8).
-- Every table starts empty and every new column defaults to 0: no PAC code ran before this, so nothing needs a
-- backfill. The tables hold entry ids, approved predicates, codes, times and message ids, never the owner's text.

-- Waiting for you admits the two activity-sharing card kinds; every existing proposal is kept as it is.
CREATE TABLE proposals_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK(kind IN ('soul_edit', 'memory_fact', 'skill', 'plugin', 'lan_address', 'memory_edit',
                                      'cross_chat', 'activity_draft', 'activity_level')),
    title TEXT NOT NULL,
    body_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'approved', 'rejected', 'expired')),
    created_at TEXT NOT NULL,
    decided_at TEXT,
    source TEXT NOT NULL
);
INSERT INTO proposals_new SELECT id, kind, title, body_json, status, created_at, decided_at, source FROM proposals;
DROP TABLE proposals;
ALTER TABLE proposals_new RENAME TO proposals;

-- The activity list: approved sentences in families (a general entry heads each family).
CREATE TABLE pac_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    family TEXT NOT NULL,
    level TEXT NOT NULL,                        -- 'general' (heads its family) | 'specific'
    parent_id INTEGER REFERENCES pac_entries(id),
    predicate TEXT NOT NULL,                    -- 'is at a concert', passed V1-V9
    slot TEXT,                                  -- 'part' | 'until' | NULL
    lifetime_minutes INTEGER,                   -- general entries only
    status TEXT NOT NULL,                       -- 'active' | 'pending' | 'rejected' | 'expired' | 'archived'
    origin TEXT NOT NULL,                       -- 'seed' | 'drafted' | 'owner'
    merged_into INTEGER REFERENCES pac_entries(id),
    source_msg_ids TEXT,                        -- JSON message ids, pending drafts only; cleared on decision
    proposal_id INTEGER,                        -- its Waiting for you card, while pending
    uses INTEGER NOT NULL DEFAULT 0, last_used_at TEXT,
    rev INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, decided_at TEXT
);
CREATE INDEX pac_entries_family ON pac_entries(family, status);

-- What each chat may hear: family rows choose general or nothing, entry rows specific or general.
CREATE TABLE pac_levels (
    subject    TEXT NOT NULL,                   -- 'f:<family>' | 'e:<entry id>'
    audience   TEXT NOT NULL,                   -- 'groups' | 'friends' | 'chat:<id>'
    level      TEXT NOT NULL,
    origin     TEXT NOT NULL,                   -- 'setup' | 'correction' | 'tap' | 'card' | 'dashboard'
    event_id   INTEGER,
    changed_at TEXT NOT NULL,
    PRIMARY KEY (subject, audience)
);

-- Learning: local dates only.
CREATE TABLE pac_evidence (
    entry_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
    days TEXT NOT NULL DEFAULT '[]',
    proposal_id INTEGER,
    PRIMARY KEY (entry_id, chat_id)
);

-- Not now and retirement; survives chat-off and Allow.
CREATE TABLE pac_card_state (
    entry_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
    snoozed_until TEXT, not_nows INTEGER NOT NULL DEFAULT 0, retired INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (entry_id, chat_id)
);

CREATE TABLE pac_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    epoch INTEGER NOT NULL DEFAULT 0,
    paused INTEGER NOT NULL DEFAULT 0, degraded INTEGER NOT NULL DEFAULT 0, canary_at TEXT,
    degraded_reason TEXT,                       -- 'canary' | 'screen'
    screen_misses INTEGER NOT NULL DEFAULT 0,
    notices_json TEXT NOT NULL DEFAULT '{}'
);
INSERT INTO pac_state (id) VALUES (1);

-- Typed lines; a cleared slot is a tombstone for 10 minutes.
CREATE TABLE pac_slots (
    slot TEXT NOT NULL, target TEXT NOT NULL,   -- 'everywhere' | 'groups' | 'friends' | 'chat:<id>'
    value_json TEXT, until TEXT,
    seq INTEGER NOT NULL, event_id INTEGER, changed_at TEXT NOT NULL,
    PRIMARY KEY (slot, target)
);

-- The current activity; at most one row.
CREATE TABLE pac_pick (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    entry_id INTEGER REFERENCES pac_entries(id), cover TEXT,
    until TEXT,                                 -- NULL only on a cleared tombstone
    source_msg_ids TEXT NOT NULL,
    seq INTEGER NOT NULL, event_id INTEGER, changed_at TEXT NOT NULL
);

-- What each turned-on chat sees.
CREATE TABLE pac_views (
    chat_id INTEGER PRIMARY KEY,
    shown_json TEXT NOT NULL DEFAULT '{}', shown_at TEXT,
    pending_json TEXT
);

-- Codes and ids only.
CREATE TABLE pac_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, action TEXT NOT NULL,
    stage TEXT, target TEXT, entry_id INTEGER, source_msg INTEGER, prior_json TEXT
);
CREATE INDEX pac_events_at ON pac_events(at);

-- The Carried history: one row per status line; owner-only.
CREATE TABLE pac_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    position TEXT NOT NULL,                     -- 'activity' | 'availability'
    entry_id INTEGER,                           -- no foreign key: the record outlives a deleted entry
    specific TEXT,
    general TEXT,
    slot TEXT,
    cover TEXT,                                 -- 'tired' | 'lot_on'
    state_json TEXT,                            -- availability: {"state": "away", "t": "..."}
    source_msg INTEGER,                         -- the owner-DM messages.id behind it: a link, never text
    event_id INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    ended TEXT                                  -- 'expired' | 'replaced' | 'done' | 'stopped' | 'withdrawn'
);

-- Which chat heard which rendering, from and until.
CREATE TABLE pac_heard (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    history_id INTEGER NOT NULL REFERENCES pac_history(id),
    chat_id INTEGER NOT NULL,
    rendering TEXT NOT NULL,                    -- 'specific' | 'general' | 'cover' | 'typed'
    from_at TEXT NOT NULL,
    until_at TEXT,
    ended TEXT,
    withdrawn_how TEXT,                         -- 'undo' | 'too_much' | 'less' | 'wrong' | 'clear' | 'pause' | 'chat_off' | 'withdraw'
    withdrawn_via TEXT,                         -- 'note' | 'words' | 'dashboard' | 'asked'
    event_id INTEGER
);
CREATE INDEX pac_heard_chat ON pac_heard(chat_id, from_at);
CREATE INDEX pac_heard_history ON pac_heard(history_id);

-- Which heard rows each recipient reply was composed under.
CREATE TABLE pac_reply_heard (
    message_id INTEGER NOT NULL,
    heard_id INTEGER NOT NULL,
    PRIMARY KEY (message_id, heard_id)
);
CREATE INDEX pac_reply_heard_heard ON pac_reply_heard(heard_id);

ALTER TABLE chats ADD COLUMN pac_on INTEGER NOT NULL DEFAULT 0;
ALTER TABLE chats ADD COLUMN pac_on_at TEXT;
ALTER TABLE chats ADD COLUMN pac_members INTEGER;
ALTER TABLE messages ADD COLUMN authored INTEGER NOT NULL DEFAULT 0;
ALTER TABLE messages ADD COLUMN pac_seen INTEGER NOT NULL DEFAULT 0;  -- 0, 1 heard, 2 withdrawn
PRAGMA user_version = 46;
