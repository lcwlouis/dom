-- A confirmed change a turn's tool is making (a reminder set, moved or cancelled; a follow-up called off), per chat and
-- topic: written before the tool runs and finished with its result, and gone once the turn's reply is settled. A row
-- left behind means the turn was cut off between the change and the reply (a crash, a shutdown or a sleep), so the
-- chat's next dispatch tells the owner what really happened, from the durable evidence, instead of composing the turn
-- again and making the change twice (dom.turn_effects, dom.dispatch._reconcile_effects).
CREATE TABLE IF NOT EXISTS turn_effects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL,
    topic INTEGER NOT NULL,  -- the topic key, as pending_sends keys it (0: General or no forum)
    trigger_msg_id INTEGER NOT NULL,  -- the newest message the turn answers
    tool TEXT NOT NULL,
    action TEXT NOT NULL,
    arguments TEXT NOT NULL,  -- the call's arguments, as the model gave them
    before_json TEXT NOT NULL,  -- what the tool's object looked like just before the call, to read the outcome against
    result TEXT,  -- the tool's answer: NULL while it runs, or when the turn was cut off mid-call
    -- The object the change committed (a reminder's id, a follow-up's id) and how it stood right after, written in the
    -- change's own transaction (Store.bind_effect): NULL means the change never committed, whatever the tool said.
    object_id INTEGER,
    object_json TEXT,
    tell_attempts INTEGER NOT NULL DEFAULT 0,  -- messages tried to tell it: a refused or failing one is given up on
    started_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_turn_effects_chat ON turn_effects (chat_id, topic);

PRAGMA user_version = 80;
