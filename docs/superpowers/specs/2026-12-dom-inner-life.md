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
