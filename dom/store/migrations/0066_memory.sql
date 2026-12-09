-- Layered memory (docs/superpowers/specs/2026-12-08-memory-redesign.md §2.2). Ids are never reused (AUTOINCREMENT), so a
-- forgotten fact's History can't attach to a new one and Undo can put a row back under its own id. Purely additive: new tables and two
-- defaulted columns, so the previous release still runs against a database that took this migration.
--
-- One row per page (the owner, a person, a group, a place, project, goal or topic). `default_visibility` is who may
-- see a fact on the page when the fact has no override of its own, always bounded by where the fact was said
-- (`dom.memory.visibility`).
CREATE TABLE memory_entities (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('owner', 'person', 'group', 'place', 'project', 'goal', 'topic')),
    entity_key TEXT NOT NULL,
    label TEXT NOT NULL,
    telegram_user_id INTEGER,
    telegram_chat_id TEXT,
    default_visibility TEXT NOT NULL
        CHECK (default_visibility IN ('owner_dm', 'source_chat', 'this_group', 'any')),
    merged_into_id INTEGER REFERENCES memory_entities(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (kind, entity_key)
);
CREATE INDEX idx_memory_entities_user ON memory_entities(telegram_user_id);
CREATE INDEX idx_memory_entities_chat ON memory_entities(telegram_chat_id);

-- One row per fact. Never Dom's own feelings, journal or interests (those live on his own page).
CREATE TABLE memory_facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    about_entity_id INTEGER NOT NULL REFERENCES memory_entities(id),
    text TEXT NOT NULL CHECK (length(text) BETWEEN 1 AND 1000),
    voice TEXT NOT NULL CHECK (voice IN ('said', 'inferred')),
    said_by_entity_id INTEGER REFERENCES memory_entities(id),
    source_chat_id TEXT,
    source_kind TEXT NOT NULL CHECK (source_kind IN ('chat', 'import', 'owner', 'migration')),
    kind TEXT NOT NULL DEFAULT 'fact' CHECK (kind IN ('fact', 'preference', 'plan', 'event')),
    status TEXT NOT NULL DEFAULT 'current' CHECK (status IN ('current', 'replaced', 'past', 'disputed')),
    layer TEXT NOT NULL CHECK (layer IN ('hot', 'warm', 'cold')),
    demote_policy TEXT NOT NULL DEFAULT 'auto' CHECK (demote_policy IN ('auto', 'ask', 'locked')),
    demote_ask_snoozed_until TEXT,
    visibility_override TEXT
        CHECK (visibility_override IS NULL OR visibility_override IN ('owner_dm', 'any')
               OR visibility_override GLOB 'chat:*'),
    confirmed_by_owner INTEGER NOT NULL DEFAULT 0 CHECK (confirmed_by_owner IN (0, 1)),
    valid_from TEXT,
    valid_until TEXT,
    event_date TEXT,
    superseded_by_fact_id INTEGER REFERENCES memory_facts(id) ON DELETE SET NULL,
    last_used_at TEXT,
    use_count INTEGER NOT NULL DEFAULT 0,
    content_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_memory_facts_layer ON memory_facts(layer, status);
CREATE INDEX idx_memory_facts_entity ON memory_facts(about_entity_id, status, layer);
CREATE INDEX idx_memory_facts_until ON memory_facts(status, valid_until);
CREATE INDEX idx_memory_facts_source ON memory_facts(source_chat_id);
CREATE INDEX idx_memory_facts_hash ON memory_facts(content_hash);

-- Word search over facts for turn-time recall. External content: the text lives once, in memory_facts.
CREATE VIRTUAL TABLE memory_facts_fts USING fts5(text, content='memory_facts', content_rowid='id');
CREATE TRIGGER memory_facts_fts_insert AFTER INSERT ON memory_facts BEGIN
    INSERT INTO memory_facts_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER memory_facts_fts_delete AFTER DELETE ON memory_facts BEGIN
    INSERT INTO memory_facts_fts(memory_facts_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
CREATE TRIGGER memory_facts_fts_update AFTER UPDATE OF text ON memory_facts BEGIN
    INSERT INTO memory_facts_fts(memory_facts_fts, rowid, text) VALUES ('delete', old.id, old.text);
    INSERT INTO memory_facts_fts(rowid, text) VALUES (new.id, new.text);
END;

-- What a fact rests on: messages (messages.id), an import batch, or a short label when neither exists.
CREATE TABLE memory_fact_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fact_id INTEGER NOT NULL REFERENCES memory_facts(id) ON DELETE CASCADE,
    message_id INTEGER,
    import_batch_id TEXT,
    excerpt TEXT NOT NULL DEFAULT '',
    noted_at TEXT NOT NULL
);
CREATE INDEX idx_memory_fact_sources_fact ON memory_fact_sources(fact_id);
CREATE INDEX idx_memory_fact_sources_message ON memory_fact_sources(message_id);

