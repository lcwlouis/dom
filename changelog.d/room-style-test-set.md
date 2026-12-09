- **A private test set for room style.** `scripts/room_set_pull.py` reads the groups Dom answers in from his host,
  read-only over ssh, and keeps them only on your Mac, in `~/.local/share/dom-room-style/`. Only approved groups with
  at least 200 human messages in 30 days are read. People are numbered, not named, and no ids leave the host. The set
  is outside every repo and iCloud, excluded from Time Machine, and deleted after 30 days. A shared judge client
  (`dom/judge_client.py`) runs offline evals on your Anthropic API with Sonnet 5.5 or Haiku 5.5 only, under a spend
  cap ($2 a run by default), with the key read from the environment and never written down.
