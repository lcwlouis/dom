<h1 align="center">Dom</h1>

<p align="center"><b>Definitely Overthinking Mate.</b> Reply coming, wait ah.</p>

<p align="center">
  A self-hosted Telegram friend with a personality, a memory and a day of its own.<br>
  It hangs out in your group chats, helps you in your DMs, and runs on a Raspberry Pi at home.
</p>

<p align="center">
  <a href="docs/getting-started/quick-start.md">Quick start</a> ·
  <a href="docs/README.md">Docs</a> ·
  <a href="docs/concepts/privacy.md">Privacy</a> ·
  <a href="CHANGELOG.md">Changelog</a>
</p>

<p align="center">
  <img src="docs/assets/dashboard-home.png" width="860"
       alt="Dom's Home dashboard shows online presence, the Classic vibe, memory edits awaiting review and spending below the daily cap.">
</p>

## What Dom is

Dom is a Telegram bot account that acts like one of your friends. Add Dom to the groups you choose. Dom reads the
room, goes quiet at night and remembers what people share. In your DM, Dom can help with reminders, calendar and
mail, web search and a sandboxed browser.

Dom runs on your machine and keeps notes in Markdown files you can open and edit. You decide which services to
connect, what actions require approval and which spending limits apply.

## Features

**A personality you write.** Describe Dom in plain English and use presets to shape a daily vibe. The optional
Singapore local knowledge pack adds local flavour. Dom can go offline and sleep on a schedule. When a reply fits
the conversation, Dom can send short messages, reactions, stickers or GIFs. Enable conversation starters to let
Dom write first. A media studio you run can add voice notes, round video notes and photos.

**A memory you can read.** Each chat can read only the notes it has permission to see. The memory doctor can
propose fixes during quiet hours. Import notes from another assistant, export Dom's notes and search your chats.
Configure an embedding model to search by meaning.

**Your assistant in your DM.** Set reminders and goals, with an optional morning plan and evening wrap-up. Connect
Google Calendar, Gmail, Drive and Contacts with separate permissions. Dom can search the web, run tasks in a
sandboxed browser and draft plugins for you to review and approve.

**You stay in charge.** New groups and strangers wait for your approval. Sensitive actions can ask for approval
and an optional privacy check can hold replies that appear to reveal material from another chat. Set daily,
monthly and per-area spend caps. Use the dashboard on desktop or phone to manage presence, memory, work and spend.

**Runs at home.** Python 3.12 on Linux, including a Raspberry Pi, or macOS for a trial. Use an OpenAI-compatible model
with tool calling, hosted locally or in the cloud. On the Raspberry Pi service layout, `/update` installs a release,
checks that it starts and rolls back on failure.

## Quick start

You need Linux or macOS with Git, [uv](https://docs.astral.sh/uv/) and Python 3.12, a Telegram account, and an
[OpenRouter](https://openrouter.ai) API key. This runs Dom in the foreground to try it; for a service that starts at
boot, follow [Run Dom on a Raspberry Pi](docs/guides/raspberry-pi.md).

1. **Create the bot.** In Telegram, message [BotFather](https://core.telegram.org/bots/tutorial#obtain-your-bot-token), send `/newbot` and keep the token.
   To let Dom see ordinary group messages, turn off *Group Privacy* in the bot's settings.

2. **Install Dom and make a home folder** for its settings and memory:

   ```sh
   git clone https://github.com/lcwlouis/dom.git
   cd dom
   git checkout "$(git tag --list --sort=-v:refname | grep -Ex 'v[0-9]+\.[0-9]+\.[0-9]+' | head -n 1)"   # the newest release
   uv sync --frozen
   uv run dom init ~/dom-home --timezone Asia/Singapore   # your own IANA timezone
   ```

   Install from a release tag: only tags carry the built dashboard, `main` does not.

   `init` prints a claim code (also saved in `~/dom-home/.claim`). You'll need it in step 5.

3. **Add your keys:**

   ```sh
   cp ~/dom-home/.env.example ~/dom-home/.env
   chmod 600 ~/dom-home/.env
   ```

   Set `TELEGRAM_BOT_TOKEN` and `OPENROUTER_API_KEY` in `~/dom-home/.env`. Then open `~/dom-home/SOUL.md` and make Dom
   yours.

4. **Check and start it:**

   ```sh
   uv run dom doctor ~/dom-home
   uv run dom run ~/dom-home
   ```

   On a first run, `doctor` warns that there is no owner, database or backup yet; that's expected. Plugins need
   Bubblewrap on Linux, or Docker elsewhere, so on macOS without Docker the plugin checks warn too. Network plugins
   on a Mac also need the plugin network's firewall in Docker's VM.

5. **Claim it.** Open a private chat with your bot and send `/claim <code>`. Then send `/wake` and say hi.

Next: [your first day with Dom](docs/getting-started/first-day.md) covers adding Dom to a group, the dashboard and
spend limits.

## Privacy

Dom stores notes, chat history and secrets on your machine. Telegram handles message delivery, and providers receive
the inputs needed for features you use. Dom requests zero-data-retention routing by default for OpenRouter chat calls.
[What leaves your machine, and when](docs/concepts/privacy.md).

## Documentation

| If you want to… | Read |
| --- | --- |
| Try Dom for the first time | [Quick start](docs/getting-started/quick-start.md), then [your first day](docs/getting-started/first-day.md) |
| Run it for good on a Pi, update it, back it up | [Guides](docs/README.md#guides) |
| Shape the personality, groups, reminders, Google, voice notes | [Guides](docs/README.md#guides) |
| Understand how Dom decides, remembers and keeps things private | [Concepts](docs/README.md#concepts) |
| Look up a setting or command | [Configuration](docs/reference/configuration.md) · [Commands](docs/reference/commands.md) |
| Write a plugin | [Plugins](docs/plugins/README.md) |

## Status

Dom is a personal project, built and run by one person, with releases tagged as `vX.Y.Z` and listed in the
[changelog](CHANGELOG.md). It is pre-1.0: settings and file formats can change between minor versions, and every such
change is in the changelog. Bug reports and ideas are welcome in
[issues](https://github.com/lcwlouis/dom/issues); see [CONTRIBUTING.md](CONTRIBUTING.md) before sending code.

## Licence

[MIT](LICENSE).
