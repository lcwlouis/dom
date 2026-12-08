# Spend limits

Use **Settings → Spend** to see usage and set daily, monthly and per-area limits. Saves apply to new work without a restart.

To set the caps for the first time, run `dom setup <home> spend` or use **Settings → Setup → Spend**. Nothing is needed
outside Dom.

- **Daily.** `daily_spend_cap_usd` defaults to USD 1. At the limit, groups and friends' chats pause until
  midnight in `timezone`.
- **Monthly.** `monthly_spend_cap_usd` is off by default. At the limit, groups, friends' chats and background
  work pause until the first of the month. Background work for your DM uses the monthly and area limits.

Set a cap to zero to turn it off. Your DM counts toward the totals and is exempt from pauses unless
`cap_owner_dm = true`. Dom checks limits before requests. Calls already in flight can finish after a cap is reached.

`[area_spend_caps_usd]` sets an optional monthly limit per area: `chat` (replies, triage,
the leak check, escalation), `media` (reading attachments and [linked videos](video-links.md), studio voice, photos and
video), `search` (web search, and the overnight news), `desktop` and `memory` (the memory pass, reflection, summaries,
embeddings). An area at its limit pauses that work until the 1st while the others
go on. One-offs such as event days draw only on the month's unused budget and never pass the
monthly cap or their area's limit; a cost that a provider reports late counts once it
arrives. OpenRouter's own key limits remain a second safety net.
