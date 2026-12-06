# Quick start

Run Dom in the foreground on Linux or macOS and send the first message in your Telegram DM. You need Git,
[uv](https://docs.astral.sh/uv/), Python 3.12, a Telegram account and an
[OpenRouter API key](https://openrouter.ai/keys) for the starter models.

## Create a Telegram bot

Open BotFather in Telegram, send `/newbot` and follow the prompts. Save the token somewhere private.
[Telegram's BotFather instructions](https://core.telegram.org/bots/tutorial#obtain-your-bot-token) explain how to find
BotFather and create the account.

## Install Dom and create a home folder

Clone the code and create a separate folder for your settings, notes and database. Replace `Asia/Singapore` with your
own [IANA time zone](https://www.iana.org/time-zones), or omit the flag to use your machine's time zone.

```sh
git clone https://github.com/lcwlouis/dom.git
cd dom
uv sync --frozen
uv run dom init ~/dom-home --timezone Asia/Singapore
```

Save the claim code that `init` prints. You can also read it in `~/dom-home/.claim` until you claim the bot.

## Guided terminal setup

Instead of the manual steps below, you can run `uv run dom setup ~/dom-home`. It creates the home if the folder is
missing or empty, prompts for secrets with hidden input, runs tiny live checks against Telegram, OpenRouter, chat and
Jev, configures time zone, place, sleep hours, persona name, spend caps and dashboard authentication, starts Dom (as a
systemd user service on Linux or in the foreground), waits for `/claim` and takes the first backup. An answer that
doesn't pass is explained and asked again; press Ctrl-C to stop. If the Dom user service is already running or enabled,
for example after a failed install, setup warns you and doesn't start a second copy in the terminal unless you say yes.

The dashboard choice **This machine only** serves `http://127.0.0.1:8484/app` (or the port you pick) and saves its
token as `DOM_DASHBOARD_TOKEN` in `.env`. It has no sign-in page: see
[Local testing with a bearer token](../guides/dashboard.md#local-testing-with-a-bearer-token). For use in a normal
browser, choose [Cloudflare Access](../guides/dashboard.md#publish-with-cloudflare-access).

Useful flags and module re-runs:

- `dom setup <home> <module>` configures one module (`telegram`, `models`, `basics`, `persona`, `spend`, `dashboard`,
  `backups`, `search`, `google` or `studio`). Running `dom setup <home>` on a claimed home prints each module's status
  and asks which one to change.
- `dom setup <home> --offline` skips live probes and marks saved values as untested.
- `dom setup <home> --new-claim-code` replaces `.claim` while the home is unclaimed (never after a claim).
- Secret prompts require an interactive terminal unless the variable is already exported in the environment. In a
  terminal, setup asks before saving an exported value to `.env`. Without a terminal there is nobody to ask: it saves the
  value and prints one line naming the variable.
- Without a terminal, a refused answer is tried at most three times.
- Setup exits with a non-zero status when it is interrupted (Ctrl-C or end of input) before it finishes. Stopping Dom
  with Ctrl-C after setup has finished in the foreground is a normal exit.
- Every setup run restricts an existing `.env` to its owner (mode `0600`).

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
