# Side threads

Status: proposal, 8 Dec 2026. The owner decided on 5 Dec that side threads go everywhere: on the merged chat page of
the dashboard and in Telegram. PR A (v0.10.0) builds the table, the turn and the dashboard; PR B (v0.10.1) builds
Telegram.

## What a side thread is

A short conversation started from one message of a chat ("wait, about that restaurant…"). It has its own history,
so it doesn't push the main chat out of Dom's window, and Dom still knows what the main chat is about while he
answers in it. When it settles, one line about where it stands flows back to the main chat, so the main chat isn't
cut off from what was decided.

A side thread belongs to exactly one chat, and starts from one message in that chat, its *anchor*. It never crosses
chats.

## Data model

Messages already carry `thread_id`: the Telegram forum topic a message belongs to (0020). Dom's dispatcher, window,
read marks, catch-up and restarts are already kept per `(chat_id, thread_id)`, so a turn in one topic never reads or
restarts another. A side thread reuses that column and that machinery instead of growing a parallel one.

- **Reply-chain side threads** get a negative `thread_id`, allocated per chat (-1, -2, …). Telegram never sees it:
  everything that talks to Telegram sends no `message_thread_id` for a negative id (`side_threads.telegram_thread`).
  Telegram ids are positive, so the two can't collide.
- **Topic side threads** (PR B, private chats with forum topic mode on) keep the topic's own positive
  `message_thread_id`, as forum topics do today.

A new table holds what a side thread is beyond its messages (migration 0064, version 65; the number is final when
it merges). `dom/side_threads.py` owns it: free functions over the store's connection.

| column | meaning |
|---|---|
| `chat_id`, `thread_id` | the key; `thread_id` is what its messages carry |
| `kind` | `replies` (a reply chain) or `topic` (a Telegram topic in a private chat) |
| `anchor_msg_id` | the main-chat message it started from (Telegram message id), or null for a topic opened in Telegram |
| `title` | a short name: the start of the anchor, or the topic's name |
| `summary`, `summary_at` | the one line that flows back to the main chat (below) |
| `origin` | `dashboard` or `telegram` |
| `created_at` | when it started; its last activity is its newest message's |

The main chat is every message whose `thread_id` is not a side thread. For the main chat of a non-forum chat that is
`thread_id IS NULL`, exactly the window it reads today.

## Context: a side-thread turn and a main-chat turn

| | main-chat turn | side-thread turn |
|---|---|---|
| window | main messages and the chat's events (as today) | the side thread's own messages and the chat's events, with its own trim state (`window:<chat>:<thread>`) |
| turn note | as today, plus **Side threads here** (below) | as today, plus **This side thread**: its title, the anchor message, and the main chat's last 6 messages, one line each |
| asked for | as today | `"side_summary"`: one line on where the thread stands |
| sent | to the chat | to the chat, the first bubble replying in the chain (or into the topic) |

The extra lines go in the turn note, the uncached tail, so the cached prefix holds. Every quoted line is escaped and
cut to one line of 200 characters, and the block says it is the chat's own messages, quoted for context.

**Side threads here** lists up to 3 side threads of this chat with a summary written in the last 3 days, newest first:
`- "Dinner on Friday" (from message 812): booked Rosa's for 8pm, Sam still to confirm`. It tells Dom that what was said
there stays there and that he can bring a thread's outcome up when it matters.

## How the outcome flows back

Each side-thread turn may add `"side_summary"` to its JSON answer, the same way a group turn adds `"elsewhere"`. It is
optional and a wrongly typed one is dropped, never a repair round. Dom's latest line replaces the stored one. It shows:

- in the main chat's turn note (above), and nowhere else Dom reads;
- on the dashboard, beside the thread's chip under its anchor.

Nothing is posted into the main chat. A one-line summary costs no extra model call.

## Privacy

- A side thread's context comes from its own chat only: its messages, its chat's events and its chat's main window.
  No block in a side-thread turn reads another chat.
