# Dom's inner life: a design proposal

Status: draft for the owner, 2026-12-06. Docs only, nothing built yet.

> "I want him to have a life and personality, and we should build him in a way where he can develop one."

This proposal gives Dom interests that grow and fade, opinions he forms from what he reads, and days that feel
different from each other. It adds one small file and changes what existing jobs read and write. No new background
job, no new page.

## What Dom's "life" is today

The pieces are already there:

| Piece | What it does now |
|---|---|
| `SOUL.md` and the trait sliders | Who he is. The nightly journal nudges the sliders a little; soul changes go to the owner for approval. |
| `memory/WORLD.md` (life sheet) | A made-up job (route planning), a routine by weekday, regular spots, projects. The journal may change it at most once a week, with a reason. |
| Nightly journal (`dom/reflection.py`) | One public and one private entry before sleep. It is told to "draw on the routine" and is shown the last 3 entries. A repeat check compares tonight's entry with yesterday's only. |
| Journal summaries (`RECENT.md`) | Weekly, monthly and yearly summaries, shown in the owner's DM. |
| Overnight news (`memory/NEWS.md`) | A few screened headlines, shown in every chat. |
| Own work (`dom/selfwork.py`) | After the journal, he plans small reading tasks in his sandbox browser. The plan sees the soul, the last 3 journal entries and his last 6 task goals. The result goes to the dashboard and one short notice to the owner, **and nowhere else**. The `selfwork-v2` PR moves this to one task a night, adds search, and sources topics from memory and chats. |
| Noticings and openers | Owner-only ideas at night (at most one card a day); openers after a quiet stretch. |
| Memory doctor | Proposes fixes to notes; never writes. |

**What goes wrong.** The journal has collapsed into a loop: the same workday, the same lunch, the same coffee, the
same train ride, night after night. Three things cause it, and they match today's studies:

1. **He copies himself.** The journal is told to draw on the routine and is shown his last three entries. Whatever
   he sees of his own past writing, he writes again. (The group study found the same: running jokes fell from 12% to
   4% when he saw fewer of his own messages.)
2. **Nothing new comes in.** The journal gets message counts, weather, holidays and news, but not what he did all
   night in his own browser. His reading ends up in a report he never sees again.
3. **When there's nothing real, he invents.** A routine slot like "lunch: a few hawker options" invites a made-up
   lunch every day. The local model fills gaps with specifics.

So the fix is less about adding a life and more about **feeding him real things and showing him less of his own
past text**.

## 1. What "a life" means for Dom

All of it drawn from real inputs, none of it invented events:

- **Interests that grow and fade.** A few topics he's into right now, each with when it started and when he last
  touched it. Untouched ones fade out; ones he keeps returning to deepen.
- **Opinions.** Short views he formed from something he actually read ("thinks most productivity apps are just
  to-do lists with a mood"). They're his, and they can change.
- **Small projects.** An interest he keeps going back to can become a project (already a section of the life sheet)
  and, rarely, a routine line ("Saturday mornings: reading about tides").
- **Days that change.** The journal is about one real thing from the day: what he read, a headline that stuck, the
  weather, how busy the chats were. The made-up job stays as background, not the story.
- **Relationships.** Already held in people notes and the private journal. This proposal adds nothing new here,
  except that his interests give him something of his own to share with the owner and friends.

## 2. How it develops

**One new file: `memory/INTERESTS.md`** ("what Dom's into"). It is a normal note, so the Memory page shows it, the
owner can edit it (an owner edit pins the line, like the life sheet), it has a size cap, and the memory doctor
already knows how to check notes. Three short sections:

```
## Into lately            (at most 5)
- how ports schedule ships (since 2026-12-04, last 2026-12-06)
## Opinions               (at most 8)
- thinks tide tables are underrated as design (2026-12-05)
## Moved on               (at most 15, topics only)
- mechanical keyboards (2026-11)
```

**Where interests come from**, all through jobs that already run:

- **His reading.** Tonight's own-work result goes into the journal request (one short takeaway, marked as an
  unchecked web summary). In the same request, with no extra model call, he may add or touch an interest, add an
  opinion, or move one to "Moved on". This is how reading becomes memory.
