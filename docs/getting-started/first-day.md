# Your first day with Dom

Once you've [claimed Dom and tried a DM](quick-start.md), shape Dom's voice, try one group and make a first backup.
You can do this with the same home folder you created in the quick start.

## Make Dom sound like your Dom

Open `~/dom-home/SOUL.md`. Write a few lines about who Dom is, how Dom texts and how Dom responds when friends need
support. The starter is a generic friendly 20-something. Try adding a line about the rhythm or languages of your
chats, then send another DM and see how it reads.

Use `/preset` in your DM to change the preset for a chat or across chats. Auto chooses a daily preset for chats
that use the global setting. If you set `[world] country = "SG"` in `config.toml`, Dom copies the Singapore
local knowledge pack into `memory/LOCAL.md` once at startup, if the file is absent. See
[Persona and presets](../guides/persona-and-presets.md).

## Invite Dom to a group

Start with a group where everyone is comfortable with a bot reading the conversation. If you want Dom to see
ordinary messages, turn off Group Privacy in BotFather **before** adding the bot, or make the bot a group
administrator. Send a message in the group and use the approval card in your DM. If you lose the card, send
`/pending` in your DM to bring it back.

Dom chooses when to reply, so try addressing Dom by name. Use `/status` to check presence and `/chats` to see the
groups and DMs Dom knows. Presence is per chat and quiet hours follow your configured time zone. Use `/wake` or
`/sleep` in your own DM, with an approved chat ID if you want to target that chat.
See [Groups and friends](../guides/groups-and-friends.md).

## Set a spending limit

The default daily cap is USD 1. Set a monthly cap if you want a ceiling across the calendar month, or set
per-area limits for chat, media, search, desktop and memory. Your DM still adds to the reported totals.
It is exempt from caps by default, so set `cap_owner_dm = true` if you want those limits to apply in your DM too.

Edit `~/dom-home/config.toml` and restart Dom to apply file changes. With the dashboard enabled, you can make these
changes in **Settings → Spend** without restarting. See [Spend limits](../guides/spend-limits.md).

## Try the dashboard on your machine

The dashboard starts off. To try it locally, keep the listener on `127.0.0.1` and use a bearer token as described
in [Local testing with a bearer token](../guides/dashboard.md#local-testing-with-a-bearer-token). The local mode needs
the token in an HTTP header on each request, including requests from a browser. The guide includes a command to
check access.

Home shows presence and what is waiting for you. Use **Chats** to see conversations, **Memory** to inspect notes
and **Settings → Spend** to review costs. To open the dashboard from another device, follow the
[Cloudflare Access setup](../guides/dashboard.md).

## Make a first backup

Run this from your Dom checkout after the first run has created `state.db`.

```sh
uv run dom backup ~/dom-home
```

Dom prints the archive path. Keep a copy somewhere separate from the machine running Dom and protect it like
your `.env` and chat history. See [Back up and restore](../guides/back-up-and-restore.md) for recovery and
automatic backups on a Raspberry Pi.

Once the trial works, follow [Raspberry Pi deployment](../guides/raspberry-pi.md) for an always-on service.