- Its summary surfaces only in that same chat's main-chat turns. It never reaches the owner's DM, another group, the
  mind's list of happenings or the Between chats pipeline. (The turn's own `"elsewhere"` line in a group or a
  friend's DM works as it does for any turn there, under the same filters.)
- The leak check, PAC and every other screen run on side-thread turns as they do on main ones: a side thread is the
  same chat, with the same scope.
- A fresh start hides a side thread's past the way it hides the main chat's: no main line, anchor, name or summary
  from before it reaches a turn.
- Before PR B lets a group start one: the anchor is read through the private-scope filter, a thread's name never
  comes from the script of media Dom made, and `side_summary` passes the same fact filter as `"elsewhere"`.
- On the dashboard, a side thread is shown the way its chat is: the owner's DM in full, any other chat one line a
  message. Only the owner's DM can be written to; elsewhere a side thread is read-only there.

## Dashboard (PR A)

On the merged chat page:

- Every message in the owner's DM offers **Side thread** (on hover or focus, and a tap target on a phone). It opens
  the thread panel with the message as its anchor; the thread exists once the first message is sent.
- Under an anchor, a chip: `↳ Dinner on Friday · 4` with its summary as the hint. It opens the thread.
- The panel: on a wide screen it sits beside the conversation in place of the chat info; on a phone it takes the
  conversation's place, with a back button. The address says which (`?thread=<id>`, or `?side=<message id>` before
  the first send), so Back and links work.
- The main conversation leaves side-thread messages out.
- A message written in the panel goes to the owner's DM as a reply to the thread's newest message (so Telegram shows
  the chain), recorded with the thread's id. Dom's answer arrives in the panel.

API: `GET /api/talk?thread=<id>` (the thread's messages, its anchor and summary), `side_threads` on every
`GET /api/talk` page (for the chips), and `thread` or `side_from` on `POST /api/talk/send`.

## Telegram (PR B)

What the Bot API offers, checked against the official docs (Bot API 10.5, 22 Nov 2026; Dom's aiogram speaks 10.4):

- **Forum topics in private chats** exist since 9.3: `message_thread_id` and `is_topic_message` on private messages
  "with forum topic mode enabled", and `sendMessage` takes `message_thread_id` in "private chats of bots with forum
  topic mode enabled". `createForumTopic` works in private chats since 9.4. The mode is a bot-wide setting (BotFather,
  or `setMySettings` since 10.5); `getMe` reports it as `has_topics_enabled`, and `allows_users_to_create_topics`
  says whether users may open topics themselves.
- **Forum supergroups** have topics; creating one needs the `can_manage_topics` admin right.
- **Basic groups and non-forum supergroups** have no threads: `message_thread_id` is documented for forum supergroups
  and topic-mode private chats only. Replies (`reply_parameters`, 7.0+) work in every chat type.

So, per chat type:

| chat | side thread lives as | how it starts |
|---|---|---|
| private, topic mode off (the default) | a reply chain | reply to a message with `/side` (and, optionally, what you want to say) |
| private, topic mode on | a topic | open a topic (when users may), or reply to a message with `/side`: Dom opens a topic named after it and quotes the message there |
| basic group, non-forum supergroup | a reply chain | reply to a message with `/side` |
| forum supergroup | its topics, as today | `/side` answers that a topic is the way here; Dom doesn't open topics in other people's groups |
| channel | not supported | Dom doesn't answer in channels |

A reply chain: the `/side` message joins the new thread, Dom's first bubble in the thread replies to the message it
answers, and **any later message that replies to a message in the thread joins it**. A message that replies to
nothing, or to a main-chat message, is in the main chat, as before. That is the fallback's limit: someone who answers
in the thread without replying lands in the main chat.

Reply chains are not offered inside forum topics, because a message there would need two thread ids (the topic's,
to be sent there, and the side thread's).

Anyone Dom answers in a chat may start a side thread there. Starting one is not an answer from Dom in itself: the
turn that follows decides, by the chat's usual rules, whether he says anything.

## Not in v0.10

Closing, renaming or deleting a side thread; Dom starting one on his own (Muse doesn't either); a list of every side
thread on the All chats page; side threads from a dashboard note in another chat.
