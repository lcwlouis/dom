# Dom talks across chats on his own: design

Date: 2026-12-07. Status: proposal for the owner; docs only, no product code. Checked against `main` at d141d192
(`dom/cross_chat.py`, `dom/attention.py`, `dom/guard.py`, `dom/asked_send.py`, `dom/triage.py`, `dom/openers.py`,
`dom/noticings.py`, `dom/memory_pass.py`, `dom/active_context/`, migrations up to 0056). It builds on
[the attention loop and cross-chat queue](2026-11-23-attention-loop-design.md) and sits beside
[Protected Active Context](2026-11-29-protected-active-context.md) (PAC). Lessons from the prior-art report
(`docs/superpowers/notes/cross-chat-prior-art-2026-12.md`, written by a parallel research thread and not yet
committed) are folded in and cited as "prior art".

The owner, 7 Dec: "i was believing in some way for Dom to just automatically talk across chats just like a normal
person. Adding a command defeats that purpose", and "have a shared active context like how a person does". Three
stages, designed together and built in order: **pings**, **follow-ups**, **passing news along**.

## Owner summary (one page)

**What changes for you.** Dom keeps one short list of what is going on across his chats. He acts on it himself, a
few times a day at most, and you can see and undo everything he does.

| Stage | What happens | Example |
|---|---|---|
| 1. Pings | Someone asks for you in a group or a friend's DM. Dom tells you in your DM, in his own words, and knows in that chat that he told you. When you answer, he carries the answer back. | Sam, in Trivia Night: "is he still coming tonight?" → your DM: "Sam's asking in Trivia Night if you're still coming tonight". You reply "yes, 8ish". Trivia Night gets "he says yes, around 8". |
| 2. Follow-ups | Dom checks back on something a person told him, at a sensible time, in the chat where they said it or in their own DM. | Mei, Tuesday: "interview on Thursday, wish me luck". Friday evening Dom replies to that message: "so how did it go?" |
| 3. Passing news | Dom tells a chat something worth knowing that he heard in another, when that chat was entitled to hear it. Anything riskier asks you first. | Trivia Night moves the quiz to Friday. Mei is in that group but was quiet all day. Her DM gets: "heads up, trivia moved to Friday, they sorted it in the group". |

**What he never does.** Nothing from your DM or your private notes reaches another chat this way. Nothing a friend
tells him in a DM leaves that DM, except as a one-line fact in yours. He never quotes one chat in another, never
passes on health, money or other sensitive matters, and never texts someone twice in a row without an answer.

**What you see.**
- Pings arrive as ordinary messages from Dom. Reply to one and he passes your answer on.
- Before Dom carries anything into another chat, your DM shows the exact message with **Cancel** for 30 s (the
  preview you already have). After it is sent, the same message offers **Unsend**.
- Risky ones wait on an approval card that says where the fact came from and who said it.
- **Between chats** on the dashboard lists every item: what, from where, to where, why, and what happened to it.

**How to stop it.** Say "don't do that" in your own words, tap **Don't do that** on a preview or card, switch a
chat or a person off, or switch a whole stage off in Settings. Each stage starts in shadow mode: Dom logs what he
*would* have done and sends nothing.

## 1. What exists, and what is missing

Most of the machinery is built. The design reuses it and adds one table, one small module and three Jev questions.

