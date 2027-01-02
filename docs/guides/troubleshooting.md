# Troubleshooting

Use `dom doctor <home>` for a local check of configuration, keys, database, backups and optional services.
Add `--online` if you want to check Telegram and send small synthetic requests to your configured providers.
Online probes can incur usage.

A line that isn't `ok` ends with `→ docs/guides/troubleshooting.md#<check>`. Find that check by its id further down
this page. **Settings → Setup** in the dashboard shows the path of the section for a part that needs attention. Some
ids, such as the Google, studio and Telegram-token sections, come up only in Setup and never in `dom doctor`.

## Warnings on a new home folder

| Check | What to do |
| --- | --- |
| Owner | Start Dom and send `/claim <code>` in the bot DM. The code is in `.claim` before you claim it. |
| Database | Start Dom once to create `state.db`. |
| Backups | Run `dom backup <home>` after the database exists. [Back up and restore](back-up-and-restore.md). |
| Plugin runner / sandbox | To run plugins, install Bubblewrap on Linux with unprivileged user namespace support. Without Bubblewrap (macOS), Dom runs each plugin call in a Docker container instead, and offline plugins need only Docker. Network plugins run in a container on every host, the Pi included: they need Docker, the plugin network and its firewall (`dom desktop-setup`; in Docker's VM on a Mac, [Docker Desktop on a Mac](desktop.md#docker-desktop-on-a-mac)) and a `[desktop] lan_probes` target that answers. `dom doctor` says which part is missing on its `network plugins` line. [Plugin tutorial](../plugins/README.md). |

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

If a spending limit is reached, see [A spending limit was reached](#a-spending-limit-was-reached).

## A reply arrived twice after a restart

This is a known limit. Telegram can accept one of Dom's ordinary replies just before Dom stops, after the send but
before Dom has saved it. On restart Dom can't tell whether that reply got through, so it sends the unconfirmed part
once more. You may see the same reply twice. Dom keeps one copy in its history and never sends it a third time.

This affects only ordinary replies in that short window. Messages you approve for another chat, scheduled job
results and actions such as calendar changes are tracked differently: after a restart Dom doesn't repeat them, and
when he can't tell whether one went through he tells you it is uncertain instead. Nothing needs fixing here: delete
the extra copy in Telegram if you like.

## A spending limit was reached

Check **Settings → Spend** or `/status`. At the daily cap, groups and friends' chats pause until midnight in your
`timezone`. At the monthly cap, groups, friends' chats and background work pause until the 1st. Your DM keeps
working unless `cap_owner_dm = true`. To carry on now, raise or clear the cap in **Settings → Spend**, or edit
`config.toml` and restart Dom. A key limit set on OpenRouter is separate: see
[openrouter.spend](#openrouter.spend). [Spend limits](spend-limits.md) explains each area.

## Switch to a new bot token

Back up the home, stop Dom, replace `TELEGRAM_BOT_TOKEN` in `.env` and start it again. Use the new bot's chat
in Telegram. The existing owner and chat history stay in the home. Old approval cards in your DM expire.
Dom keeps earlier messages in history without treating them as unread or as replies available to the new bot.
The newer bot starts its message numbering over. Dom moves the prior bot’s messages out of the active range
when the new bot writes to that chat, resets the chat’s read and memory markers and keeps the older messages
in history. If `dom doctor` reports a suspected switch, Dom keeps checking as new messages arrive.

## Setup mode

Setup mode is the small web page that `dom run <home>` opens on a brand-new home and that `dom setup <home> --web`
opens on request. "Brand new" means nobody has claimed Dom and the bot token or the OpenRouter key is missing. It
listens on this machine only, on port 8484 unless `[web] port` says otherwise. A claimed home with a missing token
doesn't enter setup mode: run `dom setup <home> telegram` instead.

**The sign-in link expired, was used or locked.** A link works once, lasts 10 minutes and stops working after
5 wrong tries. Run `dom dashboard-link <home>` for a new one and open it in a browser on the machine that runs Dom.
Copy the whole line: the code sits after the `#`.

**The page says "Bad host".** Open it at `127.0.0.1`, `localhost` or `[::1]`, with the port, as the link shows. With
`--lan`, open it at exactly the address and port the link shows: no hostname, MagicDNS name or loopback.

**The port is in use.** Setup prints `Port 8484 on 127.0.0.1 is in use`. Stop what is using it, or set `[web] port` in
`config.toml` and run again.

**Dom is already running.** Setup mode refuses while Dom runs from the same home. Use **Settings → Setup** in the
dashboard, or stop Dom first.

**The page closed.** On a terminal, setup mode closes after 60 minutes without a request. Run `dom run <home>` again.

**I'm on a Pi.** Setup mode listens on the Pi's own loopback, so reach it through an SSH forward. Run these on the Pi, from `~/dom/app` (the `dom` command is `.venv/bin/python -m dom` there):

```sh
dom init ~/dom/instance
dom install-service ~/dom/instance --yes
dom dashboard-link ~/dom/instance
```

Under systemd, Dom logs only `Dom needs setting up: run dom dashboard-link <home>`: the link is never written to a
log. Over SSH, `dom dashboard-link` also prints the forward to run on your own computer, in the form
`ssh -L 8484:127.0.0.1:8484 <user>@<pi-host>`. Run it there, then open the printed link in that computer's browser.

**`--lan` and the certificate warning.** `dom setup <home> --web --lan [address]` serves setup over HTTPS on one
private or Tailscale address of this machine, for 30 minutes. It needs a terminal and asks you to type `yes`. Its
certificate is made for that run and is self-signed, so the browser warns about it. Compare the SHA-256 fingerprint
in the browser's warning with the one printed in your terminal, and continue only if they match. Without `--lan`,
the page can't be reached from the network.

<a id="backups"></a>

## backups

Warns when no archive in the sibling `backups` folder is newer than 36 hours. Run `dom backup <home>` and check that
the backup timer runs. [Back up and restore](back-up-and-restore.md).

<a id="bwrap"></a>

## bwrap

Plugins need Bubblewrap on Linux. Install it to use plugins. Expected on macOS, where plugins aren't available.

<a id="config"></a>

## config

Fails when `config.toml` is missing, isn't valid TOML or has a bad value, or when it has no `[models.chat]` section.
Fix the file named in the error, or run `dom setup <home> models`. [Configuration](../reference/configuration.md).

<a id="config.unknown"></a>

## config.unknown

Warns about keys in `config.toml` that Dom doesn't know, usually a typo or a setting from another version. Dom
ignores them. Check each against the [configuration reference](../reference/configuration.md).

<a id="dashboard"></a>

## dashboard

Warns when the dashboard app isn't built, so `/app` shows only that message. Release tags carry the built app; a
checkout of `main` doesn't. Run `npm ci && npm run build` in `web/`, or install from a release tag.
[Contributing](../../CONTRIBUTING.md#set-up-a-checkout).

<a id="database"></a>

## database

Warns when `state.db` is missing: start Dom once to create it. Fails when it isn't a regular SQLite file, can't be
read, or has a schema version Dom doesn't expect. Check permissions, or restore a backup.
[Back up and restore](back-up-and-restore.md).

<a id="desktop"></a>

## desktop

Fails when the desktop is on but can't work, and says what is missing: Docker, the remote URL or its isolation
confirmation, `lan_probes`, `subnet`, `profile_dir`, or the network and image names. [Desktop](desktop.md).

<a id="disk"></a>

## disk

Fails with less than 500 MB free and warns with less than 2 GB, on the filesystem that holds the home. Free space
before taking more backups.

<a id="files.box"></a>

## files.box

Dom opens PDF, Excel, Word and PowerPoint files in a separate process with memory and time limits. On Linux with
Bubblewrap that process also has no network and can't see your files. This line says which one is in use. Nothing
needs fixing if Bubblewrap is missing, but to add it on Debian or Raspberry Pi OS, run `sudo apt install bubblewrap`
and restart Dom.

<a id="gifs"></a>

## gifs

GIFs are off until `KLIPY_API_KEY` is set in `.env`. [GIFs](stickers-and-gifs.md#turning-it-on).

<a id="google.client"></a>

## google.client

Google needs an OAuth client ID and secret. Create the client in the Google Cloud console, then add it with
**Settings → Setup → Google** or `dom setup <home> google`. [Google](google.md#create-the-oauth-client-once).

<a id="google.connected"></a>

## google.connected

The client is set but Google isn't connected, or Google asked for a reconnect. Open **Settings → Services → Google**
and press **Connect Google**. [Google](google.md#connect).

<a id="home"></a>

## home

The instance home doesn't exist or isn't a folder. Check the path you gave `dom doctor`, or create the home with
`dom init <home>`.

<a id="jobs.budget"></a>

## jobs.budget

A scheduled-jobs budget is 0, so every run is blocked. Set the daily and per-run budgets with
**Settings → Setup → Scheduled jobs** or `dom setup <home> jobs`, an amount or `unlimited`.
[Scheduled jobs](reminders-and-assistant.md#scheduled-jobs).

<a id="jobs.paused"></a>

## jobs.paused

Some jobs are paused for setup. Check Jev and web search, then resume them in Today → Jobs.
[Scheduled jobs](reminders-and-assistant.md#scheduled-jobs).

<a id="jobs.prereq"></a>

## jobs.prereq

Scheduled jobs are on but need Jev, a web search route or both, so their runs pause. Set up
[models.triage](#models.triage) and [models.search](#models.search), or run `dom setup <home> jobs`.
[Scheduled jobs](reminders-and-assistant.md#scheduled-jobs).

<a id="jobs.runs"></a>

## jobs.runs

A job's latest run was held or failed, so it didn't reach you. Open Today → Jobs to see why (a held run
shows its text and the reason), then fix what it names or pause the job.
[Scheduled jobs](reminders-and-assistant.md#scheduled-jobs).

<a id="jobs.search"></a>

## jobs.search

Some jobs search the web and no search route is configured. Set one up with **Settings → Setup → Search** or
`dom setup <home> search`. [Scheduled jobs](reminders-and-assistant.md#scheduled-jobs).

<a id="leak-check"></a>

## leak-check

Before a reply goes to a group or a friend, Dom checks it against what that chat may not read, and one check can only
read so much ([Privacy](../concepts/privacy.md)). The detail says how full it is for the chat with the most private
facts, as a percentage. It warns from 80%. Past 100% every checked reply is held, so make room first: forget what no
longer matters, or merge facts that say the same thing ([Memory](../concepts/memory.md)). It also warns when some of
what is private can't be read, or one line of it is too long to check: every checked reply is held then too. Look in
`private/`.

<a id="memory"></a>

## memory

Fails when notes can't be read as UTF-8 or aren't regular files. Warns when notes are over their character limits,
as imported notes often are. Dom trims oversized notes over time, or you can edit them in the dashboard to fix it
now. Check `memory/` and `private/`.

<a id="models"></a>

## models.&lt;role&gt;

One check per configured model route, such as `models.embedding` or `models.drafting`, run with `--online`. A warning
says the route's key isn't set. A failure shows the HTTP status: check the endpoint URL, the model ID and the key.
A refusal under your account's zero data retention policy, or a model with no active endpoint, means you should pick
a model with a ZDR-compliant provider. [Models and providers](models-and-providers.md).

<a id="models.chat"></a>

## models.chat

Dom's chat model failed its one-token test. Check the provider's address, the model ID and `OPENROUTER_API_KEY` (or the
chat provider's key). Change it in **Settings → Setup → Models** or with `dom setup <home> models`.
[Models and providers](models-and-providers.md).

<a id="models.search"></a>

## models.search

Web search failed its test. For SearXNG, HTTP 403 means JSON output is off: enable `formats: [html, json]` in its
`settings.yml`. A warning means the search provider's key isn't set. Change the route in
**Settings → Setup → Search** or with `dom setup <home> search`. [Models and providers](models-and-providers.md).

<a id="search.news"></a>

## search.news

Evening news needs a list of headlines and links. OpenRouter web returns prose, so Dom skips it
for news. Ordinary searches still work. To receive headlines, choose a search provider that
returns a list, such as SearXNG. A fallback can provide the list too. Review the provider's
data policy before adding it, as it will receive your configured place or country. To keep
news off, set `news = false` under `[world]`.

<a id="models.triage"></a>

## models.triage

Jev, the decisions model, failed its test. Jev needs the OpenRouter key, so a warning here means the key isn't set.
Check `OPENROUTER_API_KEY` in **Settings → Setup → Models**. [Models and providers](models-and-providers.md).

<a id="online"></a>

## online

Dom couldn't read `.env` for the online checks. Make `.env` readable as UTF-8 and run `dom doctor <home> --online`
again.

<a id="openrouter.spend"></a>

## openrouter.spend

Reads how much is left under an OpenRouter key's own limit. A warning means nothing is left, so raise the limit in
OpenRouter. If the key couldn't be read, `dom doctor` warns and setup's key check fails: check the key. A key with no limit passes.

<a id="owner"></a>

## owner

Nobody has claimed Dom. Start Dom, then send `/claim <code>` in a private chat with the bot. The code is in
`<home>/.claim`.

<a id="page-previews"></a>

## page pictures

Documents on the dashboard's Files page can show pictures of their pages. That needs Docker on the computer that runs
Dom, and Dom builds what draws them there (about 1 GB, ten minutes the first time on a Raspberry Pi). If setting it up
failed, `dom build-page-images <home>` tries again now and shows why. [Dashboard](dashboard.md).

<a id="plugin.sandbox"></a>

## plugin.sandbox

The plugin isolation self-test failed or couldn't run. Install Bubblewrap and check that your Linux kernel allows
unprivileged user namespaces. Expected on macOS. [Plugin tutorial](../plugins/README.md).

<a id="secrets"></a>

## secrets

A key Dom needs isn't set. The detail names the variables: set them in `.env` or the environment. A fail about
`api_key_env` means a config value holds a key instead of the name of a variable: put the key in `.env` and the
variable's name in `config.toml`.

<a id="self-work"></a>

## self-work

The network guard for self-directed work wasn't verified from inside the sandbox, so tasks are refused. Install the
desktop firewall with `sudo dom desktop-setup <home> --yes`. [Desktop](desktop.md#network-guard).

<a id="selftest"></a>

## selftest

Dom tests himself once a night, while he sleeps and nobody is talking to him (and `dom selftest <home>` does it on
demand), and tells you in your DM only when something is newly broken. He tries every route and feature that is on,
for real, with made-up data: `dom doctor`'s checks (including the plugin sandbox and the plugin network), the chat
model and each fallback, Jev, embeddings, a web search, a made-up picture described, a bundled voice clip
transcribed, a harmless text through the scheduled jobs' output screen, a reminder scheduled and removed, a made-up
fact recalled from layered memory (these two on a throwaway copy, never your real reminders or memory), the dashboard
answering, what the local studio says last failed (**Studio**: skipped when none is set up, it isn't answering or it is
too old to say), and the sandbox's network guard. A check that fails is tried once more before it counts. A run counts every
paid request against about five cents before it makes it, and stops everything at eight minutes; what it didn't get to
shows as skipped, and a failure stays on the list until its check has actually run and passed. If the nightly run
waits for a quiet moment (you are talking, a task is running) it keeps waiting while Dom sleeps; only one self-test
runs at a time, so `dom selftest` says so while the nightly one is going.

The latest run is one line in **Settings → Setup** (tap it for each check that failed or was skipped) and in
`dom doctor`. The detail names what failed: fix it as that check's own section here says (`models.chat`, `models.triage`,
`plugin.sandbox`, `self-work` and the rest), then run `dom selftest <home>` to see it pass. Once it passes you hear
nothing; if it breaks again later you are told again. Dom also knows what is broken, so he doesn't promise anything
that depends on it, until the last run is over two days old (Setup then says so, and he stops going by it). Turn it off with `[selftest] enabled = false`.

<a id="service.oom-policy"></a>

## service.oom-policy

The installed service doesn't have `OOMPolicy=continue`, so a download killed for memory stops Dom. Add it under
`[Service]` with `systemctl --user edit dom.service`, then run `systemctl --user daemon-reload` and
`systemctl --user restart dom.service`. [Raspberry Pi](raspberry-pi.md).

<a id="soul"></a>

## soul

`SOUL.md` must be a readable regular UTF-8 file, not empty and not over its character limit. Fix the file or restore it
from a backup. [Persona and presets](persona-and-presets.md).

<a id="studio"></a>

## studio

The studio isn't set up or didn't answer its health request. Run `dom setup <home> studio` or use
**Settings → Setup → Studio** to choose where it runs and test it. [Studio](studio.md).

<a id="stt"></a>

## stt

Speech-to-text is optional. Set `[stt] base_url` to a speech-to-text server on your network and Dom tries it first for
voice notes, then falls back to `[models.media]`. [Configuration](../reference/configuration.md#speech-to-text).
After a server takes a voice note and never answers, Dom uses the media model first for a minute.
Install `ffmpeg` on the machine Dom runs on: Telegram sends voice notes as Ogg, and Dom converts them to MP3 for media models
that refuse it. The nightly self-test warns when only the fallback works, and fails when nothing can hear a voice note.

If your voice note isn't text yet when Dom answers in your DM, he says he can't listen to it yet. Once the words are in he
answers them in a message of their own, or in his reply to whatever you wrote since. After a restart he asks for the words
again. If they still don't come after two more tries, at least five minutes apart, or there are none on it, he tells you
and asks you to type it. While spending is paused he waits, and six hours after his first reply he lets it go.

<a id="t3"></a>

## t3

The T3 Code bridge isn't set up. Install its service with `dom t3-service <home> --yes`, sign in with
`dom t3-connect <home> --yes`, then check `/t3`. Both commands preview until you add `--yes`.
[T3 Code bridge](t3-code.md).

<a id="telegram.bot-change"></a>

## telegram.bot-change

A chat may have switched Telegram bots, but has too few new messages to be sure. Dom checks again at every start and
sets the old messages aside once the new ones prove it. Nothing to do. [Switch to a new bot token](#switch-to-a-new-bot-token).

<a id="telegram.menu"></a>

## telegram.menu

Fails when Telegram refuses the command menu request: check the token, the owner claim and your connection. Warns when
the owner menu is empty: restart Dom to publish it.

<a id="telegram.privacy"></a>

## telegram.privacy

Group Privacy is on, so Dom sees only replies and mentions in groups. To let him read ordinary group messages, turn
Group Privacy off in BotFather under Bot Settings, or make the bot a group administrator. Do it before adding the bot
to a group, or remove and add it again.

<a id="telegram.token"></a>

## telegram.token

Telegram refused the bot token, or no token is set. Check `TELEGRAM_BOT_TOKEN` in `.env` and your connection to
Telegram, or run `dom setup <home> telegram`. The dashboard never changes the bot token. To use a different bot, see
[Switch to a new bot token](#switch-to-a-new-bot-token).

<a id="timezone"></a>

## timezone

`timezone` in `config.toml` isn't an [IANA time zone](https://www.iana.org/time-zones), such as `Asia/Singapore` or
`UTC`. Fix it there, or run `dom setup <home> basics`.

<a id="video-links"></a>

## video-links

Video links are on but a download tool isn't installed, so Dom reads only titles and captions. Install `yt-dlp` and Deno,
or set `download = false`. [Video links](video-links.md#install-the-tools).

<a id="web"></a>

## web

The `[web]` dashboard settings don't pass. The detail says what is wrong, such as a token under 32 characters or a
token with a bind that isn't this machine. Check `[web]` and make `.env` readable, or run `dom setup <home> dashboard`.
[Dashboard](dashboard.md).

<a id="workspace"></a>

## workspace

The shared workspace is over its size cap, so the desktop refuses new work: delete files in Files. Over 80% of the cap
it warns. A warning about a mount means the folder belongs to another user: change its owner to the desktop's user, or
run Dom as that user. [Desktop](desktop.md#the-shared-workspace).

## Set up by hand

You don't have to use the wizard. Create the home with `dom init ~/dom-home --timezone <your time zone>` and save
the claim code it prints. Copy `.env.example` to `.env`, run `chmod 600 .env`, and set `TELEGRAM_BOT_TOKEN` and
`OPENROUTER_API_KEY` in it. Edit `config.toml` for the time zone, place, spend caps and dashboard, and `SOUL.md` for
Dom's character. Then:

```sh
uv run dom doctor ~/dom-home
uv run dom run ~/dom-home
```

Send `/claim <code>` to the bot in a private chat. Run `dom setup <home>` any time to check or change a part with the
wizard. [Configuration](../reference/configuration.md) lists every key.
