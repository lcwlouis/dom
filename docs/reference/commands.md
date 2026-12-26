# Commands

Use this reference for commands you send to Dom in Telegram and for the local CLI.

## Owner commands

After claiming the bot, send owner commands in the owner DM or on the dashboard's Talk page.
Your Telegram `/` menu starts with `/status`, `/wake`, `/sleep`, `/chats`, `/reminders`, `/proposals` and `/help`.
Approved plugin commands follow. Type any command by name, even if it isn't in the menu.
Telegram also shows the numbered action buttons on command cards.

| Command | What it does |
| --- | --- |
| `/claim <code>` | Claim a new bot from a private chat using the code from `dom init`. |
| `/help` | Groups all commands by topic, including approved plugin commands. Talk leaves out the Telegram-only `/side`. |
| `/status` | Shows presence, unread messages and usage. |
| `/setup` | Shows what is set up and what isn't, as a card that closes itself, with a dashboard link when `web.public_url` is set. It never takes a secret and refuses anything shaped like a key. Change a part in **Settings → Setup**, or with `dom setup <home> <module>`. |
| `/chats` | Lists groups and DMs Dom knows about. |
| `/pending` | Resends pending chat approval prompts. |
| `/wake [chat_id]`, `/sleep [chat_id]` | Changes presence in the owner DM or a specified approved chat. An unqualified `/wake` confirms the wake before catching up. |
| `/preset` | Changes the persona preset for one chat, or for every chat with the "Everywhere" button, which can also be Auto so Dom picks a daily vibe ([presets](../guides/persona-and-presets.md)). A chat's own preset wins. |
| `/fresh`, `/fresh undo` | Starts this chat's window from now: earlier messages leave Dom's prompt, but nothing is deleted and search still finds them. Dom is told the chat was started fresh. `/fresh undo` puts the window back as it was. The dashboard can do the same for any chat: Fresh start in the chat's info on Talk, with Undo after it. |
| `/side [text]` | Sent as a reply, starts a side thread from that message, with what you write after it as its first message. Anyone Dom answers in a chat can use it there. See [Side threads in Telegram](#side-threads-in-telegram). |
| `/proposals` | Shows pending changes with numbered review buttons. Use `/proposals settled` to list settled proposals and delete them. |
| `/reminders` | Lists reminders in your configured time zone, with numbered Cancel and Delete buttons. Use `/reminders all` to include finished or cancelled ones. |
| `/skills` | Lists, retires, restores and deletes skills (`/skills retire <name>`, `/skills restore <name>`, `/skills delete <name>`). |
| `/assistant` | Turns assistant mode on or off (`/assistant on`, `/assistant off`) or shows the mode, both times and when each message was last sent (`/assistant status`). |
| `/stickers` | Adds and removes sticker sets, by short name or share link. |
| `/import` | Starts an owner-reviewed memory import. |
| `/relay <chat> <text>` | For groups only. With `cross_chat_auto_send` on (the default), can send the exact text to an approved group. See [Relays](../guides/groups-and-friends.md#relays). |
| `/export` | Sends a zip of everything Dom remembers: `SOUL.md`, `memory/`, `private/`, skills and presets. Never `.env`, `state.db` or backups; use `dom backup` for a full copy. |
| `/modelchoice` | In the main Telegram DM, ask for the model switch card before the next chat reply. Only **Switch** approves the alternate model. |
| `/tasks` | Lists desktop tasks with numbered buttons to cancel active tasks or delete finished ones. |
| `/ownwork` | Lists self-directed tasks with numbered buttons to cancel active tasks or delete finished ones. |
| `/studio` | Says which kinds of studio media (voice notes, round videos, photos, special videos, profile photo) are available, unavailable for now, or off. |
| `/t3` | Shows T3 Code sign-in, linked machines and audit history ([T3 Code bridge](../guides/t3-code.md)). |
| `/plugins` | Lists, disables (retires) and deletes plugins (`/plugins delete <name>`). |
| `/update` | Shows the newest `vX.Y.Z` release with its changelog and deploys it on your confirmation (see [Deploy on a Raspberry Pi](../guides/update-and-roll-back.md#update-to-a-new-release)). |

## No command needed

In your DM, say what seems off ("why do you keep saying that?", "you've been weird in the climbing group") and Dom
checks that chat's notes and recent messages, explains where it likely comes from and offers note edits for your
approval. Needs `memory_self_edit`; see [Talk it through](../concepts/memory.md#talk-it-through).

## Side threads in Telegram

A side thread is a short conversation off one message, with its own history, so it doesn't push the main chat out of
Dom's window. Reply to a message with `/side` (and, if you like, what you want to say). What happens depends on the
chat:

- **A DM, or a group without topics:** the side thread is a reply chain. Your `/side` message joins it, Dom's first
  answer there replies to it, and any later message that replies to a message in the thread joins it too. A message
  that replies to nothing stays in the main chat. A chain starts from what your `/side` says, so a bare `/side` only
  gets a hint.
- **A private chat with topic mode on** (BotFather): Dom opens a topic named after the message and quotes it there.
  A topic you open yourself is a side thread too. If Telegram refuses the topic, it is a reply chain instead.
- **A forum group:** Dom says to start a topic, and doesn't open one himself.

Dom still sees the main chat's latest lines while he answers in a side thread, and leaves one line on where it stands
for the main chat's turns. Nothing from a side thread reaches another chat. In a group or a friend's DM that line
never quotes the chat, and a message from your private scope never names or opens a thread there. Side threads show
on the dashboard too ([Side threads](dashboard.md#side-threads)).

## Menu cards

The owner cards with a Close button (`/status`, `/chats`, `/preset`, `/plugins`,
`/proposals`, `/reminders` and the like) delete themselves `menu_card_minutes` (default
45, `0` keeps them) after they were sent. Dom records each card in its database, checks
once a minute and at startup, so a restart forgets none. Telegram will not delete a
message older than 48 hours, so a card that old only loses its buttons.

## Local CLI

Run `uv run dom --help` from the checkout for the command list, or add `--help` after a command to see its options.
Run commands in the Dom app environment. Here `<home>` is the path to your home folder, such as `~/dom-home`.

| Command | Use |
| --- | --- |
| `dom init <home>` | Create a home and claim code. Use `--timezone` to set the time zone. |
| `dom run <home>` | Run the Telegram bot. |
| `dom doctor <home>` | Check configuration and health. Add `--online` to contact Telegram and model providers. |
| `dom selftest <home>` | Try every route and feature that is on with made-up data, print each result and store the run (Dom does the same every night, and tells you only about something newly broken). Spends a few cents; exits 1 when something failed. See [troubleshooting](../guides/troubleshooting.md#selftest). |
| `dom setup <home> [module]` | [Guided setup](#dom-setup), in the terminal or with `--web` in your browser. Add a module name to configure one part, such as `studio` for [where the studio runs](../guides/studio.md#choose-where-the-studio-runs). |
| `dom dashboard-link <home>` | Print a one-time sign-in link for the dashboard on this machine ([details](#dom-dashboard-link)). |
| `dom install-service <home>` | Preview systemd user units. Add `--yes` to install and start them. |
| `dom deploy <home> <tag>` | Deploy a tagged release in the [Pi service layout](../guides/update-and-roll-back.md). |
| `dom backup <home>` and `dom restore <archive> <home>` | Archive the home and database or restore into an empty home. |
| `dom rotate-key <home>` | Rotate the master key and re-encrypt stored secrets while Dom is stopped. |
| `dom desktop-setup <home>` and `dom desktop-check <home> <lan_address>` | Preview, apply or check the [desktop network](../guides/desktop.md). |
| `dom t3-connect <home>` and `dom t3-service <home>` | Sign in to [T3 Code](../guides/t3-code.md) or install its systemd user unit. Both preview by default. |
| `dom t3-update <home> [--version X] [--yes]` | Update the T3 Code service: install beside, back up its state, switch, health-check, and roll back on failure (default version: the newest one at least 7 days old) ([Updates](../guides/t3-code.md#updates)). Previews by default. |
| `dom rebuild-index <home>` | Rebuild the graph index from notes and messages. |
| `dom build-page-images <home>` | Build what draws [document pages](../guides/dashboard.md#documents-on-the-files-page) now, instead of in the background. Needs Docker. |
| `dom memory migrate <home>` | Count where every line of the notes would go in [layered memory](../concepts/memory.md#layered-memory), read-only (the default, or `--dry-run`). `--apply`, with Dom stopped and `[memory] layered = true`, backs up `state.db` and the notes, then moves them over once. |
| `dom memory requeue-import <home>` | Count approved imports still waiting to be filed. `--apply` backs up and requeues eligible facts. |
| `dom import-v2 <old_workspace> <home> --owner-id <id>` | Import a V2 workspace. |
| `dom bench tailor <home>` | From a checkout: try reply hints on the chat model on your network and print what to add to `config.toml` if one helps ([tune the replies](../guides/models-and-providers.md#tune-the-chat-models-replies)). Changes nothing. |
| `dom eval tone --home <home>` and `dom eval pairs --home <home> --out <file>` | Inspect reply style or write a set of reply comparisons inside the home. |

### `dom setup`

`dom setup <home> [module] [options]` walks the setup steps from [the quick start](../getting-started/quick-start.md#set-up-dom),
creating the home when the folder is missing or empty. On a claimed home with no module it prints each part's status and
asks which to change. The modules are `telegram`, `models`, `basics`, `persona`, `spend`, `dashboard`, `backups`,
`search`, `google`, `studio` and `jobs`. **Settings → Setup** in the dashboard runs the same steps.

| Option | What it does |
| --- | --- |
| `--web` | Set up in your browser, then start Dom in the same process. Opens a page on this machine only with a one-time sign-in link. It takes no module, `--offline`, `--studio`, `--studio-url` or `--new-claim-code`, and refuses while Dom runs from the home. `dom run <home>` on a brand-new home does the same. |
| `--lan [ADDRESS]` | With `--web`: serve the page over HTTPS on one private or Tailscale address of this machine, for 30 minutes. The certificate is self-signed and its SHA-256 fingerprint is printed. Needs a terminal and a typed `yes`. See [Setup mode](../guides/troubleshooting.md#setup-mode). |
| `--offline` | Skip the live checks and save values untested. |
| `--new-claim-code` | Replace `.claim` while the home is unclaimed. Never after a claim. |
| `--studio local\|cloud\|apis`, `--studio-url <address>` | Answer the studio's questions up front ([Choose where the studio runs](../guides/studio.md#choose-where-the-studio-runs)). |

### `dom dashboard-link`

`dom dashboard-link <home>` prints a fresh one-time sign-in link, `http://127.0.0.1:<port>/app/login#c=<code>`. It works
once and expires in 10 minutes. Use it for setup mode, or for a dashboard that has only a token and listens on this
machine, where it sets a 14-day browser cookie. It prints nothing for a dashboard behind Cloudflare Access and says so. A new link replaces any unused earlier one. On a configured home whose dashboard is off it exits with an error and points to `dom setup <home> dashboard`. The cookie lasts 14 days and is renewed while you use it.
Over SSH it also prints the `ssh -L` line to run on your own computer. See the [dashboard guide](../guides/dashboard.md#this-machine-only).
