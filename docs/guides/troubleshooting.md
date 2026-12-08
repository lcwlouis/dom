# Troubleshooting

Use `dom doctor <home>` for a local check of configuration, keys, database, backups and optional services.
Add `--online` if you want to check Telegram and send small synthetic requests to your configured providers.
Online probes can incur usage.

## Warnings on a new home folder

| Check | What to do |
| --- | --- |
| Owner | Start Dom and send `/claim <code>` in the bot DM. The code is in `.claim` before you claim it. |
| Database | Start Dom once to create `state.db`. |
| Backups | Run `dom backup <home>` after the database exists. [Back up and restore](back-up-and-restore.md). |
| Plugin runner / sandbox | To run plugins, install Bubblewrap on Linux with unprivileged user namespace support. Without Bubblewrap (macOS), Dom runs each plugin call in a Docker container instead: offline plugins need only Docker; network plugins also need the plugin network and its firewall in Docker's VM ([Docker Desktop on a Mac](desktop.md#docker-desktop-on-a-mac)) and a `[desktop] lan_probes` target that answers. `dom doctor` says which part is missing on its `network plugins` line. [Plugin tutorial](../plugins/README.md). |

## Dashboard not built

The dashboard shows only "Dashboard not built", and `dom doctor` warns about it, when Dom runs from a checkout of
`main`: release tags carry the built dashboard, `main` holds only its sources. Check out a release tag, or build it
once with the Node version in `web/.nvmrc` and reload the page.

```sh
cd web && npm ci && npm run build
```

## Dom stays silent

Check that the process is running and the token belongs to the bot you are messaging. Run one polling process
per token. Check `/status` from your DM and try `/wake` there. For a group or a friend, check `/pending`, approve
the chat and confirm the bot receives messages. [Groups and friends](groups-and-friends.md).

If a spending limit is reached, check **Settings → Spend** or `/status`. [Spend limits](spend-limits.md) explains
which work pauses and when it resumes.

## Switch to a new bot token

Back up the home, stop Dom, replace `TELEGRAM_BOT_TOKEN` in `.env` and start it again. Use the new bot's chat
in Telegram. The existing owner and chat history stay in the home. Old approval cards in your DM expire.
Dom keeps earlier messages in history without treating them as unread or as replies available to the new bot.
The newer bot starts its message numbering over. Dom moves the prior bot’s messages out of the active range
when the new bot writes to that chat, resets the chat’s read and memory markers and keeps the older messages
in history. If `dom doctor` reports a suspected switch, Dom keeps checking as new messages arrive.
