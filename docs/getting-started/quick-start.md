# Quick start

Run Dom in the foreground on Linux or macOS and send the first message in your Telegram DM. You need Git,
[uv](https://docs.astral.sh/uv/), Python 3.12, a Telegram account and an
[OpenRouter API key](https://openrouter.ai/keys) for the starter models.

## Create a Telegram bot

Open BotFather in Telegram, send `/newbot` and follow the prompts. Save the token somewhere private.
[Telegram's BotFather instructions](https://core.telegram.org/bots/tutorial#obtain-your-bot-token) explain how to find
BotFather and create the account.

## Install Dom and create a home folder

Clone the code, check out the newest release and create a separate folder for your settings, notes and database.
Replace `Asia/Singapore` with your own [IANA time zone](https://www.iana.org/time-zones), or omit the flag to use your
machine's time zone.

```sh
git clone https://github.com/lcwlouis/dom.git
cd dom
git checkout "$(git tag --list --sort=-v:refname | grep -Ex 'v[0-9]+\.[0-9]+\.[0-9]+' | head -n 1)"
uv sync --frozen
uv run dom init ~/dom-home --timezone Asia/Singapore
```

Install from a release tag like this, not from `main`: a release tag carries the built dashboard, and `main` holds only
its sources. Git says you are in "detached HEAD" state; that is expected. To run a checkout of `main` anyway, build the
dashboard first, as in [Contributing](../../CONTRIBUTING.md#set-up-a-checkout).

Save the claim code that `init` prints. You can also read it in `~/dom-home/.claim` until you claim the bot.

## Add keys and a personality

```sh
cp ~/dom-home/.env.example ~/dom-home/.env
chmod 600 ~/dom-home/.env
```

Open `~/dom-home/.env` in your editor. Set `TELEGRAM_BOT_TOKEN` to the token from BotFather and
`OPENROUTER_API_KEY` to your OpenRouter key. Keep both values private. Edit `~/dom-home/SOUL.md` to describe
Dom's character and voice, or start with the generic persona and edit it later.

## Check and start Dom

```sh
uv run dom doctor ~/dom-home
uv run dom run ~/dom-home
```

On a fresh home, `doctor` warns that you haven't claimed the bot, the database doesn't exist yet and there are no
backups. On macOS it also warns that the Linux plugin sandbox is unavailable. Resolve any failures before starting.
See [Troubleshooting](../guides/troubleshooting.md) for other warnings.

Leave Dom running while you chat. Run one polling process per Telegram bot token. Press Ctrl+C in the terminal
when you're done.

## Claim Dom and say hi

Open a private Telegram chat with the bot and send `/claim <code>` with the code from `init`. Dom records you as
the owner and installs your command menu. Send `/wake`, then a short message to try a reply.

Continue to [Your first day](first-day.md) for a group, spend limits, dashboard and backup. For a service that starts
at boot, use [Raspberry Pi deployment](../guides/raspberry-pi.md).
