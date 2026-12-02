# Spend limits

Use **System → Spend** to see usage and set daily, monthly and per-area limits. Saves apply to new work without a restart.

`daily_spend_cap_usd` (default `1.0`) is the normal daily pace and
`monthly_spend_cap_usd` (off by default; set it, for example to `30`) a hard ceiling for the
calendar month in `timezone`. Both cover every paid call: chat, media, search, desktop tasks, embeddings,
summaries and studio cloud backups. Zero turns a cap off. When either is reached,
friends' chats and background work pause, and you get one message per day or month.
Your own DM is never paused by a cap unless `cap_owner_dm = true`; either way, what it
spends counts toward the totals.

`[area_spend_caps_usd]` sets an optional monthly limit per area: `chat` (replies, triage,
the leak check, escalation), `media` (reading attachments, studio voice, photos and
video), `search` (web search, and the overnight news), `desktop` and `memory` (the memory pass, reflection, summaries,
embeddings). An area at its limit pauses that work until the 1st while the others
go on. One-offs such as event days draw only on the month's unused budget and never pass the
monthly cap or their area's limit; a cost that a provider reports late counts once it
arrives. OpenRouter's own key limits remain a second safety net.
