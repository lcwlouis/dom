- **Daily jobs stop getting held for no reason.** The safety check on a job's message asked whether it "addressed" a
  bot, and a message to you ("merge your PRs when you get a sec") addresses its reader, so the check kept failing to
  decide and the day's message was lost, and three held days in a row paused the job. It now asks whether a message
  written for you contains anything aimed at a bot, with its bar set from test answers. If it still can't decide after
  a second try, you get the message in a notice in your DM, marked unchecked, instead of losing it.