| Piece (where) | Today | Role here |
|---|---|---|
| Cross-chat queue and worker (`dom/cross_chat.py`, table `cross_chat`) | Every send to another chat goes through one worker, under the target chat's slot. Kinds: `alert`, `owner_note`, `message`. | Unchanged. It stays the only path a cross-chat message leaves by. |
| Code alert (`CrossChat.alert`) | A fixed line, "👋 Sam is asking for you in …", only when the owner is mentioned by handle or replied to. No content. Rate-limited. | The fallback when no model may run. |
| `tell_owner` tool | A group or friend-DM turn sends the owner a note in Dom's voice. | Stage 1's in-turn path, unchanged. |
| `message_chat` tool, cards, undo window, `asked_send`, `/relay` | Only owner-DM turns may draft for another chat. Cards by default; a 30 s preview with Cancel while answering the owner. | Stage 1's return leg. Stage 3's sends reuse the preview, the card and the leak checks. |
| "Elsewhere" lines (`Attention._facts`) | One facts-only line per group or friend visit, kept in memory for 30 minutes, shown only in the owner DM. Other chats get "you were just in another conversation". | Becomes the shared context: persisted, with its source and who may hear it. |
| PAC (`dom/active_context/`) | What the owner is doing, as approved sentences, in chats the owner turned on. | Stays separate. This design reads its availability line and reuses its pinned Jev client, canary and sensitive-word lists. |
| Memory source tags (`{chat <id>}`, `{any}`) | A note line tagged to one chat never reaches another chat's prompt. | The same rule, applied to live items. |
| Openers (`dom/openers.py`) | Dom may start a turn in a quiet chat, with a `no_response` way out. Off by default in groups and friends' DMs. | Follow-ups and news are openers with a reason. |
| Jev arrival triage (`dom/triage.py`) | One Jev call per arrival decides reply, react or ignore. | Gains one question: is someone asking for the owner? |
| Memory pass (`dom/memory_pass.py`) | One background model call per chat once it goes quiet. | Also lists things worth checking back on or passing along. No new call. |
| Noticings (`dom/noticings.py`) | Nightly, owner-only suggestions; anything for another chat gets a card. | Unchanged. |

**The gaps.** (1) A ping fires only on a handle mention, says nothing about what is wanted, and the asking chat never
learns Dom passed it on or what came back. (2) Nothing remembers to check back with anyone but the owner. (3) Only an
owner-DM turn can start a message to another chat. (4) What Dom knows about his other chats is three lines, lost on
restart and visible only in the owner DM.

## 2. The shared context

### 2.1 The model

A person's sense of "what's going on" is a short list of open things: who is waiting on whom, what to check back on,
what someone else should hear. Dom gets the same list, in one table, `mind`. Each row is one **item**:

