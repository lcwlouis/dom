-- Builds (coding-agency design §1, §3): a desktop task on a project. `project` is "owner/<name>" (or "own/<name>"),
-- `build_json` the snapshot the build started with (the project, the required checks and the manifest copy the checks
-- use), `receipt_json` what Dom's own code checked after the engine stopped, and `build_end_json` the fingerprints of
-- the project's test files as Dom left it, compared when the next build on it starts.
ALTER TABLE desktop_tasks ADD COLUMN project TEXT;
ALTER TABLE desktop_tasks ADD COLUMN build_json TEXT;
ALTER TABLE desktop_tasks ADD COLUMN receipt_json TEXT;
ALTER TABLE desktop_tasks ADD COLUMN build_end_json TEXT;
CREATE INDEX idx_desktop_tasks_project ON desktop_tasks(project) WHERE project IS NOT NULL;

PRAGMA user_version = 57;
