-- How a finished task says it went (done, partial or blocked), apart from its lifecycle status, and the steps a desktop
-- task added to its own budget without asking. Tasks that earlier versions marked partial in their error text keep that.
ALTER TABLE desktop_tasks ADD COLUMN outcome TEXT CHECK(outcome IN ('done', 'partial', 'blocked'));
ALTER TABLE desktop_tasks ADD COLUMN auto_extra_steps INTEGER NOT NULL DEFAULT 0;
ALTER TABLE self_tasks ADD COLUMN outcome TEXT CHECK(outcome IN ('done', 'partial', 'blocked'));
UPDATE desktop_tasks SET outcome = 'partial' WHERE status = 'done' AND error = 'Partial: it ran out of steps before it finished.';
UPDATE self_tasks SET outcome = 'partial' WHERE status = 'done' AND error IN (
    'Partial: it ran out of steps before it finished.', 'Partial: it stopped early because you were up.'
);

PRAGMA user_version = 55;
