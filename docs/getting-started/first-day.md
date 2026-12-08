# Your first day with Dom

Once you've [claimed Dom and tried a DM](quick-start.md), see what is set up, shape Dom's voice, try one group and make
a first backup. You can do this with the same home folder you created in the quick start.

## See what is set up

Open **Settings → Setup** in the dashboard (`uv run dom dashboard-link ~/dom-home` prints a link, as
[below](#open-the-dashboard-on-your-phone)), or send `/setup` in your DM for the same list as a card. It shows each part
of Dom in three groups: **Required**, **Recommended** and **Optional**. A part that isn't set up is just listed as not
set up. Nothing nags you about it.

- **Set up** or **Change** opens the same wizard as `dom setup`, at that part. Search, Google, the media studio and
  scheduled jobs are here.
- **Check** asks the live services, such as Telegram and your model providers. It can use a little of your balance, and
  runs at most once every 30 seconds per part. A part's own wizard checks each step at most once every 30 seconds too,
  and asks you to try again if you change a value sooner.
- A part the browser can't change shows the command to run on the machine Dom runs on instead. The Telegram bot token and
  how the dashboard itself is reached are never changed from the dashboard.
- A part that needs attention says why and shows the path of its section in [Troubleshooting](../guides/troubleshooting.md).

`/setup` never takes a secret and refuses anything shaped like a key.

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
groups and DMs Dom knows. See [Groups and friends](../guides/groups-and-friends.md).

## Presence and sleep

Presence is per chat: an approved chat can be online, offline or asleep. Setup asked when Dom sleeps (a window of four
to eleven hours, `23:59-07:30` by default), and the window follows your configured time zone. Dom adjusts it later from
your chat rhythm. Change it in **Settings → Setup → Time and place** or with `dom setup ~/dom-home basics`. Use `/wake` or
`/sleep` in your own DM, with an approved chat ID if you want to target that chat.

## Set a spending limit

The default daily cap is USD 1. Set a monthly cap if you want a ceiling across the calendar month, or set
per-area limits for chat, media, search, desktop and memory. Your DM still adds to the reported totals.
It is exempt from caps by default, so set `cap_owner_dm = true` if you want those limits to apply in your DM too.

Setup asks for the daily and monthly caps. Change them any time in **Settings → Spend** without restarting, or edit
`~/dom-home/config.toml` and restart Dom. See [Spend limits](../guides/spend-limits.md).

## Open the dashboard on your phone

On the machine that runs Dom, `uv run dom dashboard-link ~/dom-home` prints a one-time sign-in link for a dashboard set
to **This machine only**. It works once, for 10 minutes, and signs that browser in for 14 days. Over SSH it also prints
the `ssh -L` line that forwards the port to your own computer. A phone can't reach this machine, so for a phone, or any
other device, put the dashboard behind Cloudflare Access: choose it in `dom setup ~/dom-home dashboard`, then follow
[Publish with Cloudflare Access](../guides/dashboard.md#publish-with-cloudflare-access). Sign in there with your
Access login.

Home shows presence and what is waiting for you. Use **Chats** to see conversations, **Memory** to inspect notes
and **Settings → Spend** to review costs.

## Make a first backup

Run this from your Dom checkout after the first run has created `state.db`.

```sh
uv run dom backup ~/dom-home
```

Dom prints the archive path. Keep a copy somewhere separate from the machine running Dom and protect it like
your `.env` and chat history. See [Back up and restore](../guides/back-up-and-restore.md) for recovery and
automatic backups on a Raspberry Pi.

Once the trial works, follow [Raspberry Pi deployment](../guides/raspberry-pi.md) for an always-on service.
