-- Build nights (docs/superpowers/specs/2026-12-coding-agency.md §5 and §8 item 3): a night's one self-directed task may
-- be a build on one of Dom's own projects. `build_json` is what the plan asked to build (dom.projects.own_build_spec);
-- `build_task_id` is the desktop_tasks row the build ran as, on the self-work container, which holds its snapshot,
-- receipt and end like every other build. Purely additive: the previous release runs on this schema and ignores both.
-- Numbered 0069 (version 70) by the main thread; 0067 and 0068 are kept for the tracks before it.
ALTER TABLE self_tasks ADD COLUMN build_json TEXT;
ALTER TABLE self_tasks ADD COLUMN build_task_id INTEGER REFERENCES desktop_tasks(id) ON DELETE SET NULL;

PRAGMA user_version = 70;