-- A fact lives on one page and is linked from others ("Linked from other pages").
CREATE TABLE memory_fact_links (
    fact_id INTEGER NOT NULL REFERENCES memory_facts(id) ON DELETE CASCADE,
    entity_id INTEGER NOT NULL REFERENCES memory_entities(id) ON DELETE CASCADE,
    PRIMARY KEY (fact_id, entity_id)
);
CREATE INDEX idx_memory_fact_links_entity ON memory_fact_links(entity_id);

-- The audit log: one unit per pass, import, upkeep run or owner action, one event per change inside it.
CREATE TABLE memory_change_units (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL
        CHECK (actor IN ('memory_pass', 'import', 'auto_demote', 'date_age', 'owner', 'doctor', 'migration', 'undo')),
    chat_id TEXT,
    label TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    undone_by_unit_id INTEGER REFERENCES memory_change_units(id),
    created_at TEXT NOT NULL
);
CREATE INDEX idx_memory_change_units_created ON memory_change_units(created_at);

-- `before_json` and `after_json` are the row as it stood before and after the change (NULL when there was none), so
-- Undo restores exactly. A Forget clears them, with the summary and reason, on every event of the forgotten fact.
CREATE TABLE memory_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    unit_id INTEGER NOT NULL REFERENCES memory_change_units(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    fact_id INTEGER,
    entity_id INTEGER,
    inbox_id INTEGER,
    op TEXT NOT NULL CHECK (op IN (
        'add', 'remove', 'correct', 'replace', 'merge', 'demote', 'promote', 'move_entity', 'confirm',
        'set_visibility', 'set_default_visibility', 'set_policy', 'age_out', 'dispute', 'resolve_dispute', 'forget',
        'inbox_create', 'inbox_resolve', 'link', 'unlink'
    )),
    summary TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    before_json TEXT,
    after_json TEXT,
    undone_by_unit_id INTEGER REFERENCES memory_change_units(id),
    created_at TEXT NOT NULL,
    UNIQUE (unit_id, seq)
);
CREATE INDEX idx_memory_events_fact ON memory_events(fact_id);
CREATE INDEX idx_memory_events_op ON memory_events(op, created_at);

-- Everything Dom could not place on his own, in one queue.
CREATE TABLE memory_inbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('disputed', 'unfiled', 'import_fact', 'demote_ask', 'journal_check')),
    state TEXT NOT NULL CHECK (state IN ('needs_owner', 'waiting', 'refused', 'resolved', 'dismissed')),
    import_batch_id TEXT,
    target_fact_id INTEGER REFERENCES memory_facts(id) ON DELETE SET NULL,
    candidate_entity_id INTEGER REFERENCES memory_entities(id) ON DELETE SET NULL,
    proposed_text TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    reason TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    retry_at TEXT,
    resolved_unit_id INTEGER REFERENCES memory_change_units(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_memory_inbox_state ON memory_inbox(state, kind);
CREATE INDEX idx_memory_inbox_target ON memory_inbox(target_fact_id);

-- Dom's own feelings about people and groups. Shown on his own page only; no person, owner or prompt fact query
-- reads this table (spec §2.2 invariant).
CREATE TABLE dom_reflections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    about_entity_id INTEGER REFERENCES memory_entities(id) ON DELETE SET NULL,
    text TEXT NOT NULL,
    journal_file TEXT NOT NULL DEFAULT '',
    journal_date TEXT NOT NULL DEFAULT '',
    removed INTEGER NOT NULL DEFAULT 0 CHECK (removed IN (0, 1)),
    created_at TEXT NOT NULL
);
CREATE INDEX idx_dom_reflections_entity ON dom_reflections(about_entity_id);

-- Forget's "also keep the message out of Dom's search": the message stays in the chat and in the table.
ALTER TABLE messages ADD COLUMN excluded_from_memory INTEGER NOT NULL DEFAULT 0
    CHECK (excluded_from_memory IN (0, 1));
-- The search index learns which structured fact a row is, and who wrote a message row ('user' or 'assistant').
ALTER TABLE knowledge_facts ADD COLUMN memory_fact_id INTEGER;
ALTER TABLE knowledge_facts ADD COLUMN sender_role TEXT NOT NULL DEFAULT '';
CREATE INDEX idx_knowledge_facts_memory_fact ON knowledge_facts(memory_fact_id);

PRAGMA user_version = 67;
