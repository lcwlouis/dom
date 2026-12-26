# Dashboard reference

Use the dashboard to talk to Dom, see what needs a decision and manage the home. Follow the
[dashboard guide](../guides/dashboard.md) to enable it, and see [Your first day](../getting-started/first-day.md#see-what-is-set-up) for **Settings → Setup**.

The dashboard opens on **Chat**. The sidebar on a desktop, and the menu on a phone, have four destinations. Each one
has its pages as tabs under its header.

| Destination | Pages | What you find there |
| --- | --- | --- |
| **Chat** | **Talk**, **All chats** | Talk is every chat Dom is in, one at a time: your DM first, the same private conversation you have with Dom in Telegram, with turn details available. Each chat's settings are in its info. All chats lists every chat with its last line, the vibe everywhere, chats Dom can't reach and sticker sets. |
| **Today** | **Today**, **Tasks**, **Reminders**, **Jobs**, **Between chats**, **Own work** | Presence, today's vibe, goals and recent activity, then what Dom is doing for you: desktop tasks, reminders, scheduled jobs, who asked for you in another chat and what became of it (with your rules for pings), his own work and skills. |
| **Library** | **Memory**, **Review**, **World**, **Briefs**, **Files**, **Media** | Notes and persona, edits and imports to review, Dom's routines and places, the briefs he wrote, the shared workspace and the projects he builds (read-only, with their recent commits and checks), and saved media and exports. With [layered memory](../concepts/memory.md#layered-memory) on, **Inbox** takes Review's place and **Dom's life** takes World's. On a phone, Briefs, Files and Media sit behind **More**. |
| **Settings** | **Settings**, **Setup**, **Access**, **Plugins**, **Spend**, **Usage**, **Activities**, **Carried history**, **Context**, **Turn log** | Models, providers, permissions and services; the setup checklist, with the wizard for each part; saved logins and approvals history; plugins and spend; what other chats may know about you, where enabled; and the turn log. |
| **Waiting for you** | | Pending decisions across chats, memory and tasks, at the foot of the sidebar and the top of the phone menu. |

Dom's status is on every page. A pill under his name in the sidebar says what he is doing in his own words: typing
or replying in a chat, on the desktop, running a scheduled job, how many things need you, or whether he's online,
asleep or away and until when. On a phone, and when the sidebar is folded, the pill is in the top bar. Tap it to open
the page it is about: the chat Dom is replying in, Tasks, Jobs, Waiting for you or Today. The Orbit logo takes a matching pose:
a small screen rides its ring on the desktop, a small clock during a scheduled job; it turns faster while he replies,
dims to a crescent while he sleeps, and shows an amber dot when something waits for you. The pill always says the same
in words, and with reduced motion on the Orbit stays still.

## Your day

Open **Today** for the current day or switch the schedule to **Tomorrow**. Times use Dom's time zone.
An event and its linked reminder share a row. **Waiting for you** takes you to the decision or task that needs
you. An overdue item stays visible even if the calendar or another service cannot be reached.

**Connections** lets you show or hide each optional source. You can add [travel emails](../guides/google.md#travel-email-on-today),
[Google Tasks and shared calendars](../guides/google.md#tasks-and-shared-calendars-on-today), and
[GitHub, Home Assistant and Proxmox](../guides/today-services.md). Work and home summaries expand below the schedule.
The refresh button checks the calendar and enabled connections. A partial result means some items could be missing.
These dashboard reads never give a group access to your accounts.

## What Today reads about your day

`/api/home` carries your day, for your dashboard sign-in only, in `day`. It is put together from what Dom already
holds: reading it calls no model and no service, and changes nothing.

| Field | What it holds |
| --- | --- |
| `zone`, `weather` | Your timezone, and the last weather line Dom fetched (empty when there is none or it is stale). |
| `items` | Overdue reminders and those due by the end of tomorrow, goal target dates up to tomorrow (past ones are overdue), goal check-ins due by then, and messages waiting out their undo window. |
| `handoffs` | Desktop tasks stopped for you, then everything that needs your decision, named by kind without its text or anyone's name. |
| `attention` | Faults Dom already knows about: Google needs reconnecting, the memory check failed, a critical reminder can't be delivered, or part of the list is missing. |

Each item has `id`, `kind` (`reminder`, `checkin`, `target` or `sending`), `at` (with its offset), `all_day`, `title`,
`href`, `state` (`overdue`, `now` or `upcoming`) and, where it has them, `end` and `event_key`. At most 100 overdue
reminders and 100 ahead are listed.

Google Calendar stays a separate request, `/api/home/calendar`, so a slow Google never holds up the page. Its `status`
is `ok`, `partial`, `failed`, `off` or `disconnected`, and `more` says it left events out. Ask with `limit` above 3
(up to 20) to include what is already in progress. An event and the reminder Dom set as its nudge carry the same
`event_key`. Copies of a single invitation across calendars use the same `occurrence_key` for that time slot.

`/api/today/sources` lists the connection settings locally. Each request for `/api/today/feed` reads one enabled
source using the revision shown in the list. A changed account, permission or choice invalidates that revision.
Google results can be reused in memory for up to a minute. The dashboard stops starting new Google reads once
36 of the last minute's 60 calls have been used, leaving capacity for Dom's other work.

## Talk and your chats

Talk opens on your DM, the conversation you have with Dom in Telegram. What you write there goes to Telegram too, and
it can carry a photo or a file. The conversation's title is the chat switcher: tap it to see every chat, with your DM
first and then the most recent, each with its last line, when it came and how many messages Dom hasn't read. Pick one
to open it in place; Back returns to the chat before. **All chats** at the bottom of the switcher opens the overview.

In a group or a friend's DM you read along, one line a message, as Dom reads it. The composer there adds a note that
only Dom sees, on his next turn in that chat. Nothing you type in the conversation goes to that chat.

Each chat has its info: beside the conversation on a wide screen, or behind **Chat info** (ⓘ) on a phone.

- **Your DM** starts with Dom right now: his presence and activity, what waits for your yes or no, and his desktop task.
- **Every chat** has Dom's presence there, with Wake Dom or Send to sleep; its vibe (a preset of its own, or the same
  as everywhere); its personality sliders, with Reset to default; the media it has used and has left; a fresh start
  with undo; and a link to its turn log.
- **A group** adds **Leave group**.

The **Trace** switch in the conversation's bar lays each turn's full audit between the messages, in any chat.

### Side threads

Point at a message in your DM (on a phone, tap the faint icon beside it) and choose **Start a side thread from this
message** to talk about it without derailing the chat. The thread opens beside the conversation on a wide screen, and
in its place on a phone, with the message it started from on top. It exists once you send its first message, which
goes to Telegram as a reply to that message; Dom answers in the same reply chain.

A side thread has its own short history. Dom still sees the main chat's latest lines while he answers there, and
leaves one line on where the thread stands. That line shows under the message the thread started from, and the main
chat's turns read it, so Dom can bring the outcome up. Nothing from a side thread reaches another chat. In a group or a
friend's DM, a side thread reads one line a message, like its chat. Side threads started in Telegram with `/side`, and
topics of a private chat, show here the same way ([Side threads in Telegram](commands.md#side-threads-in-telegram)).

**All chats** (`/app/chats`) lists every chat, and keeps what belongs to no single chat: the vibe everywhere, chats
Dom can no longer reach (with their history, Hide and Forget) and sticker sets.

## Addresses

Today is at `/app/today` and Talk at `/app`. A chat has its own address, `/app?chat=…`, so a search hit, the status
pill and Carried history open that chat. A side thread adds `thread=…` (or `side=…` for one about to start from a
message), so Back closes it. Old links still land: `/app/talk` opens Talk, and an `/app/chats` link that
names a chat, a trace or a turn (`?chat=`, `?trace=`, `?turn=`) opens that chat in Talk. Every other page keeps its
address, so links in Telegram messages and older bookmarks still open it.

Use dashboard search to find messages, notes and other items. Meaning search needs a configured embedding
model. See the [configuration reference](configuration.md#models).

Three pages sit outside the menu:

- **Search** (`/app/search`): the search box's results over chats, memory, briefs, artifacts, reminders, tasks,
  skills and plugins, with `mode=meaning` for meaning instead of keywords. Artifacts match by the words in their title in
  both modes, and a result opens the current version.
- **Waiting for you** (`/app/waiting`): everything Dom won't do until you say so, secret requests included.
- **Enter secret** (`/app/secret`): the secure entry form a secret card links to. Its one-time token travels in the
  link's `#` part, so it never reaches a server log, and the page removes it from the address bar at once. If
  Cloudflare Access asked you to sign in first and the link lost that part, open the request from **Waiting for you**.
