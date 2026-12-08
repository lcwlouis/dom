-- Teaching and switches (cross-chat initiative §5.4, PR 1e). A rule is what the owner told Dom about carrying things
-- between chats: its scope (everything, one chat, one person, or chat A to chat B), what it is about (pings are `ask`,
-- or every kind when NULL), and its effect. One without a description is a switch, enforced in code; one with a
-- description is a lesson, given to Jev. A revoked rule stays for the log. `may_pass_on` is the chat's own switch:
-- off, what is said there is not carried anywhere in Dom's words. An older build ignores all of it.
CREATE TABLE mind_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT CHECK (kind IS NULL OR kind IN ('ask', 'follow_up', 'news')),
    scope TEXT NOT NULL CHECK (scope IN ('all', 'chat', 'person', 'pair')),
    chat_id INTEGER,
    person_id INTEGER,
    target_chat_id INTEGER,
    effect TEXT NOT NULL CHECK (effect IN ('never', 'ask', 'free')),
    description TEXT NOT NULL DEFAULT '' CHECK (length(description) <= 300),
    source TEXT NOT NULL DEFAULT 'words' CHECK (source IN ('words', 'button', 'dashboard')),
    created_at TEXT NOT NULL,
    revoked_at TEXT,
    CHECK (
        (scope = 'all' AND chat_id IS NULL AND person_id IS NULL AND target_chat_id IS NULL)
        OR (scope = 'chat' AND chat_id IS NOT NULL AND person_id IS NULL AND target_chat_id IS NULL)
        OR (scope = 'person' AND person_id IS NOT NULL AND chat_id IS NULL AND target_chat_id IS NULL)
        OR (scope = 'pair' AND chat_id IS NOT NULL AND target_chat_id IS NOT NULL AND person_id IS NULL)
    )
);
CREATE INDEX idx_mind_rules_live ON mind_rules(revoked_at);
ALTER TABLE chats ADD COLUMN may_pass_on INTEGER NOT NULL DEFAULT 1 CHECK (may_pass_on IN (0, 1));

PRAGMA user_version = 61;