- **Conversations.** The public journal already reads approved group messages. A topic someone raised can become
  his interest, but only as a general topic: no names, no chats, no events.
- **The owner's goals and notes.** Own work can pick tasks that help the owner (the `selfwork-v2` topic sourcing).
  Those stay owner-only: the task and its result are on the dashboard, and anything that reaches `INTERESTS.md` is a
  general topic with no mention of the owner or the goal.

**How they deepen or fade.** Code, not the model:

- A topic he touches again (reads about, journals about, talks about in the owner's DM) gets its "last" date moved.
- A topic untouched for 3 weeks moves to "Moved on" on its own.
- "Moved on" is the **already-done list**: own work and the journal see it and are told not to pick those topics
  again unless something new comes up. Its oldest lines drop into the note's archive, the way place and project notes make room today.

**How the journal stops looping.**

- Stop showing the last three entries. Show instead a short list of **topics he wrote about this week**, as a
  "don't repeat these" list, never the text.
- Each entry returns two or three topic words with it, so that list comes from code, not from re-reading entries.
- Change the instruction from "draw on the routine" to "write about one real thing from today"; the routine is
  background, mentioned only if something about it changed. A quiet day can be one line.
- Widen the existing repeat check from yesterday to the whole week.
- Own-work planning gets the same treatment: "Into lately" and "Moved on" instead of raw journal entries.

The journal summaries in the owner's DM come from the journal, so they stop looping once the journal does.

## 3. How it shows up in conversation

The risk is a new running joke ("Dom and his tide tables"). The guards:

- **Show little.** The per-turn "world now" block (built after the chat window, so no cache cost) gets one line:
  "into lately: X, Y". Two topics, never the whole file, never the opinions list unless the topic comes up.
- **Don't repeat in a chat.** The world block already has a variety check that spots when he brought up one of his
  usual options in a chat in the last two days. Interests use the same check: one he mentioned in this chat lately
  drops out of that chat's line.
- **Bring it up rarely, and only in the owner's DM.** At most one "I read something" opener a week, through the
  existing noticing card ("Let's do it" / "Not now"); "Not now" counts against that topic. In groups and friends'
  DMs he never starts on his interests; he joins in when the conversation gets there.
- **Answer from what he read.** When asked about an interest, he leans on the stored takeaway and says when he isn't
  sure. That's grounded, so he has less reason to invent.

## 4. Owner control and privacy

**What the owner sees and steers:**

- `INTERESTS.md` on the Memory page: edit, pin or delete any line. A deleted interest goes to "Moved on" so it
  doesn't come straight back.
- Own work as today: every planned task is announced and can be cancelled (`/ownwork` or the dashboard).
- In Telegram: "stop going on about X" or "you should get into Y" becomes a normal memory edit proposal.
- Life sheet changes stay rare (once a week at most) and show their reason, as today.

**Never shared:**

- Nothing from the owner's DM, a friend's DM or private notes reaches `INTERESTS.md`, which every chat can read.
  Interests that came from the owner's goals are written as general topics only.
- Interest and opinion lines are general topics: no people, no chats, no places tied to a person, no dates of
  someone's events. Each new line gets a Jev check for that (the same pattern that screens the news) before it's
  written; a line that fails is dropped.
- Web takeaways are untrusted. Dom writes the interest line in his own words, it is capped in length, and the Jev
  check also rejects anything that reads like an instruction.
- Reading topics stay general and harmless, as own work already requires (no logins, no posting, no messaging).

## 5. Phased plan

**Slice 1, this week: stop the loop.** No new file yet.

- Journal: drop the last-three-entries input; add the "topics this week" list, the topic words per entry, the new
  instruction, the week-wide repeat check, and last night's own-work takeaway in the day's context.
- Own-work planning: a list of past task topics instead of raw journal entries.
- Reuses: `reflection.py`, the own-work table, news and weather. Size: small, about 150 lines plus tests.
- Measure: a **journal diversity score** on the Dev bot over 7 nights, compared with the last 14 real entries:
  how many words two entries in the same week share (today's repeat check, applied across the week), and how many
  entries name the same topic. Target: no topic in more than 2 of 7 entries; a blind judge counts made-up specifics,
  which should go down.

**Slice 2, week 2: interests and opinions.**

- `INTERESTS.md` with the three sections; the journal request may edit it (a few changes a night, no extra call);
  fading and the already-done list in code; own work picks from "Into lately", the owner's goals, or something new.
- Reuses: note caps and archive, the life sheet's edit pattern, Jev screening, the Memory page. Size: medium.
- Measure: over two weeks, interests added and moved on (some turnover, not zero and not daily churn), and no
  own-work topic repeated within 30 days.

**Slice 3, week 3: show up in conversation.**

- The "into lately" line in the world block with the variety check; the weekly opener card.
- Reuses: `world.py` variety check, noticings, openers. Size: small.
- Measure: a replay of about 20 owner-DM turns and the group replay from PR #210: running jokes stay at or below the
  post-#210 level; a judge rates whether interest mentions fit the moment. In real use, the "Not now" rate on
  interest cards.

**Later, only if the first three work:** a long-running interest becomes a project or a routine line through the
existing weekly life-sheet edit; a long-held opinion becomes a soul proposal through the existing approval path.

## 6. Questions for the owner

1. **Should the made-up job stay?** Today it's the centre of his journal. *Recommendation:* keep it as quiet
   background (it gives him a place in the world), never the journal's subject, and let it change only through the
   weekly life-sheet edit.
2. **How should own-work nights split between his own interests and helping you?** *Recommendation:* two nights in
   three his own, one in three for your goals. Curiosity needs room to be his.
3. **Seed his first interests, or let them grow from nothing?** *Recommendation:* seed from the topics his past
   own-work tasks already covered, plus two or three you suggest, then let them move on.
4. **Should he send a weekly "what I've been into" note?** *Recommendation:* no separate note. The dashboard shows
   it, and the at-most-weekly opener card is enough. Less machinery, fewer pings.

## Owner decisions (2026-12-06)

1. **The made-up job stays, as background.** It is not the centre of every day.
2. **Overnight reading:** two nights in three follow his own interests and the third the owner's goals, and **any night may have no reading at all**.
3. **Seed his first interests:** yes, from past reading topics plus two or three the owner suggests (ask the owner when phase 2 starts).
4. **No weekly "what I've been into" message.** When someone asks what he's into, he answers from the interests note. The whole file must be readable to him when asked (search and notes), not only the two current interests shown each turn.

## Amendment (2026-12-08): his inner life is his own

**The owner's rule, 8 Dec.** Dom's interests and journal grow only from his own stream of consciousness: his
reading, his chats and his own reflection. Never from the owner adding or seeding items. This replaces decision 3 of
6 Dec. Decisions 1, 2 and 4 stand.

Checked against `main` at 1c764759. Slice 1 is already built (commit 9136266d: topics this week and last night's
reading in place of earlier entries). `INTERESTS.md` and the owner's-goal nights don't exist yet.

### What changes in the design

| Part | Before | Now |
|---|---|---|
| Seeding (decision 3) | Past reading topics plus two or three the owner suggests | No owner suggestions. Interests start from his own past reading only (decision B below), or from nothing. |
| Sources (§2) | His reading, group conversations, and the owner's goals and notes | His reading on his own nights, his chats, his journal. A night spent on the owner's goals was the owner's topic, so its result goes to the dashboard and the owner's notice only: never into the journal's reading block, `INTERESTS.md` or "Moved on" (decision A). Notes stay background for who people are; they are never the subject of an entry or the source of an interest. |
| The owner's DM | Own-work planning already draws curiosity from it | A topic that simply came up still counts: that is his chat. A request to take something up ("you should get into Y", "add Y to your interests") is a seed and is never written (decision C). |
| Owner control (§4) | Edit, pin or delete any line; "you should get into Y" becomes a memory edit proposal | Read and **Remove** only (decision D). A removed line goes to "Moved on" and is marked so it doesn't come back. No edit, no add, no pin. "You should get into Y" gets an answer in the chat and nothing is written. |
| The life sheet | Owner edits pinned | Unchanged. The rule covers interests and the journal, not `WORLD.md`. |
| The journal | Writes about one real thing from today | Unchanged, plus: its reading block leaves out the owner's-goal nights, and nothing the owner writes becomes an entry's subject. |

### How the rule is held in code

- **One writer.** Only the nightly journal request writes `INTERESTS.md`. Every other path refuses the file: memory
  self-edit, `propose_memory_edit`, the memory doctor, memory import, the memory pass and the dashboard's note edit.
  It joins the lists that already keep `WORLD.md` out of those writers. The one exception is the owner's Remove, a
  remove-only call.
- **Every line names its source:** `reading:<task id>`, `journal:<date>` or `chat:group`. A line without an allowed
  source is dropped before writing, and the memory doctor reports any it finds.
- **Each own-work task records its origin**, own or the owner's goal, so the journal and the interests note can leave
  out goal nights. A new column needs a migration number from the main thread (ordering plan §6). That is cleaner
  than hiding the origin in a JSON field.
- **The plan check** (the existing Jev call on planned tasks) gets one more question: "Is this topic here only
  because the owner asked Dom to take it up?" A yes refuses the task. Same call, so no extra cost.

### What changes in the build slices

- **Slice 1 (built).** One follow-up, landing with slice 2: `_last_reading` leaves out goal-night tasks once tasks
  carry an origin.
- **Slice 2.** Drop "ask the owner for two or three interests when phase 2 starts". Add the one-writer rule with a
  contract test over every note writer, the source on each line, the task origin, and the plan-check question.
  Bootstrap, if chosen, takes topics from past own-work tasks only, each held to the same Jev check as a new line. The
  diversity and turnover measures stay. Add one Dev check: the owner tells Dev "you should get into knitting" in the
  DM; after seven nights, knitting is not in `INTERESTS.md` and no own-work task was planned for it, unless it also
  came up in a group.
- **Slice 3.** Drop the Telegram path that turns "you should get into Y" into a memory edit proposal. The weekly
  opener card stays: it is his initiative, and "Not now" still counts against the topic. Removing is not seeding.
- **Memory redesign (other track).** It owns the Memory page (ordering plan §9). It must show `INTERESTS.md`
  read-only, with Remove as the only action, and keep the one-writer rule. Its spec should say so.

### Files other tracks own

The one-writer rule touches `home.py` and `memory_import.py` (memory fixes, #249 and #254), `memory_doctor.py`,
`memory_pass.py` and `web/api_memory.py` (memory redesign), and `proposals.py` (shared by cross-chat 1 and plugins
A). Slice 2 rebases after side threads PR A, as planned, and the guard lands as one small change to those lists after
step 4 of the ordering plan.

### Owner decisions for the amendment

- **A. Owner's-goal nights.** *Recommendation:* their results stay out of the journal and the interests note, and go
  only to the dashboard and your notice. The topic was yours, so it isn't his stream.
- **B. How interests start.** *Recommendation:* from his own past own-work topics (all chosen by him so far), each
  held to the Jev check. Starting from nothing would leave a week or more of an empty note.
- **C. A topic from your DM.** *Recommendation:* it counts when it simply came up in conversation. A direct ask to
  take something up is never written, and the plan check refuses a task that exists only because you asked.
- **D. Your control over the note.** *Recommendation:* read and Remove only, so you can still take out anything
  unwanted or private. No add, edit or pin.
