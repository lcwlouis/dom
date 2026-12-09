-- Allowances (docs/superpowers/specs/2026-12-08-stage5-safety.md §4.3): a lasting "yes" narrower than a whole kind of
-- action, as (kind, subject, target). `calendar_invite` allows invites to one address (subject ''), `plugin_secret`
-- lets one plugin use one saved secret by name, `site_secret` lets one secret be typed on one site. Only the owner
-- makes one, from a card or the dashboard; `made_via` records which. Rows are read and written by dom/allowances.py.
-- Purely additive: the previous release runs on this schema and ignores the table.
CREATE TABLE allowances (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('calendar_invite', 'plugin_secret', 'site_secret')),
    subject TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL CHECK (target <> ''),
    made_via TEXT NOT NULL CHECK (made_via IN ('card', 'dashboard', 'approval')),
    created_at TEXT NOT NULL,
    UNIQUE (kind, subject, target)
);

PRAGMA user_version = 70;
