-- Whose topic an own-work task was (#211, the 8 Dec amendment): 'own' when Dom planned it from his own curiosity,
-- 'owner' when it came from a noticing card for the owner's goals. A goal night's reading stays out of Dom's journal
-- and his interests note. Tasks the owner started from a noticing before this version are found by the outcome that
-- noticing recorded.
ALTER TABLE self_tasks ADD COLUMN origin TEXT NOT NULL DEFAULT 'own' CHECK(origin IN ('own', 'owner'));
UPDATE self_tasks SET origin = 'owner'
WHERE public_id IS NOT NULL AND 'Planned Own work task #' || public_id || '.' IN (SELECT outcome FROM noticings);

PRAGMA user_version = 68;
