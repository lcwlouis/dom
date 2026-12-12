-- A reply on its way to Telegram, per chat and topic: written before its first send and gone once the send settles.
-- A row left behind means the send was cut off (a crash, or an error where Telegram may have taken a message), so the
-- next dispatch of that chat sends the unconfirmed rest once (dom.dispatch._reconcile_sends). The progress columns
-- advance in each message's own record transaction, with the read cursor.
CREATE TABLE IF NOT EXISTS pending_sends (
    chat_id TEXT NOT NULL,
    topic INTEGER NOT NULL,  -- the topic key, as chat_topic_reads keys it (0: General or no forum)
    trigger_msg_id INTEGER NOT NULL,  -- the newest message the reply answers: read once it is settled
    -- The reply as composed (bubbles, sticker, GIF) for a word-for-word resend, with what its send settles (the
    -- follow-up and memory check it carried, its studio media) and the owner-status view it was composed with, which a
    -- resend checks again first (PAC §6.6).
    reply_json TEXT NOT NULL,
    sent INTEGER NOT NULL DEFAULT 0,  -- text messages recorded (each delivery chunk of a bubble, or the media fallback)
    sticker_sent INTEGER NOT NULL DEFAULT 0,
    gif_sent INTEGER NOT NULL DEFAULT 0,
    resent INTEGER NOT NULL DEFAULT 0,  -- a resend is under way: if that is cut off too, it is given up on
    started_at TEXT NOT NULL,
    held_until TEXT,  -- held while Dom slept: the resend cutoff counts from his wake, not from started_at
    PRIMARY KEY (chat_id, topic)
);

PRAGMA user_version = 79;