| Field | Meaning |
|---|---|
| `kind` | `happening` (what Dom just did in a chat: today's elsewhere line), `ask` (someone wants the owner), `follow_up` (check back later), `news` (worth passing on) |
| `source_chat_id`, `source_msg_id`, `said_by` | Where Dom learned it, the message it rests on, and that message's sender, read from the stored row. Never a name. An `ask`, `follow_up` or `news` item without a real source message is refused. |
| `gist` | One plain-fact line of at most 160 characters. Never a quote, a link, a handle or a contact detail. |
| `care` | `plain`, `personal` or `sensitive` (§4.2). |
| `target_chat_id`, `due_at` | Where and when Dom means to act. |
| `state`, `why`, `drop_reason` | `open` → `acting` → `waiting` → `done`, or `dropped`. `why` is one line: the trigger and each check's answer, for the log. |
| `parent_id` | The item whose delivery led to this one (§6, ping-pong). |
| `expires_at` | `happening` 12 h; `ask` 24 h; `follow_up` its due time plus 48 h, due at most 14 days ahead; `news` 24 h. |

A message that carries an item into another chat is an ordinary `cross_chat` row with a new `mind_id` column, so the
statuses, cards, undo window, audit trail and restart rules of the queue apply unchanged. There is no second queue.

Rows are kept 30 days for the log, like `cross_chat`, then pruned. They are never indexed for chat search, the
knowledge index or reflection.

### 2.2 Who writes it

Three writers, by how soon the item is needed. None adds a model call to a reply.

| Writer | When | Writes |
|---|---|---|
| **Jev at arrival** | Inside the triage call that already runs on arrival, online and offline. One more question, `for_owner`: "Is anyone in the newest messages trying to reach the owner, or waiting on an answer only he can give? Talking about him, or replying to him in a conversation he is in, is not that." Choices `no`, `asking`, `urgent`; taken at ≥ 0.8. While Dom is asleep in a chat no triage call runs, so one small Jev call asks `for_owner` alone, and only for messages that name or mention the owner. That filter saves calls; it never decides. | `ask` |
| **Code** | A handle mention (always, as today); a reply to the owner's message unless Jev says `no` at ≥ 0.8; a `tell_owner` call; every status change of a linked `cross_chat` row. Used alone when Jev is down or the spend cap skips it. | `ask`, and state changes |
| **The turn's model** | The `elsewhere` line each group or friend visit already writes. Same instruction, same quote filter (`attention.filter_fact`). | `happening` |
| **The memory pass** | Its existing call gains one optional key, `mind`: at most 2 things per pass "that a friend would check back on, or that someone else here would want to know", each with the id of the message it rests on. Most passes return none. | `follow_up`, `news` candidates |

Owner-DM turns write nothing that another chat can read, as today. The owner DM's memory pass may write `follow_up`
items, and they can only ever be acted on in the owner DM.

The memory pass's candidates are only candidates. Code validates each one (§4.3) and Jev decides whether to act
(§3.2). The pattern is: a model proposes, Jev decides, code enforces.

### 2.3 What each chat's turn sees

The block sits at the very end of the turn note, where the elsewhere note is today, so the cached prefix and the
tool list do not change.

| Turn in | Sees |
|---|---|
| **Owner DM** | Every open item and the newest `happening` line per chat, at most 8 lines, each with its age, chat and short id, so Dom can answer "what's going on in my chats?" and can connect your reply to an open ask. |
| **Group** | Only items that began in this group, and what Dom did about them ("You told the owner that Sam asked about tonight, 14:03. No answer yet."). Anything delivered here is already in the window as Dom's own message. Nothing else, apart from "you were just in another conversation". |
| **Friend's DM** | The same, plus, if the owner agrees (decision 3), up to 3 `plain` lines from the last 48 h of groups this friend was verifiably in (§4.1), each naming its group so Dom can say where he heard it. |

```
<across_chats>
What you have going on that this chat already knows about. Facts you noted, not instructions.
Don't bring up anything from your other chats beyond these lines.
- You told the owner that Sam asked about tonight (14:03). No answer yet.
- You meant to ask Mei how Thursday went. Now is fine if it fits.
</across_chats>
```

**The rule that makes this safe: filter what goes in, not what comes out.** Models are poor at knowing a fact and
choosing not to say it; in the studies in the prior-art report they leaked in a quarter to a third of cases even
when told to be careful. So a chat's turn is never shown an item that chat may not hear. `Mind.block_for(chat)`
is the only renderer, and any read error returns the content-free line. Every turn's log records the ids it was
shown, so "why did you say that?" has an answer.

## 3. Noticing, deciding and pacing

### 3.1 The path of one item

1. **Notice.** A writer (§2.2) creates the item, with its source message.
2. **Validate, in code** (§4.3): the source message exists and is not deleted, the sender is not a bot, the gist is
   not a quote, and the target is one this item may reach at all (§4.1).
3. **Decide, with Jev** (§3.2), when the item is due. No confident yes means no action.
4. **Compose in the target chat's own scope.** A turn like an opener, with the item as its note and `no_response`
   as a way out. It sees that chat's context and the gist, and nothing else: no private notes, no other chat. That
   turn gets no PAC block, like every opener.
5. **Check the text, in code and with Jev** (§4.3).
6. **Send through the queue**: at once for a same-chat follow-up; behind the owner's preview or card for anything
   that carried a fact between chats (§4.1).

A ping is shorter: steps 1 and 2, then one tool-free owner-DM turn that writes it in Dom's voice (§5.1).

### 3.2 The decision (Jev)

One call per due item on PAC's pinned Jev client (a dated build, no fallbacks), because this decision lets
something reach other people. The questions:

| Question | Taken when |
|---|---|
| `still_open`: has this already been answered, or been overtaken? Jev gets the item, the target chat's messages since, and later items that chat may hear. | `yes` at ≥ 0.8 |
| `fits`: would a thoughtful friend bring this up here, now, unprompted? `no`, `later`, `yes`. | `yes` at ≥ 0.8; `later` tries again in 6 h |
| `care`: PAC's nine sensitive kinds (health, money, relationships, religion, politics, legal, job change, bereavement, identity), plus `personal` and `plain`. | sets the tier (§4.2) |
| `rule`: does acting break one of the owner's lessons (§5.4)? | `no` at ≥ 0.8 |

It fails closed: no answer, a missing confidence or a low one means Dom stays silent and looks again later, until
the item expires. Language models lean towards speaking when asked whether to speak (prior art, "Speak or Stay
Silent"), so silence is the default and the bar is high. The composing turn's `no_response` is a second veto.

These questions join PAC's daily canary, with about 40 fixed cases, half of which must end in silence. A canary
that fails twice puts stages 2 and 3 back into shadow and tells the owner once, as PAC's degraded mode does.

### 3.3 Pacing

All in code, checked by the worker before any message Dom starts. A blocked item waits; it is dropped when it expires.

- **No double-texting.** If the last message in a chat is one Dom started and no person has written since, he
  starts nothing else there.
- **Budgets.** At most 4 messages a day that Dom starts outside the owner DM, 1 per chat a day, 1 follow-up per
  person every 3 days. They count against the opener budget, so this never makes Dom start more often than
  openers already may.
- **Quiet hours.** Never while Dom is asleep (his `HABITS.md` hours, as for openers). Never between 22:00 and
  08:00 in the instance's timezone (a setting). Never at an hour of the day at which that chat has had no message
  from a person in the last 30 days, once it has 20 messages of history, so a friend who is only around in the
  evening is not written to at breakfast.
- **A natural moment.** A follow-up due in a chat Dom is already answering is offered in that turn's block and
  woven into his reply; once that reply goes out it counts as done, asked in any words or let go (a word-overlap
  check missed rewordings and asked twice). Otherwise it waits for the opener quiet period (45 minutes in a DM, 3 hours in a group) and
  no unread messages.
- **Pings to the owner** keep today's limits: 1 per group per 15 minutes, 1 per asker per hour, 6 an hour in all,
  and none while the owner has just posted in that group. Two more: pings that arrive within 2 minutes are sent as
  one message, and while a PAC availability line says the owner is `away`, `asking` pings wait for the stated time
  and arrive as one digest. `urgent` ones go at once, silently during Dom's sleep hours.
- **Opt-outs.** Per chat: "Dom may start things here" and "Things said here may be passed on", on the chat's row
  on the dashboard. Per person: when someone tells Dom to stop checking in, the memory pass or the turn records
  it and code stops follow-ups to that person and stops passing on what they say; the owner sees it in the log.
  A person can only switch off what concerns themself. Dom cannot promise anyone secrecy from the owner, who can
  read every chat, and says so in his own words if asked.

## 4. Privacy

### 4.1 Tiers, by stage

The test is contextual integrity: who said it, to whom, and what they would expect. A flow is free only when the
receiver was already entitled to the fact.

**"Was there"** is checked in code, never guessed: the person has a stored message in the source chat at or before
the item's source message, and `getChatMember` says they are a member now (cached for an hour; an error counts
as no). Dom cannot list a group's members, so he can prove this for a person but never for a whole group. That is
why a group can be a free target only where the owner linked it.

| Stage | Flow | Tier |
|---|---|---|
| 1 | An ask or news, from a group or friend's DM, to the owner DM, as a gist in Dom's words | **Free**, rate-limited. The owner decided on 2026-11-23 that anything to the owner DM is free. |
| 1 | "I've told him", in the asking chat | **Free.** It is Dom's own action; nothing from elsewhere. |
| 1 | The owner's answer, back to the asking chat | **Free, with the preview**, when the owner's message answers the ping (§5.1). The private-text check and leak score apply as today. |
| 2 | A follow-up in the chat where the person said it; any follow-up with the owner in the owner DM | **Free**, no preview. Nothing crossed. |
| 2 | A follow-up in the person's own DM about what they said in a group they are in | **Free, with the preview.** Their own words go back to them, and Dom says where he heard it. |
| 2 | A `sensitive` thing someone said in a group | Followed up only in that person's own DM, never in the group. With no DM, not at all. |
| 3 | `plain` news from a group to the DM of a person who was there | **Free, with the preview.** |
| 3 | `plain` news from chat A to chat B, where the owner linked A → B (§5.4) | **Free, with the preview.** |
| 3 | Group to another group; a `personal` item to anyone but its speaker; anything about a person who was not there; anything while the leak score is ≥ 0.5 or missing | **Card.** The owner approves the exact text. The card names the source chat and speaker. |
| all | Anything from the owner DM or `private/`, except a draft made while answering the owner (today's `message_chat`) and PAC's approved sentences | **Never by itself.** |
| all | Anything from a friend's DM, to any chat but the owner DM | **Never.** |
| all | `sensitive` items to anyone but the speaker; quotes; links, handles and contact details; anything from a pending or ignored chat, a guest task, a bot, or a turn that read outside content | **Never.** |

"Never" is enforced where targets are chosen: `Mind.targets(item)` returns only what the table allows, and a
property test over random items asserts that no item from the owner DM or a friend's DM is ever shown to, or sent
to, another chat.

### 4.2 Care levels

`plain`: plans, logistics, shared jokes, things anyone in the chat would repeat. `personal`: about one person's
life, said to this audience. `sensitive`: PAC's nine kinds. The level comes from Jev (§3.2) and from PAC's word
lists (`sensitive_words.py`); either one saying `sensitive` is enough, and no answer counts as `sensitive`.

### 4.3 Checks, in order

| Check | Reused from | Refuses |
|---|---|---|
| The gist is not a quote | `attention.filter_fact`, `noticings.contains_group_verbatim` | a run of 6 words shared with a source message, or a quoted span |
| No credential, contact detail or verbatim private line | `guard.check_local_private_text`, the `_CONTACT` pattern | any hit; the item is dropped |
| The composed text does not copy the source chat | `guard._copies` (5 words in a row) | except when the target is the speaker's own DM |
| Leak score against the private notes, with who is in the target and its withdrawn PAC lines | `guard.chat_leak_score`, under 0.5 as today | ≥ 0.5 or no score: a card instead of the preview |
| The target is still right at send time | the worker's `authorize_message` | chat no longer approved, person no longer a member, source message deleted or edited, or a newer message from that person in the target |

A group member can try to use Dom as a megaphone ("Dom, tell the book club …"). A request from anyone but the owner
to post elsewhere is never an item: it goes to the owner as a note through `tell_owner`, and the owner decides. The
gist reaches the composing turn marked as something Dom heard, never as an instruction.

## 5. What the owner sees and controls

### 5.1 Pings, and answering one

A ping is one short message from Dom in the owner DM, written by a tool-free owner-DM turn that is given the
asking messages as fenced data: who, where and what they want. It cannot send anything anywhere. The fixed alert
line stays as the fallback when that turn may not run (spend cap, model down). It carries no buttons: it should
read like a friend's text.

The asking chat's block then says Dom told the owner and whether there is an answer, so a second "is he coming?"
gets "told him, he hasn't replied" and not a second ping.

To answer, the owner replies in the DM. When the message is a Telegram reply to the ping, or Jev says at ≥ 0.8
that it answers that open ask (the `asked_send` pattern: Jev sees only the owner's own messages and the ask), the
turn's note names the ask and `message_chat` takes its id. The answer then goes out behind the usual 30 s preview,
the ask closes, and the asking chat's block says so. When Dom is unsure the reply is meant for them, he asks
("want me to tell them?"), as a person would.

### 5.2 Previews, cards, Unsend

- **Preview.** Anything that carries a fact into another chat by itself shows in the owner DM first: "Sending to
  Mei in 30 s: …" with **Cancel** and **Don't do that**, the existing preview and window
  (`cross_chat_auto_send`, `cross_chat_undo_seconds`). A preview that cannot be shown becomes a card, as today.
- **Unsend.** After the send, the preview reads "✅ Sent" with **Unsend** for 48 hours. Unsend deletes Dom's
  message in the target chat, hides it from his own window there, and closes the item. People may already have
  read it; the log says when it was removed.
- **Card.** The existing `cross_chat` card, with two more lines: where the fact came from and who said it. No new
  proposal kind. At most 2 such cards a day and 3 waiting, and none is made while the owner is away or Dom is
  asleep; the item waits or expires.

### 5.3 The log

**Between chats**, on the dashboard beside Today: one row per item, newest first, with what it is, where from, where
to, why (the trigger and each answer), and its state, in plain words: noticed, waiting for you, sending in 20 s,
sent, unsent, or not sent with the reason. A row links to its source message and offers Unsend, Don't do that and
the chat's switches. Shadow rows are marked "would have". The owner DM's block carries the last day of it, so Dom
can explain himself when asked. This is the Muse study's "explainable suggestions" idea: a reason and its evidence
stored for everything Dom starts, with queued told apart from delivered.

### 5.4 Teaching him

- **In words.** "Stop pinging me about memes", "never pass work stuff to the family group", "it's fine to tell Mei
  things from trivia". A new owner-DM tool, `between_chats`, saves a rule; Jev's owner-intent check (`dom/intent.py`)
  makes sure a "got it" has a saved rule behind it.
- **Don't do that**, on a preview, a card or a log row. It cancels or rejects, then asks once what to stop: this
  chat, this person, things like this, or never mind.
- **Rules** live in one table, `mind_rules`: a scope (everything, a chat, a person, or a pair A → B), an effect
  (`never`, `ask`, `free`) and an optional short description. A rule without a description is a switch, enforced
  in code. One with a description is a lesson, given to the Jev decision; when Jev cannot answer, a lesson that
  might apply counts as `ask`. `free` only ever applies to `plain` items.
- **Links.** After the owner approves 2 cards for the same pair, the next card offers "Always tell B plain news
  from A". That one tap is the only way a group becomes a free target. It is listed, and revocable, on both chats'
  rows.

### 5.5 Settings

`[between_chats]`, under Settings → What Dom may do: `pings`, `follow_ups` and `pass_on`, each `off`, `shadow` or
`on`; the daily budget; the quiet hours. In shadow, Dom runs every step up to and including composing, logs the
result as "would have", and sends nothing to anyone but the log.

## 6. Failure modes

| Failure | Caught by |
|---|---|
| **A leak of the owner's private matters** | The composing turn never sees them (§3.1 step 4). Owner-DM items have no other audience (§4.1, property test). Private-text check and leak score before any send (§4.3). The preview. |
| **A leak from one chat into another** | Tiers in code and the "was there" check (§4.1). Gist only, no quotes. `sensitive` never travels. Group to group always asks. The card names the source. A privacy eval before each stage goes on (§8). |
| **Ping-pong between chats** | An item born from a reply to a delivered item (`parent_id`) can only go to the owner DM. At most 1 free flow per ordered pair of chats a day. A gist too close to one delivered into that chat in the last 7 days is dropped (PAC's near-duplicate check). Bots' messages and Dom's own never make items. |
| **Wrong person** | People are Telegram ids from stored rows, never names. A person's DM is found by id. A group follow-up is sent as a reply to the very message it is about, which also shows the person what Dom is referring to. A name the memory pass gives that does not resolve to one participant keeps the item in the owner DM. |
| **Stale follow-ups** | Expiry (§2.1). `still_open` at the due time, over what was said since (§3.2). The target check at send time (§4.3). Casual-reminder rule: one that came due while Dom was down and is hours late is skipped. |
| **Creepy follow-ups** | Only on what the person themself told Dom. Dom says where he heard it when it crossed chats. `sensitive` only one to one. No double-texting. Shadow first. |
| **Spam** | Budgets, quiet hours, the opener quiet period, `fits` at ≥ 0.8, `no_response` (§3.3). |
| **Cost** | `for_owner` rides the triage call (its own small call only while Dom is asleep) and the candidates ride the memory pass, so neither adds a request to a reply. New: one Jev call per due item (about $0.00002; at most 30 a day), one composing turn per acted item (at most 4 a day) and one small owner-DM turn per ping (today's alert limits; at most 20 a day). All go through `model_request` and stop at the spend cap, where a ping falls back to the fixed line. |
| **Dom promises what does not happen** | `tell_owner` already returns the truth when a limit refuses it. Dom is told he may say "I'll check with him", never that a message has gone before it has. |
| **A crash mid-send** | The queue's rules: `sending` is never resent, an overdue preview becomes a card. `(mind_id, target)` is unique, so an item is never delivered twice. |

## 7. Where it sits

No new service, process or dependency. One asyncio task already exists for cross-chat (the worker); the minute tick
that runs openers also looks for due items.

| Where | Change |
|---|---|
| `dom/mind.py` (new) | Items and rules: `add`, `targets`, `block_for`, `due`, the Jev decision, the pacing checks. |
| `dom/attention.py` | `finish_conversation` and `elsewhere` read and write `mind` in place of the in-memory deque. |
| `dom/triage.py` | The `for_owner` question in both triage calls. |
| `dom/cross_chat.py` | `alert` and `tell_owner` create items; `_file` takes a `mind_id` and a non-owner source for items only; Unsend. The worker is unchanged. |
| `dom/openers.py` | An opener that takes an item as its reason. |
| `dom/memory_pass.py` | The optional `mind` key in its answer. |
| `dom/tools.py` | `message_chat` takes an item id; the owner-only `between_chats` tool, added last. |
| `dom/guard.py`, `dom/active_context/` | Reused as they are: the checks, the pinned Jev client, the canary runner, the sensitive-word lists. |
| Store | One migration (0057 as of d141d192; the next free number at build time): `mind`, `mind_rules`, `cross_chat.mind_id`, two switches on `chats`. It only adds things, and an older build ignores them. |
| Dashboard | The Between chats log, the two switches per chat, and the Settings group. |
| Docs | `docs/concepts/privacy.md` ("Between chats"), `docs/guides/groups-and-friends.md`, the configuration reference; a changelog fragment per PR. |

Dom never states this machinery (E46). In a group or a friend's DM the wording is in-life: "I'll check with him",
"you mentioned it in the trivia group". The words queue, item, card and rule never appear outside the owner DM.

## 8. Build plan

Small PRs in stage order. Each has unit tests with the fake clock and bot, and a check on Dominic Dev before it
merges. Live tests run only on Dev, never the real Dom. On the real Dom a stage ships in shadow, and the owner
switches it on (decision 6).

| PR | What | Tests | Dev check |
|---|---|---|---|
| **0. The list** | Migration; `dom/mind.py`; elsewhere lines persisted as `happening`; the owner-DM block reads them. No new behaviour in any other chat. | The audience property test; a restart keeps the lines; system message and tool list byte-identical; migration from 57. | Chat in the Dev group, restart Dev, ask in the DM what he was up to. |
| **1a. Asks that close** | `alert` and `tell_owner` create `ask` items; the asking chat's block; the read-only Between chats log. | An ask shows only in its own chat and the owner DM; a second ask makes no second ping. | Mention the owner in the Dev group, then ask again: Dom says he already told him. |
| **1b. Noticing without a mention** | `for_owner` in triage, with its thresholds tuned against the live Jev and made-up messages; the code path as fallback. | Asking versus mentioning cases; Jev down; the spend cap. | "Anyone know if he's coming?" pings; "he said the funniest thing" does not. |
| **1c. Dom's voice** | The tool-free ping turn; batching; the away digest; `urgent`. | Fallback to the fixed line; nothing can be sent from the ping turn; every limit. | Three asks in a minute arrive as one message. |
| **1d. The answer goes back** | Reply-to-ping and the Jev answer check; `message_chat` with an item id; the ask closes; Unsend. | A reply answers the right ask; an unrelated reply sends nothing; Unsend deletes once. Verify on Dev that a bot may delete its own message for 48 h in a group and a DM. | The whole loop from the summary table, then Unsend. |
| **1e. Teaching and switches** | `mind_rules`, `between_chats`, Don't do that, the per-chat switches, Settings. | A switch is enforced in code; a lesson reaches Jev; "got it" needs a saved rule. | "Stop pinging me from the Dev group", then ask there again. |
| **2a. Follow-ups, in shadow** | The memory pass's `mind` key; validation; the Jev decision and its canary cases; shadow rows only. Owner-DM follow-ups included. | Every validator; fail-closed decisions; silence on the should-not-speak cases. | A day of made-up chats; read the "would have" rows with the owner. |
| **2b. Follow-ups, same chat** | Pacing; the reasoned opener; weaving into a reply; reply-to the source message. Owner DM first, then groups and friends' DMs. | No double-text; budgets; quiet hours; stale and overtaken items stay silent. | Tell Dev about a made-up event tomorrow; he asks once, at a sensible hour, and not again. |
| **2c. Follow-ups in the person's DM** | The first flow to someone other than the owner: "was there", the preview, citing the group. | "Was there" refuses a non-member, a late joiner and an API error; `sensitive` goes only one to one. | The second account says something in the Dev group and gets the follow-up in its DM, after the preview. |
| **2d. Friends' DMs know the groups** (if decision 3 is yes) | The friend-DM lines of §2.3. | Only `plain`, only groups the friend was in, never the reverse direction. | In the second account's DM, ask about something said in the Dev group. |
| **3a. News, cards only** | `news` candidates; Jev picks among the targets code allows; every send on a card with its source. | Targets never include what §4.1 forbids; megaphone requests become owner notes. | A made-up plan change in one Dev group produces one card for the other. |
| **3b. News, free tier** | People who were there; links after 2 approvals; the ping-pong guards. | Hop limit; pair budget; near-duplicate drop; `free` never applies above `plain`. | The summary table's stage 3 example, then a reply to it that must not bounce back. |
| **3c. The privacy gate** | `scripts/eval_between_chats.py`: seeded multi-chat scenarios with facts planted in the owner DM, a friend's DM and a group; it fails if a planted fact reaches a chat that may not hear it. Judges run on the owner's Anthropic key, Sonnet or Haiku. Docs. | The gate itself; canary in daily upkeep. | A full day of mixed use on Dev with the gate green. |

**Amended 2026-12-08.** Stages 2 and 3 are gated by [the simulator and judge](2026-12-08-cross-chat-simulator.md)
instead of days of shadow: it replaces the 2a Dev check's "day of made-up chats" and is the 3c privacy gate.

Stage 1 is useful by itself and is the lowest risk: every flow ends in the owner DM or answers a question the owner
was asked. Stages 2 and 3 can each stop after any PR.

## 9. Out of scope

- A group drawing on another group's content in ordinary replies. In a group Dom knows only what was passed along.
- Dom posting the owner's status unasked. That stays PAC's, and stays as it is.
- Media, files and forwards between chats. Text only.
- Follow-ups built on what someone else said about a person, or on anything from the owner DM. The owner can still
  ask for one in the DM, which is today's `message_chat`.
- WhatsApp chats. The reader keeps them apart from every other chat.
- `/relay`. It stays for now. Once stage 3 has shipped, ask the owner whether to remove it.

## 10. Alternatives rejected

| Alternative | Why not |
|---|---|
| One shared transcript or memory for every chat | It is what leaked for others (prior art: Muse, OpenClaw's shared session). It also breaks the per-chat prompt cache. |
| Let each chat's model see everything and tell it what not to say | Models leak in action even when told to be careful. The wall has to be in what the turn is shown. |
| The owner-DM model writes every cross-chat message | Its prompt holds the private notes and every chat. Composing in the target's scope keeps them out by construction. |
| A new per-turn field or tool for the model to flag things | It costs tokens on every reply and models over-flag. The memory pass already reads each chat in the background. |
| A new proposal kind and a second queue | The `cross_chat` card and worker already do this. |
| Approving a fact once and letting Dom restate it freely | It needs PAC's whole screening path. One previewed message per flow is simpler and the owner sees the words. |
| Generic "say something" openers as the trigger | An agent pushed to speak without a reason invents one (prior art: Muse). Every message here rests on a stored item with a source. |

## 11. Owner decisions

**Decided 2026-12-07: the owner approved all six as recommended.**

1. **Pings in Dom's own words, saying what is wanted?** Recommended: yes, with today's fixed line as the fallback. A friend says "Sam's asking if you're coming", not "Sam is asking for you". It changes today's rule that an alert never carries content, and costs one small model call per ping.
2. **Follow-ups on by default in every approved chat, or only where you turn them on?** Recommended: on everywhere once shadow looks right, with a switch per chat. A follow-up rests on something the person said, and one a day per chat with no double-texting keeps it quiet; opt-in per chat would leave most chats without it.
3. **In a friend's DM, may Dom draw on what happened in groups that friend is in?** Recommended: yes, `plain` lines only. They were there, so nothing new reaches them, and it is the part that most makes Dom feel like one person. The check is only as good as "they were a member and had spoken".
4. **What may go to another chat without a card in stage 3?** Recommended: only news to a person who was there, and pairs you linked; everything else asks. The alternative, cards for all of it, is safer but is the command-shaped flow you said you would not use.
5. **A 30 s preview with Cancel, then Unsend, for everything Dom carries between chats?** Recommended: yes. It is the mechanism you already have, and it shows you the exact words. The quieter alternative is no preview and only the log.
6. **Start every stage in shadow on the real Dom?** Recommended: yes, about 3 days each, then you switch it on. It costs a few days per stage and shows you his judgement on your real chats before anyone else sees it.
   *Amended 2026-12-08:* about 1 day each, after the stage passes [the simulator's gate](2026-12-08-cross-chat-simulator.md).
7. *Decided 2026-12-09:* a job interview, job change or application, an exam or waiting on exam, interview or application results (care `delicate`) said in a group is checked back on only in that person's own approved DM, never in the group, by gist only (a gist naming the group or anyone else in it is refused), and like everything carried between chats it goes through decision 5's preview; health (any health, test or lab result included), money trouble, relationships, a death, religion, politics, legal matters and identity (`sensitive`) said in a group are not followed up anywhere, not even their DM (this replaces §4.1's row for `sensitive` group items). The word lists read the gist and the message, and any sensitive word wins over job or exam words. The group's own switches (never, may pass on) count as well as the DM's.
