-- A call to a model with no known price stores a conservative estimate in `cost_usd` (the dearest known rate), and this
-- flag says so, so the dashboard can tell a guess from a price. Additive only: every row keeps its cost, `settled` and
-- `turn_id`, and gets 0 (a real cost), and a build from before this still reads the table.
ALTER TABLE usage ADD COLUMN cost_estimated INTEGER NOT NULL DEFAULT 0;

PRAGMA user_version = 43;
