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
       alt="Dom's Today page shows memory edits waiting for review, upcoming reminders, an active task, his presence and today's vibe.">
</p>

## What Dom is

Dom is a Telegram bot account that acts like one of your friends. Add Dom to the groups you choose. Dom reads the
room, goes quiet at night and remembers what people share. In your DM, Dom can help with reminders, calendar and
mail, web search and a sandboxed browser.

Dom runs on your machine and keeps notes in Markdown files you can open and edit. You decide which services to
connect, what actions require approval and which spending limits apply.

In a group (a made-up example):

> **Alex:** who's booking the board game cafe for friday<br>
> **River:** not me, i did it last time<br>
> **Dom:** river did it the last TWO times<br>
> **Dom:** alex, your turn<br>
> **Alex:** 😭 fine

And later, in your DM:

> **You:** remind me to bring the train game on friday<br>
> **Dom:** ok, 5pm?<br>
> **You:** yep<br>
> **Dom:** set. get more chips too, there's six of you this time

## Features

**A personality you write.** Describe Dom in plain English and use presets to shape a daily vibe. The optional
Singapore local knowledge pack adds local flavour. Dom can go offline and sleep on a schedule. When a reply fits
the conversation, Dom can send short messages, reactions, stickers or GIFs. Enable conversation starters to let
Dom write first. A media studio you run can add voice notes, round video notes and photos.

**A memory you can read.** Each chat can read only the notes it has permission to see. The memory doctor can
propose fixes during quiet hours. Optional layered memory turns the notes into pages of facts that say who said
what and where, with an Inbox for what Dom isn't sure of and an undo for every change. Import notes from another assistant, export Dom's notes and search your chats.
Configure an embedding model to search by meaning.

**Your assistant in your DM.** Set reminders and goals, with an optional morning plan and evening wrap-up. Connect
Google Calendar, Gmail, Drive and Contacts with separate permissions. Dom can search the web, run tasks in a
sandboxed browser and build plugins, which can have a page of their own, for you to review and approve. When someone
in a group asks for you, Dom can tell you in his own words and pass your answer back. Side threads on the dashboard
let you talk about one message without derailing the chat.

**You stay in charge.** New groups and strangers wait for your approval. Sensitive actions can ask for approval
and an optional privacy check can hold replies that appear to reveal material from another chat. Set daily,
monthly and per-area spend caps. Use the dashboard on desktop or phone to manage presence, memory, work and spend.

**Runs at home.** Python 3.12 on Linux, including a Raspberry Pi, or macOS for a trial. Use an OpenAI-compatible model
with tool calling, hosted locally or in the cloud. On the Raspberry Pi service layout, `/update` installs a release,
checks that it starts and rolls back on failure.

## What it costs

Dom is free; you pay for the models he uses. As a guide, one Dom with a busy owner DM and one active group cost about
US$2 over 30 days with chat on a model at home. The same use on the starter cloud model would be an estimated US$5 or
less, at December 2026 prices. Pictures, voice and long browser tasks add to that. The daily cap starts at US$1, and
your own DM is exempt from it unless you change that: see [Spend limits](docs/guides/spend-limits.md).

## Quick start

You need Linux or macOS with Git, [uv](https://docs.astral.sh/uv/) and Python 3.12, a Telegram account, and an
[OpenRouter](https://openrouter.ai) API key. This is the quickest way to try Dom; for an always-on service on a Pi,
follow [Run Dom on a Raspberry Pi](docs/guides/raspberry-pi.md).

1. **Create the bot.** In Telegram, message [BotFather](https://core.telegram.org/bots/tutorial#obtain-your-bot-token), send `/newbot` and keep the token.
   To let Dom see ordinary group messages, turn off *Group Privacy* in the bot's settings.

2. **Install Dom:**

   ```sh
   tag=$(git ls-remote --tags --refs --sort=-v:refname https://github.com/lcwlouis/dom.git | grep -oE 'v[0-9]+\.[0-9]+\.[0-9]+$' | head -n 1)
   git clone --depth 1 --branch "$tag" https://github.com/lcwlouis/dom.git
   cd dom
   uv sync --frozen
   ```

   This downloads about 80 MB: the newest release without its history. Install from a release tag, because `main`
   doesn't carry the built dashboard.

3. **Set it up.** This makes a home folder for Dom's settings and memory, takes your keys, checks each one and starts
   Dom:

   ```sh
   uv run dom setup ~/dom-home
   ```

   Prefer a browser? Add `--web`.

4. **Claim it.** Setup prints a `/claim <code>` line. Open a private chat with your bot and send it. Then send `/wake`
   and say hi.

To set it up by hand instead, follow [Set up by hand](docs/getting-started/quick-start.md#set-up-by-hand).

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
