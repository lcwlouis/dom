# Quick start

Run Dom on Linux or macOS and send the first message in your Telegram DM. You need Git,
[uv](https://docs.astral.sh/uv/), Python 3.12, a Telegram account and an
[OpenRouter API key](https://openrouter.ai/keys) for the starter models. Setup asks for each secret when it needs it
and checks it before saving.

## Create a Telegram bot

Open BotFather in Telegram, send `/newbot` and follow the prompts. Save the token somewhere private. To let Dom see
ordinary group messages, turn off **Group Privacy** in the bot's settings.
[Telegram's BotFather instructions](https://core.telegram.org/bots/tutorial#obtain-your-bot-token) explain how to find
BotFather and create the account.

## Install Dom

```sh
tag=$(git ls-remote --tags --refs --sort=-v:refname https://github.com/lcwlouis/dom.git | grep -oE 'v[0-9]+\.[0-9]+\.[0-9]+$' | head -n 1)
git clone --depth 1 --branch "$tag" https://github.com/lcwlouis/dom.git
cd dom
uv sync --frozen
```

This downloads about 80 MB: the newest release without its history. Install from a release tag like this, not from
`main`: a release tag carries the built dashboard, and `main` holds only its sources. Git says you are in "detached HEAD" state; that is expected. To run a checkout of `main` anyway, build the
dashboard first, as in [Contributing](../../CONTRIBUTING.md#set-up-a-checkout).

## Set up Dom

Setup creates the home folder for your settings, notes and database, takes your keys, checks each one with a tiny
live call and starts Dom. Pick the terminal or your browser: both run the same steps and end in the same place.

### In the terminal

```sh
uv run dom setup ~/dom-home
```

Setup creates the home if the folder is missing or empty and walks through the steps in the
[table below](#what-setup-asks). Secrets use hidden input. An answer that doesn't pass is explained and asked again;
press Ctrl-C to stop. Then it starts Dom (as a systemd user service on Linux, or in the foreground), prints the
`/claim` line to send, waits for it and takes the first backup. If the Dom user service is already running or enabled,
for example after a failed install, setup warns you and doesn't start a second copy in the terminal unless you say yes.

### In your browser

```sh
uv run dom setup ~/dom-home --web
```

Setup opens a small web page on this machine only, at `http://127.0.0.1:8484` unless you set another port, with the
same steps as the terminal. Open the one-time link it prints (your browser opens it for you unless you are on SSH or use `--lan`).
The link works once, lasts 10 minutes and stops working after 5 wrong tries. A fresh one comes from
`uv run dom dashboard-link ~/dom-home`.

When the required steps pass, press **Start Dom**. The page closes and Dom starts in the same terminal, with no
restart. If the Dashboard step is **This machine only** and you kept the port, the dashboard continues on the same port
and you stay signed in. With Cloudflare Access or Off there is no dashboard on that page, and after `--lan` the
dashboard listens on this machine only, so use `dom dashboard-link` on it. The page then shows the `/claim` line to
send. Leave the terminal open: Dom runs in it.

- `dom run ~/dom-home` on a brand-new home does the same without the flag: nobody has claimed it and the bot token or
  the OpenRouter key is missing. That is how a service starts in setup mode.
- To use the page from another computer on your network, add `--lan`:
  `uv run dom setup ~/dom-home --web --lan`. It serves HTTPS on one private or Tailscale address of this machine for
  30 minutes, with a certificate made for the session. Setup prints the certificate's SHA-256 fingerprint to compare
  with the browser's warning, and asks you to type `yes`. It needs a terminal. A Raspberry Pi over SSH usually uses a
  port forward instead: see [Raspberry Pi deployment](../guides/raspberry-pi.md#set-up-dom-on-the-pi).
- `--web` doesn't take a module name, `--offline`, `--studio`, `--studio-url` or `--new-claim-code`.
- If the page doesn't work, see [Setup mode](../guides/troubleshooting.md#setup-mode).

### What setup asks

| Step | What it asks | What the live check does |
| --- | --- | --- |
| Telegram bot | The token from BotFather | Asks Telegram who the token belongs to and shows the bot's username. Notes once if Group Privacy is on. |
| OpenRouter key | Your OpenRouter key | Reads the key's remaining limit, with a tip to set a credit limit on it. |
| Chat model | OpenRouter (the default, with zero data retention), a server on your network, or another provider | Sends a one-token message. A provider without zero data retention gets a one-time note. |
| Jev | Nothing: Jev uses your OpenRouter key | Asks Jev one question and checks the answer. |
| Time zone and place | Your [IANA time zone](https://www.iana.org/time-zones), country and a place, and optionally its latitude and longitude (the weather line stays off until you give both) | Checks the time zone. A new place name is looked up once on Open-Meteo, the provider of the weather line, and you confirm the coordinates it finds ("Singapore → 1.29, 103.85. OK?"). Offline, or if nothing is found, you type them or leave them out. |
| Sleep hours | When Dom sleeps, as `HH:MM-HH:MM` | Checks the window is four to eleven hours. Dom adjusts it from your chat rhythm later. |
| Persona name | What to call Dom | No check. Shape the character later in `SOUL.md`. |
| Spend caps | A daily and a monthly cap in USD (0 means none) | Checks the amounts. |
| Dashboard | Off, **This machine only** (the default on a first run) or Cloudflare Access | This machine only checks the port. Access fetches the team's signing key. See [Dashboard](../guides/dashboard.md). |

`--offline` skips the live checks and saves the values marked untested. A wrong answer asks for that one answer again. Running `dom setup <home>` again before you claim Dom shows what is already set and asks one question, "Change anything?", then which part.

## Claim Dom and say hi

Open a private Telegram chat with your bot and send `/claim <code>`. Setup prints the exact line. The code is also in
`~/dom-home/.claim` until you claim the bot. Dom records you as the owner and installs your command menu. Send `/wake`,
then a short message to try a reply. Send `/setup` to see what is set up and what isn't.

To open the dashboard on this machine, run `uv run dom dashboard-link ~/dom-home` and open the link it prints. Continue
to [Your first day](first-day.md) for a group, spend limits, the dashboard and backups. For a service that starts at
boot, use [Raspberry Pi deployment](../guides/raspberry-pi.md).

## Change a part later

- `dom setup <home> <module>` sets up or changes one part: `telegram`, `models`, `basics`, `persona`, `spend`,
  `dashboard`, `backups`, `search`, `google`, `studio` or `jobs`. `dom setup <home>` on a claimed home prints each
  part's status and asks which one to change. The same parts are in **Settings → Setup** in the dashboard.
- `dom setup <home> --new-claim-code` replaces `.claim` while the home is unclaimed (never after a claim).
- Secret prompts need an interactive terminal unless the variable is already exported in the environment. In a terminal,
  setup asks before saving an exported value to `.env`. Without a terminal it saves the value and prints one line
  naming the variable.
- Without a terminal, a refused answer is tried at most three times.
- Setup exits with a non-zero status when it is interrupted (Ctrl-C or end of input) before it finishes. Stopping Dom
  with Ctrl-C after setup has finished in the foreground is a normal exit.
- Every setup run restricts an existing `.env` to its owner (mode `0600`).

[Commands](../reference/commands.md#dom-setup) lists every option.

## Update this copy

`/update` is for the [Raspberry Pi service](../guides/raspberry-pi.md). To update a copy you run yourself, stop Dom, back
up and fetch the release you want from the [changelog](../../CHANGELOG.md), in the `dom` folder:

```sh
uv run dom backup ~/dom-home
git fetch --depth 1 origin tag vX.Y.Z
git checkout vX.Y.Z
uv sync --frozen
```

Then start Dom again with `uv run dom run ~/dom-home`.

## Set up by hand

You can skip the wizard. Create the home, copy the example `.env`, add your keys and start Dom:

```sh
uv run dom init ~/dom-home --timezone Asia/Singapore
cp ~/dom-home/.env.example ~/dom-home/.env
chmod 600 ~/dom-home/.env
```

Replace `Asia/Singapore` with your own time zone, or omit the flag to use your machine's. Save the claim code that
`init` prints. Open `~/dom-home/.env` and set `TELEGRAM_BOT_TOKEN` to the token from BotFather and
`OPENROUTER_API_KEY` to your OpenRouter key. Edit `~/dom-home/SOUL.md` to describe Dom's character and voice, or start
with the generic persona. Then check and start Dom:

```sh
uv run dom doctor ~/dom-home
uv run dom run ~/dom-home
```

On a fresh home, `doctor` warns that you haven't claimed the bot, the database doesn't exist yet and there are no
backups. On macOS it also warns that the Linux plugin sandbox is unavailable. Resolve any failures before starting.
Each line that isn't `ok` ends with the path of its section in [Troubleshooting](../guides/troubleshooting.md). Leave Dom running
while you [claim it](#claim-dom-and-say-hi) and chat, and run one polling process per Telegram bot token. Press Ctrl+C
in the terminal when you're done. [Set up by hand](../guides/troubleshooting.md#set-up-by-hand) lists the same steps.
