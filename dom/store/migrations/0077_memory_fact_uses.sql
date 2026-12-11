-- When Dom used a fact: a recall that matched it well, a turn that talked about a fact he had loaded, or someone saying
-- it again. Nightly upkeep moves up the facts used often lately, counted here within its window: `use_count` never
-- forgets, so old uses (or a stream of one-word matches) could promote a fact nobody needs now. Rows older than the
-- window are pruned each night.
CREATE TABLE IF NOT EXISTS memory_fact_uses (
    fact_id INTEGER NOT NULL REFERENCES memory_facts(id) ON DELETE CASCADE,
    used_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_fact_uses ON memory_fact_uses(fact_id, used_at);

PRAGMA user_version = 78;
