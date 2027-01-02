# How Dom works

Dom does two kinds of work. A **turn** answers a message in one chat. **Background work** runs between turns: notes,
the nightly journal, reading of his own, and the things he starts on his own in other chats. Each page linked below
has the details; this one shows how the parts fit.

## A turn

1. **Receive.** Dom records the message and checks the chat. A new group or a stranger's DM starts pending until you
   approve it, and an approved chat is online, offline or asleep ([Groups and friends](../guides/groups-and-friends.md)).
   A pasted key or token is never read or kept ([Security](security.md#pasted-keys-and-tokens)).
2. **Decide.** One small call to Jev, the decisions model, picks how hard the reply should think: off for small
   talk, light for a lookup or a tool, deep only for a hard question
   ([Adaptive reasoning effort](../reference/providers.md#adaptive-reasoning-effort-auto)). It also judges whether
   Dom should reply, only react or stay quiet, and in a group or a friend's DM whether someone there is trying to
   reach you ([When someone asks for you](../guides/groups-and-friends.md#when-someone-asks-for-you)). In a group,
   once he has had his say he leaves the point to the people
   ([One point](../guides/groups-and-friends.md#one-point-then-he-leaves-it-to-you)). When someone
   speaks to him directly, his share of the talk and your "keep quiet here" don't hold him back, so he nearly always
   answers. In your DM an offline Dom answers after the short wait before his turn, not when his offline stretch
   ends, and in a group whose offline stretch has already ended a new message brings him back at once. When the answer
   will take a while, `[dispatch] first_beat` lets him show he is there first: a reaction on
   your message with the emoji that fits it, never twice within 90 seconds and never on a quick answer. Only DMs get
   one: a group's reply is checked for leaks first, so nothing public goes out before it. The reaction is dropped if the
   chat is no longer approved, Dom has gone to sleep, a newer message came, or Telegram has not taken it within a
   second of the reply being ready.
3. **Compose.** The chat model writes the reply from the persona and the chat's preset, the chat's recent messages
   (its *window*) and the memory that chat may see ([Memory](memory.md)). In a side thread, the window is the thread's
   own short history plus the main chat's latest lines ([Side threads](../guides/side-threads.md)). By default the owner's DM has a lane of its own
   (`[dispatch] fast_lane`), so it never waits behind a long turn elsewhere.
4. **Act.** Tools depend on the chat and your settings. Anything that leaves the conversation (a message to another
   chat, a calendar event, a desktop task, a booking) either goes on a card for your tap, goes with an undo window, or
   uses an allowance you made earlier ([Security](security.md#chat-access-and-approvals)). Once a reply has read
   anything written outside the conversation, code makes those actions ask you
   ([Outside content](privacy.md#outside-content)).
5. **Check and send.** Claims of work done, and [promises about later](../guides/reminders-and-assistant.md#promises-about-later),
   are held against what the tools really did. Style checks and the privacy check run on the finished text. The privacy check can hold a
   reply that seems to reveal something from another chat ([The privacy check](privacy.md#the-privacy-check)). Then
   Telegram delivers it. With `[dispatch] think_more` on, a quick answer can get a follow-up once Dom has thought it
   over ([Answer now, think more](../reference/providers.md#answer-now-think-more-dispatch-think_more)).

**Settings → Turn log** shows what every turn did: the decision, the model and effort, tools, checks, cost and time.

## Between turns

- **Notes.** After a conversation, the memory pass reads the new messages and files what is worth keeping weeks from
  now, about the people, groups, places and plans it concerns ([Memory](memory.md),
  [Memory files](../reference/memory-files.md)). With layered memory, overnight upkeep ages out dated plans and keeps
  what is always in mind near its budget. The memory doctor proposes fixes to notes that look wrong, for your yes.
- **Dom's own life.** Each night he writes a journal entry, updates his own interests note from what he read and the
  group chats, and may offer you a few things he noticed. Own work lets him read up on something by himself, and build
  nights let him build on his own projects, each only after your yes ([Dom's own life](../guides/doms-own-life.md)).
- **Between chats.** When someone asks for you, Dom pings you in your DM and can pass your answer back. With
  follow-ups on, he checks back on something a person told him, in the chat where they said it or, for a job interview
  or exam said in a group, in their own DM after your preview, and he notices news
  from a group that someone who missed it would want to hear. All three start in shadow, where he only logs what he
  would have done ([Between chats](../guides/between-chats.md)).
- **Starting a conversation.** Openers, reminders, assistant mode and scheduled jobs send messages at a time rather
  than in answer to one ([Reminders and assistant mode](../guides/reminders-and-assistant.md)). Openers and
  follow-ups outside your DM share one daily budget. Follow-ups keep out of the quiet hours you set; openers keep
  their own gaps after a chat's last message, wait while Dom is asleep, and in a group wait for an hour the group
  usually talks unless there is a plan to mention ([When Dom texts first](../guides/between-chats.md#when-dom-texts-first)).
- **Plugins and builds.** Dom can build small projects and plugins for you in a sandbox. You review and approve each
  plugin version before it runs ([Plugins](../plugins/README.md), [Builds](../guides/desktop.md#builds-on-doms-projects)).

Background work counts toward the [spend limits](../guides/spend-limits.md). When the daily cap is reached,
friends' and groups' chats and their background work pause until the next day. When the monthly cap is reached, all
background work pauses too, yours included (notes, journal, reflection), until the next month. Your own DM keeps going
unless you set `cap_owner_dm`.

## Where to look

- **Today** shows Dom's presence, what is waiting for you and **Between chats**.
- **Library** holds his memory (Memory, Inbox, Dom's life), briefs, files and media.
- **Settings** holds models, permissions and allowances (Access), plugins, spend, **Context** (what each chat's prompt
  holds) and the **Turn log**.

See the [dashboard reference](../reference/dashboard.md) for every page.
