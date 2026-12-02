-- Home asks for check-ins in the current day across all goals.
CREATE INDEX IF NOT EXISTS idx_goal_history_checkin_at
    ON goal_history(created_at) WHERE kind = 'checkin';

PRAGMA user_version = 50;
