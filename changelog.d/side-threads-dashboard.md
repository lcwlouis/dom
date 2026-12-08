- **Side threads on the dashboard.** On the chat page, start a side thread from any message in your DM ("wait, about
  that restaurant…"): it opens beside the conversation (in its place on a phone) with its own short history, so the
  main chat isn't derailed. Dom still sees the main chat's latest lines there, and leaves one line on where the thread
  stands, which the main chat's turns read; nothing from a side thread reaches another chat. In Telegram it shows as a
  reply chain. Migration 0064 adds the `side_threads` table. Don't roll back past this release once a side thread
  exists: an older build would answer in it as a forum topic, which Telegram refuses.
