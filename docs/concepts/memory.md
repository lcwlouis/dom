# Memory

See how Dom turns conversations into notes and how to review what Dom remembers. For the file syntax, see [Memory files](../reference/memory-files.md).

[Privacy and data storage](privacy.md#memory-across-chats) explains which chats may read each note.

## Core memories

A core memory is a pinned line. It never fades, the memory pass never rewrites or drops it, and a period summary links
it. Lines the owner adds or changes on the Memory page are pinned automatically (editing only a tag doesn't pin).
Dom pins and unpins notes during the background memory pass that follows a reply. The cap is
`core_memory_cap` (default 30, the owner's pins included). The owner deletes a core memory by deleting its line or
its `{core ...}` group in the file; `GET /api/memory/core` lists them all as `{"cap": n, "items": [{file, text, source, by, day, why}]}`.

## On the Memory page

Files open as a preview first; Edit shows the source. The preview hides every metadata group and shows it as a small
chip instead: `from: <chat name>` for `{chat <id>}`, `shareable` for `{any}`, `core, pinned by you` or `core,
pinned by Dom` for a pin, and one `about: <name>` chip per entity in `{entities ...}` (a person by name, a place,
project or goal by its slug in words). A journal keeps each line on its own. People's notes are listed by the person's name, chat notes by the chat's title (`Group <id>` when
this bot has never seen the chat and Telegram won't say: Dom asks Telegram for the title once in the background, and again at most once a day), and the journal archive and every former file sit read-only under a folded Archive group. Core memories lists every pin
with who made it, the day and Dom's reason; deleting one offers to unpin it (the line stays, without its `{core ...}`
group) or to delete the line, saved like any other edit on the page.

The page opens on **Notes**, the files. What waits for you is on its own **Review** tab (`/app/memory/review`), whose
badge counts what needs you: each memory edit, import to review, fact Dom thinks is already in your notes, a Try again,
each note too full for facts held for it, and each note flagged **Needs a look**. Almost-full warnings appear only in
Memory health. Review holds Waiting for you (memory edits grouped by note,
imports, the "approved facts wait to be organized" card) and Memory health. Notices about imports, the memory doctor's
fixes and almost-full notes open the Review tab. A link that names a proposal (`/app/memory?proposal=<id>`) opens
Review and focuses that card. With [layered memory](#layered-memory) on, Review is folded into the Inbox, and old links
to Review open the Inbox.

## Memory imports

An import (`/import`, an attached file, or the Memory page's **Import memories** sheet) turns another assistant's
answer into one proposed fact per `- ` line. Before anything is filed, each line is checked the same way in the
sheet's "Check what changes" step and in the import itself, with the same normalisation (case and runs of spaces
ignored):

- **Already known**: the fact is waiting for review, approved and waiting to be organized, or a line of `USER.md`,
  `NOTES.md` or the other memory files as it stands.
- **Rejected before**: you rejected that fact when an earlier import filed it, so importing the same answer again
  never brings it back. Deleting the rejected proposal under Waiting for you → Settled forgets the rejection.
- **Over 300 characters**, **not a fact** (a heading, prose, an empty bullet) or **past the 300-fact limit**.

To get past the 300-fact limit, import the same answer again *now*, while the first facts still wait for review:
they count as already known, so the next import files the next 300.

Once approved facts are organized into the notes (during Dom's downtime), the organizer may reword a fact, merge it
with another, or move it into a project, goal or place note. A later import can't reliably tell that such a line was
the same fact, so it may offer it again; reject it, or untick it in the review. Facts you rejected are matched by
their own wording, which never changes, so they stay skipped.

### When a note is full

The organizer works through the approved facts in batches of 20 during Dom's downtime, one model call per batch (plus
at most one condense call, below) and at most two Jev decisions (below), each under the spend rules and recorded as
memory usage. They are background work, so they stop at the monthly spend cap and at the memory area's monthly limit
even though they run for your DM, where the daily cap doesn't apply unless `cap_owner_dm` is on. It sees only your own notes: `USER.md` and `NOTES.md` in full and the project, goal and place notes with
their lines, all of them while they fit in 6,000 characters; past that, the notes the batch's facts name (by the
note's name, or a line sharing words with a fact) come first, and the rest are listed by name only. Each note comes
with its limit and the characters left, and one with less than about a line left (80 characters) is marked full; a
place, project or goal note is shown as never full, since it makes room (see [Notes with room](#notes-with-room)). It
never sees a person's note (yours included: the organizer never files there), a chat note, `MEMORY.md` or `WORLD.md`.
The organizer model numbers each line it writes with the facts it holds, and lists the facts it finds already in a
note with the line that holds them, but neither is taken on its word alone: a **second judge** must agree.

**The second judge** reads each line against each fact the organizer tied to it (or named it for) in two steps:

1. the **content check** in code (`dom/fact_match.py`, below). A line that carries the fact is a yes. A no, without
   asking anyone: a line that holds under a quarter of the fact's words and fixed tokens (`fact_match.RELATED`), and a
   line that **contradicts** it (`fact_match.contradicts`), putting another value where the fact has one: another
   date, month, year, time or number of the same kind ("5 December" for "12 December"), or another name or person in
   place of the fact's ("with Anna" for "with Marie", "Munich" for "Berlin"). A line that only leaves a detail out, or
   only adds a person ("Mother is allergic to penicillin"), is not a contradiction here: it goes to Jev;
2. every line in between, a rewording the content check can't read, goes to **Jev** (`dom/fact_judge.py`, the
   decisions model triage uses): does this note line state this fact? The line must state every detail of the fact
   (who, what, when, where, how often); a terse note or a label states it as well as a sentence ("Goal: run a
   marathon" for "Wants to run a marathon"), and more detail than the fact is fine, but a line holding only part of
   the fact is a no ("Has a dog" for "Walks the dog every morning at 6"). So is one that contradicts it, a wish for a
   fact, or one that says it ended while the fact says it holds (a fact that is itself in the past, "Lived in Berlin
   until 2020", still matches a past line). All of a batch's lines go in one decision, at most 20 questions (each
   fact's most promising line first), and only a yes with a confidence of 0.8 or more counts. A batch asks at most
   twice: once for its plan, and once more only for the new lines of a condensed `USER.md` rewrite (a rewrite that
   isn't condensed was in the plan's decision, and never spends the second).

An unsure or refused answer is a no. No answer at all (Jev down, not configured, or silent on a line) is a no for the
organizer too: the content check's verdict stands alone, as in v0.9.0, and the fact stays queued, or waits for you. A Jev call the spend rules hold back defers the facts it was about:
they are neither disputed nor failed, and are tried again after 5 minutes. Jev only judges; it never writes a line.

**What "carries" means.** The check reads a fact and a line as tokens:

- **content words**: the words without stop words, lightly stemmed ("mysteries" and "mystery", "hiking" and "hike"
  match). A lower-case word of six letters or more also matches a longer form of itself that adds a common ending
  ("allergy" and "allergic"), never another word ("intern" and "internet");
- **predicates**: lives, works, likes, loves, enjoys, prefers, hates, dislikes, wants, has, owns, uses, studies,
  allergic (and their forms). A line with predicates must have every one of the fact's ("Lives in London" is not
  carried by "Works in London", nor "Loves cilantro" by "Hates cilantro"). A line without any carries a fact with a
  positive or neutral one ("Coffee: black" for "Prefers black coffee", "Drinks tea every afternoon" for "Likes tea"),
  never one with a negative one (hates, dislikes, allergic), and the other way round;
- **dates, times and numbers**, each whole: a date is its day and month together ("3 January" is not "1 March"), a
  time is its hour with am/pm or as 24-hour ("7am" is not "7pm", "10am" is "10:00"), a month alone is its own token, a
  year and a count are matched as written. "may" is May only next to a day or a year, or capitalised mid-sentence;
- **people and names**: person words (mother or mum, father or dad, sister, wife, friend, colleague…) and capitalised
  names. A name never matches by prefix ("Julia" is not "Julian", "Austria" not "Australia"). A name counts as a
  person when it is possessive ("Bob's"), the subject of the line ("Sam is…"), or follows a person word or "with";
- **clause flags**: a negation (not, never, doesn't, no…) marks the rest of its clause, and a frequency word (rarely,
  hardly, barely, seldom) the whole of it; a change (used to, stopped, quit, gave up, ex-, former, until, no longer,
  anymore, retired, left, sold, cancelled, avoids, skips, switched…) or a simple past (lived, was, had, played…; not
  after "has"/"have", nor "was born") marks its whole clause; a wish ("wants to", "hopes to", "would love to") has a
  flag of its own; a contrast ("tea over coffee" after a preference, "than", "rather", "instead") marks the rest of it.
  A clause ends at `.` `;` `!` `?` `(` `)`, at "but", "although", "though", "whereas", "however", and at a comma or
  "and" followed by an inflected verb ("Lives in Singapore, moved there in 2020" is two clauses; "Used to live in
  Berlin and work at Google" is one). A comma before a list keeps the clause ("doesn't eat pork, chicken or beef"
  negates all three). Each of the fact's clauses is matched to a clause of the line, so "Works at Google and has a
  dog" carries itself, and a negative predicate in another clause of the line ("Loves dogs and hates cats") doesn't
  touch the first. A goal note's line also reads as "wants to <line>" ("Learn Spanish", "Live in Japan").

A line carries a fact when it holds at least 70% of the fact's content words and fixed tokens, each with the same
flags, and nothing in it contradicts the fact: every date, time, number, name and person of the fact is there, the
predicates agree, and the line adds no person the fact lacks ("Mother is allergic to penicillin" doesn't carry
"Allergic to penicillin"). So a fact of up to three such words needs all of them ("Plays tennis on Sundays" doesn't
carry "Plays chess on Sundays"), and a longer one may lose under a third to rewording ("Reads mysteries every night
before bed" carries "Reads mysteries at night"). The check leans strict because a wrong "carries" could drop a fact,
while a wrong "doesn't" only sends the line to Jev, keeps the fact queued or asks you. It is a heuristic over words, not an understanding of the sentence, and it has gaps both ways (the
module doc of `dom/fact_match.py` lists what it reads). On the safe side a synonym ("Fond of tea" for "Likes tea") or
an unusual phrasing keeps the fact queued or brings it to you. On the other side some opposite lines still read as the
same fact: one with no verb of its own ("Thai food upsets Alex" for "Likes Thai food"), a person named mid-line without
a cue, a modifier such as "late wife" or "sister-in-law", and some changes written as plain verbs. That is why the
check is only part of the second judge, and the second judge never the only one.
When two words swap across a verb or directional preposition within a clause—including swaps involving the owner (`I`/`me`/`my`/`we`/`us` and the implied subject of a subject-less clause)—the word check leaves the meaning to Jev.
This catches role swaps such as "mom owes dad" vs "dad owes mom", "anna owes ben" vs "ben owes anna", "The bank owes me $500" vs "I owe the bank $500", and "Owes Mom $200" vs "Mom owes $200",
while plain label or modifier rewordings ("Coffee: black" for "Prefers black coffee", "Mia is my sister" for "Sister is called Mia") stay carried.
A fronted time or place can label an activity ("Sunday call with Mom", "YMCA swim"). The word check also recognizes
single-word labels when the clause supplies a clear cue, such as "Google: works there" or "Cilantro: hates". It asks
Jev about ambiguous labels such as "Mia: texts daily", where Mia could be doing the texting, and about a fronted
destination ("Porto drive" for "Drives to Porto"), which reads exactly like a person ("Mia walk" for "Walks to Mia"). After "the", lower-case
"us" reads as the country.
When a line splits a clause or comma unit and pairs part of it with a value from another unit or an extra date, time or number (such as "Lives in Munich and works in Berlin" for "Lives in Berlin and works in Munich", or "Kids: Mia 4, Leo 7" for "Kids: Mia 7, Leo 4"), the word check sends it to Jev too.

A fact leaves the queue only when:

- **it was placed**: the note lines the plan tied to it that were written carry it together, or the second judge says one of them states it. A line written for another fact never places it, even if
  it happens to carry it; a reminder proposal is an extra card on top that never marks the fact placed. A line tagged with several facts counts only for the ones it holds; a line that holds none
  of its facts is not written at all; a line already in the note word for word is not written again, and its fact
  counts as placed.
- **it is already known**: both judges agree. The organizer lists it as known and names a line of your own notes
  (above), and the second judge says that line states it. A note line that carries a fact never makes it known
  without the organizer's word, and the organizer's word never does without the second judge.
- **it states Dom's own abilities** (see above): it is left out and reported. A fact whose only line was refused for
  stating Dom's abilities, but which doesn't itself, stays queued.

Everything else stays queued, with the reason:

- **A full note.** A line that would take `NOTES.md` (2,200 characters) or `USER.md` (1,375) past its cap is not
  written. A place, project or goal note makes room instead (see [Notes with room](#notes-with-room)), so it is full
  only when its core memories alone fill twice its limit. The other lines of the plan, in that note and in the others, are still written. The
  fact is planned once more straight away, marked as not fitting in that note, so the organizer files it somewhere
  else (below). Only when that try finds no room either does the fact wait for room (`replanned` on the queue), and
  then it is not tried again until the note it waits for changes (you edit or trim it, or Dom's own memory pass does)
  or you press **Try again**; the organizer's own writes to that note don't count as a change.
- **Where a fact goes when the main notes are full.** `USER.md` keeps only core identity (who you are: name, home,
  work, family, health needs); background and secondary facts go to `NOTES.md`. When either is full, the organizer is
  told to file the fact in the entity note it is about: a place it happens at, a project or hobby it belongs to, or a
  goal it serves (`memory/places/`, `memory/projects/`, `memory/goals/`, which make room), creating a new one
  with a fitting slug when none fits. A new note is created by its first line, untagged and so yours alone (see
  [Entity files](../reference/memory-files.md#entity-files-and-the-graph-index)). A batch starts **at most 3 new entity notes** (it is told so):
  20 facts rarely bring more new subjects, and every note is a file the organizer reads in later batches and you look
  after. A line for a fourth new note is held as if its note were full, so its fact is planned again at once, told to
  file it in a note that exists; if that try is past the cap again, the fact is a failure like the ones below (tried
  again after its backoff), never a wait for room in a note that doesn't exist. There is no cap per downtime: the
  organizer runs batch after batch while Dom is in downtime, so a cap per run would only pause it until the next
  tick, and later batches see the notes earlier ones started and file into them. A person's note is never a place for an imported fact: it is
  read in every chat that person is in.
- **`USER.md` is never cut to fit.** The organizer's rewrite of `USER.md` must keep every line already there (a
  rewrite that drops one is refused, checked on exactly the text that would be saved); a file with a pinned line only
  gains new lines. A rewrite over the cap is sent back once to be condensed, keeping every line already there and every
  fact, unless even the shortest line that could carry one of the facts can't fit beside the lines already there (then
  no condense is asked for). The file then gets the new lines that fit, in order; the facts of the rest wait as
  "`USER.md` is full". A fact the condense dropped waits as full only when even its shortest possible line can't fit
  beside what was saved; while room remains it is a failure like the ones below, tried again after its backoff. Which
  facts the saved file carries is worked out again from the final text, never taken from the first rewrite's numbers.
- **A failure.** A fact the plan ignored or didn't carry, a write that failed or a rewrite that was refused is tried
  again 5 minutes later, then 10 minutes after that: three tries in all, then it waits for **Try again**. Each retry
  tells the organizer why the last try failed, and names the line it wrote that missed part of the fact, so the same
  miss isn't repeated. **Try again** keeps that reason for the next try.
- **A failed organizer call.** An outage, or a reply that can't be read or plans nothing, uses up none of the facts'
  three tries. The batch waits 5 minutes, then twice as long after each failed call in a row (at most 6 hours), and is
  tried again by itself, each time half as big, so a fact whose plan keeps breaking the call ends up alone and the rest
  are filed. A failed call keeps the reason of the last real try for the next one. After 8 failed calls in a row a fact
  waits for **Try again**, like one that failed three tries.
- **Dom thinks it is already in your notes.** The organizer listed it as known, and the line it named doesn't carry it
  (or isn't in your own notes). It is neither dropped nor written, and the organizer doesn't try it again: the Memory
  page lists it with the line Dom named (and its note, which opens), and you answer **It's there** (it leaves the queue
  as known; `POST /api/memory/organize-disputed {"id", "decision": "there"}`) or **Add it** (it is queued again,
  marked so the organizer is told to write it and any "known" entry for it counts for nothing; `"decision": "add"`).
  You have judged it new, so at the next downtime it is written: by the organizer's own line when that carries it,
  otherwise into `NOTES.md` in its own words (a full `NOTES.md` holds it as full, like any line).
  **Try again** leaves these alone.

**After an upgrade.** Once per release that changes how facts are routed, the first downtime looks at the queue again
by itself, before the organizer's batches. In v0.9.5 (place, project and goal notes make room) every fact waiting for
room in a full note loses its wait, so the organizer tries it afresh. The update in which failed calls stopped using up
tries, and retries started being told why the last one failed, does this again, and also gives every fact stuck
waiting for **Try again** a fresh try, without you pressing it. Nothing else changes: a fact waiting for your word ("Dom thinks it is already in your notes")
keeps waiting for you and is never judged again (a fact that reverses its line, "anna owes ben" for "ben owes anna",
can read to the word check like the line itself, and only you can say). No paid call is made by the look itself. The
next **Imported memories organized** notice says how many got a fresh try ("After the update, Dom looked at the waiting
facts again: 30 waiting facts got a fresh try."). The release is recorded in `kv` as `import:rejudged`, so this runs once, never
in a loop. (v0.9.1's look also asked Jev again about the facts waiting for your word; that is gone.)

A fact found already in your notes leaves the queue only while the line holding it is still there: the judging reads
your notes before its Jev decision, so if you remove the line meanwhile, the fact stays queued and is tried again. The
check and the queue's rewrite are one step (one store transaction, with note writes held), so a save of the note
can't slip between them: it waits the moment it takes, and lands after.

An imported routine with a schedule is always filed in your notes through the normal organizer path (room, judge and all), and an extra proposal card goes to **Waiting for you** (and **Library → Review**).
Approve a plain reminder to schedule it (a repeating card whose first time has passed moves to its next occurrence; a one-off past its time is refused). A card whose text [reads like an instruction](../guides/reminders-and-assistant.md#reminders-that-read-like-instructions) carries a warning, and approving it is **Send as written**. A routine that asked another assistant to do work, such as preparing a brief or monitoring a price, becomes a **scheduled job** proposal card when scheduled jobs are enabled; when scheduled jobs are off, the reminder card says to turn on scheduled jobs in Settings to run it and offers a **Make it a job** action (or can be dismissed without losing the note). Rejecting, dismissing or letting a card expire loses nothing, and only pending cards count as existing duplicates. When a cancelled reminder has the same text and schedule,
Dom keeps the imported fact in your notes and skips the proposal. Recurring reminders match by their local time and
cadence, including the weekday for weekly reminders. The queue records the proposal when it is filed so a later retry
or a restart can finish organizing the fact without duplicating the card.

When nothing more can be tried, Dom sends you **Imported memories organized**: how many facts were filed, how many
were already in your notes, how many Dom thinks are but couldn't confirm (check them on the Memory page's Review tab), the notes
it updated, the reminders it proposed, how many wait for room and in which full
notes (up to three by name, then "and N more (see Memory)", and always "Held until you make room there."), how many
will be tried again shortly, how many failed three times, and the lines left out. The same report goes into Dom's own
context as an owner event, which quotes at most three left-out lines, each shortened, and counts the rest. It is sent
again only when something new was filed or what waits changed. The Memory page's Review tab shows an "N approved facts wait to be
organized" line names the full notes (each opens its note) and the facts that failed, with a **Try again** button
(`POST /api/memory/organize-retry {}`), and lists the facts Dom thinks are already in your notes with their two
buttons. `GET /api/memory` reports them as `organizing_full` (`[{"file", "count"}]`), `organizing_stuck` and
`organizing_disputed` (`[{"id", "text", "file", "line"}]`).

Approving an imported fact and queueing it happen in one database transaction, so a crash between the two can't
leave an approved fact outside the queue.

### Re-queueing approved facts that never reached a note

Before v0.9.0 the organizer could mark a fact handled without writing it, and a bag-of-words check could take a fact
as already known from another person's line. `dom memory requeue-import <home>` puts those facts back for the organizer
to decide again with both judges. It reads every approved imported fact and counts it as **already queued**,
**placed or confirmed by an organize** (from v0.9.0 the organizer records each fact it placed, found known with both
judges agreeing, or left out, and each one you answered **It's there**), **left out** (it states Dom's own abilities),
or, by the content check against your own notes and reminders, **in a note**, **partly in a note** (the best line
holds between 40% and 70% of it) or **in no note**. Those last three are only an estimate. It prints counts only,
overall and per import source, never a fact's text.

- Without flags (or with `--dry-run`) it changes nothing: it opens `state.db` read-only and never migrates it. On a
  database older than this release it says so and stops; run `--apply`, which backs up and migrates first.
- `--apply` backs up `state.db` first (the same archive as `dom backup`, and it refuses to go on without one), then
  queues every fact in the estimate's three classes: the organizer, not the word check, decides each one. It needs Dom
  stopped, as Dom's organizer rewrites the same queue. Running it again queues nothing new: a fact already queued, or
  placed or confirmed since, is skipped.
- The organizer then takes the queue 20 facts per model call during Dom's downtime, plus at most one condense call for
  a batch whose `USER.md` rewrite is over the cap, each under the spend rules (a call the rules hold back waits 5
  minutes, a busy day waits for the next downtime). 600 facts are 30 batches: about 30 to 60 calls, more only for the
  facts that fail and are retried (at most three tries each) or that are re-planned once after finding a note full,
  plus at most two Jev decisions per batch.

## The memory doctor

While Dom is offline or asleep, and once the import organizer has nothing left to try, the memory doctor
(`dom/memory_doctor.py`) reads every note: `USER.md`, `NOTES.md`, `MEMORY.md`, people, chats, places, projects and
goals (with [layered memory](#layered-memory) on and the notes moved, it reads the facts Dom uses instead, and files
its fixes as cards on those facts; it skips the note-only checks then: double bullets, full notes and tidy-ups). It
never reads a journal, `WORLD.md` or a former file, and it never writes a note. Each fix is a memory edit
proposal (source `memory-doctor`) with a reason, one per line, grouped by note under Waiting for you on the Memory page's Review tab and
Waiting pages, where a note's **Approve all** takes them together. Approving one is the same as approving any memory
edit, so a removed line lands in the note's former file. In **Settings → What Dom may do**, enable the switch for memory edits (`memory_self_edit`) to run the doctor.

**One card per line.** A new edit Dom proposes to a line replaces whatever waits on that line, his own card or the
doctor's, and the doctor files nothing for a line that has a card waiting. A card the note has moved past is closed, not
left to fail: after an approval, in daily upkeep, and before Waiting pages or `/proposals` list it. It shows as
**superseded** (the note changed in the same line) or **already in the note**. An approval that can't succeed for
another reason (the note would pass its limit, say) says why and closes the card as **not applied**.

**Correcting the words you pick.** With the same switch on, put the wrong words of one line or fact in quotation marks in
your DM and say what is right: `"walnut" should be "oak"`. With layered memory you can also name a fact by the
number in its dashboard address (`fact=12`): `fact #12 is wrong, it should say …`. When your words are
in exactly one place in memory, Dom's code ties that place to your message before he answers, and all Dom can add is the
new wording (`correct_memory`, `dom/memory_correction.py`). He can't pick another line, note or fact, and the rest of the
line, its tags, who can see it and where it came from stay as they were.
- You get one card for that message, showing only that change. Until you approve it, nothing is written. The memory pass
  leaves that change to the card too, and still saves whatever else you said.
- Approving checks again that the message is yours and unchanged, and that the line or fact, and who can see it, are as
  they were. If not, the card closes with nothing written, and you can ask again. Only another correction of yours takes
  the place of a waiting one. An edit Dom thinks of himself doesn't.
- Only words you typed yourself count. A forward, a `>` quotation or something Dom said or read can't pick a line.
  If the words occur twice, Dom can't pin the correction to one place. When replying to a message, say "in your notes"
  to make your intent clear. A reply to a draft card or a draft you selected in the dashboard stays with that draft.

**Small edits read as one line.** When an edit only changes a few words of a line, the card shows that line once. In
Telegram it starts with `~`, with the dropped words as `[-old-]` and the written ones as `{+new+}`, as
`git diff --word-diff` marks them; the dashboard strikes through the dropped words and underlines the written ones,
for soul and world edits too. When the two lines have less than half their words in common, only their spacing differs,
or one of them already holds one of those four marks, the card shows the old line and the new one. Added and removed
lines show as before. The silent **📝 Noted** message in your DM, which tells you what the background memory pass
saved from it, follows the same rule: a line the pass replaces with a small edit shows once, as "Edited in NOTES.md: …"
with the same marks, and unchanged words far from a change give way to "…" on a long line. A bigger rewrite shows as
"Saved in …" and "Removed from …", and the note of it Dom keeps in your DM history always has both lines.

**No cut lines.** In your DM, Dom's `search` gives note lines whole. He changes just the words that differ, and an
edit of his that leaves a line cut off mid-way is refused, as is one that drops a line's end without the reason saying
text is removed.

What it looks for:

| Check | How | The fix |
| --- | --- | --- |
| Two lines that disagree | Lines about one subject (the note's person, place or project, a linked entity, or two rare words in common) with a conflict the word check sees (another date, month, name or number, an open status against a done one, a negation), confirmed by Jev | A question to you in your DM (below) |
| A dated plan you contradict in your DM | The background memory pass finds an alternative in your own message and keeps the existing dated plan in place | A question to you in your DM with the saved plan and the version from chat |
| Lines about what Dom can do | A line under a heading about Dom, or naming Dom or an assistant with words like can, sees, connected, access, is read by Jev with its heading. Your own rules about Dom ("never call me X") stay | Remove the line: Dom's capability sheet says what Dom can do |
| A previous assistant's residue | To-do wording ("unanswered", "reminder delivered", "item completed", "offered to"), ids from another system (`goal_2a79f`), an assistant's name as the one acting, judged by Jev | Remove the line |
| Duplicates | The same text twice, or two lines sharing at least two rare words that Jev says repeat each other | Remove the copy, only when the line kept is read everywhere the copy is (a `MEMORY.md` line is read in every chat, a private note only in your DM, a person's note, by id or by handle, wherever that person is), and never a core memory |
| Jokes and digs saved as facts | A running joke, a bit or a dig in a note comes back from Dom again and again as true. Jev alone decides, reading every line that isn't a core memory under its note and heading (no word filter), and only a sure verdict counts. A plain fact stays, however blunt or funny, as do your own wishes about teasing. Without Jev nothing is flagged | A line that is only the joke: remove it. A line that wraps a real fact in a joke: remove it too, and the card says the line may hold a fact, to reject it and tell Dom in your DM what to keep (he rewords it as a memory edit, with `memory_checkup` below). A joke never makes the doctor remove another line as a copy of it. Like every fix, nothing changes until you approve |
| Out-of-date lines | A past date in a line about a plan, "next week" or "tomorrow" in a line at least 21 days old, "pending" or "preparing v2" in one at least 30 days old, confirmed by Jev with today's date and the day each line was first seen. Lines with `(until …)` are left to the code that moves them out | Remove the line |
| Export dates | When at least five approved facts from one import, and half of them, end with the same `(Sep 2026)`, that is the day the other assistant exported them; a line that uses it as a start date ("since Sep 2026", "from Sep 2026", "started Sep 2026", "taken on Sep 2026"). Any other use stays: "trip to Japan in Sep 2026" may be a real date | The same line without that date |
| Double bullets | `- - text` | `- text` |
| Notes almost full | A capped note past 90% of its limit (never a place, project or goal note: those make room) | One notice to you, and the Memory health line; it warns again only after the note drops below 85% |
| A tight `USER.md` or `NOTES.md` | Either at 95% of its limit: the memory model proposes merging lines that say the same thing and shortening wordy ones, once per version of the note and not while the doctor's fixes to it wait for you. An edit is kept only when it merges at most 4 lines under one heading with one source tag, is shorter (a rewording of one line by at least 25 characters or 20% of it), keeps every detail of each line it replaces (every content word, name, number and date) with each line's content words, numbers and dates together and in order (so a merge keeps the right amount with each person), and touches no core memory. The model is asked once per version of the note: its answer is kept, so an edit the day's room leaves unfiled is filed on a later run without asking again, and a spend hold after one note's answer keeps that note's edits | One fix per merge or shortening ("Tidy-up: …"); a line it replaces lands in the former file when you approve |

It stays quiet on what the audit of a real home showed to be fine: an entity link with no note file (entities can
live in the index alone), a group's line that carries its own `{chat <id>}` tag, untagged lines in place, project and
goal notes (they are yours by design), and journals and former files (records, never fixed).

**Two lines that disagree.** Only you know which is right, so Dom asks: one short message in your DM with both
lines and their notes, and three buttons, **1 is right**, **2 is right** and **Both are true**. A tap on 1 or 2 files
the removal of the other line as a memory edit and approves it in the same tap, so it is checked and recorded like any
approval; **Both are true** leaves the notes alone and that pair is never asked again. You can also answer in words:
the question is in the DM's history, so Dom reads your answer on the next turn and proposes the edit with the usual
approval card. Dom asks at most 3 questions a day, one at a time, at least 3 hours apart, when Dom is online in your DM
and it has been quiet for 15 minutes. Running a memory check with **Run now** preserves the time Dom last asked.
A question unanswered for 2 days stops waiting so the next can come (its
buttons still work). A tap checks that both lines are still as they were asked; if either changed, Dom says so,
changes nothing and closes the question. A pair is asked only when the DM may show both lines: never a line tagged to a
group or another chat.

**A date from chat differs from a note.** Dom checks the notes before agreeing and asks whether the date moved. If
the memory doctor is enabled and the owner only contradicts a dated plan in `USER.md` or `NOTES.md` ("nope, that was
last Saturday"), the background memory pass leaves the line in place and queues the two versions for the same
question flow. An explicit change ("move the dentist to Friday", "the sample meetup is now Friday") updates the note
directly. The hold applies while the memory doctor is on. Dates such as `5 may with friends` count even in lowercase.
The plan needs its own date in addition to any `(as of …)` or `(until …)` tags. Choosing
the saved version keeps the plan as written. Choosing the chat version approves a replacement of the dated line,
keeps its `(until …)` end date, and keeps the previous wording in its former file.

**Cost and pace.** A run starts at most every 6 hours. Lines go to Jev (the decisions model triage uses) 20 to a
decision, at most 10 decisions a run, each recorded as memory usage and under the spend rules; a decision the spend
rules hold back, or a Jev outage, ends the run (nothing is lost: the next run, after at least 30 minutes, picks up
there). Jev's answers are kept in `doctor_verdicts` by the text it judged, so a line is paid for once; the content
checks look again only at notes that changed since their last full check (a pair needs one of its lines in one), and
the out-of-date check reads every note but asks Jev about a line again only in a new month; the joke check reads every
note too, notes checked before it existed included, and asks about a line once (a large set of notes takes a few runs
the first time). A question about two lines waits while a joke card on one of them is open, and is asked if you
reject that card. At most 12 fixes are filed a day, and none while 20 of its fixes wait for you. Without Jev only the checks that need no model run
(double bullets, export dates, exact duplicates, full notes), and no note counts as checked, so once Jev is there (a
config reload can add it) every note gets the full check. A fix that couldn't be filed in a run (the day's cap was
reached, or a note couldn't be read just then) leaves its note to be looked at again, and a question whose note
couldn't be read waits for a later moment: only a line that is really gone, or a fix the proposal rules refuse, is
closed. Each problem is recorded once in `doctor_findings` by its kind and its exact line, so a fix you rejected is
never proposed again; a finding is settled when you decide its fix (or answer its question), and its note text is
blanked 30 days later. Its fixes waiting for you don't count toward the 10 memory edits Dom may have waiting from chat
turns, so an answer in words still gets its card. **Run now** on the Memory page's health line (Review tab) starts a
run at once.

**Spend and failures.** The doctor is background work: like the organizer and its Jev judge, it stops at the monthly
spend cap and at the memory area's monthly limit even in your DM, where the daily cap doesn't apply unless
`cap_owner_dm` is on. A run that fails tells Dom in your DM ("The memory check failed: <reason>; it will try again"),
once until a run succeeds again, shows on the health line as the last attempt failing, with its time, and is tried
again at a downtime at least 30 minutes later.

### Talk it through

When something about Dom seems off, tell him in your DM: "why do you keep saying that?", "you've been weird in the
climbing group lately". With `memory_self_edit` on, Dom has a `memory_checkup` tool there (`dom/memory_checkup.py`) for
it. For the chat you mean (your DM when you name none) it gathers:

- the note lines that chat's prompt reads, and any note line holding the words you quoted, marked when that chat never
  reads it;
- the doctor's checks on them: jokes and digs saved as facts (core memories included here, since you're asking),
  leftovers about Dom or from another assistant, copies, lines that disagree, out-of-date lines, export dates and
  double bullets;
- from the chat's latest 200 messages: how many of Dom's own echo each line, the phrases he repeats in at least three,
  and, for words you quoted, who said them.

Dom then says where the behaviour likely comes from and offers fixes. The tool changes nothing: each memory change is
Dom's own `propose_memory_edit`, on its approval card as above. It never explains more than it found: an echo or a
verdict is a lead, and Dom says so when nothing in the notes accounts for it.

The check-up shares the doctor's kept Jev answers. It asks Jev about jokes only for the lines most likely to explain it
(the ones you quoted, the ones Dom's messages echo and the chat's own note), at most 6 decisions, recorded as memory
usage and under the same spend rules as the reply asking for it; every other check, and every other line, shows only
what the doctor already judged, so a line with no check isn't cleared. Without Jev it still shows echoes, repeated phrases, exact copies and
formatting, and calls no line a joke. Messages from other chats come as one-line previews, media Dom made there is
left out, and so is anything said under a status of yours, as in your DM's search. A reply that looked at another chat
counts as having read outside content, so a message to another chat then waits for your Approve.

## Notes with room

Place, project and goal notes are not loaded whole into prompts (Dom reaches them through the knowledge index), so
their 1,400-character limit is soft: it governs how much a note holds at once, not prompt size. When a write would
take one past its limit, its oldest lines move to the note's **archive** (its former file, below) in the same change,
instead of the write being refused.

- **Who makes room.** The import organizer, edits or facts you approve, and your saves on the Memory page can make
  room. The owner-DM memory pass writes only to `USER.md` and `NOTES.md`. A group's or a friend's memory pass
  never moves lines to an archive. Its write is refused for size, and the new line waits until there is room.

- **Which lines move.** Only a line the note already held: never the line being written, a core memory or a heading.
  Oldest first, by the day the memory doctor first saw the line (a line it hasn't seen yet is new, so recent), then by
  its place in the note (lines are appended, so earlier is older). Lines first seen more than 30 days ago move until
  the note is within 1,400 characters.
- **When a note may grow.** When every line left that could move is recent (first seen within 30 days), the note may
  stay past 1,400 characters, up to twice that (2,800). Past 2,800 its oldest recent lines move too. A note is full,
  and the write refused, only when its core memories and the new lines alone pass 2,800 characters. The Memory editor
  accepts up to 2,800 characters before saving and flags drafts above 1,400 that may move older lines to the archive.
- **Nothing is lost.** A moved line keeps its source, entity and core tags and is marked `archived`
  (`- Swims at the lake {any} [former 2026-12-01: archived]`). Search (the knowledge index) reads the archived lines of
  place, project and goal notes as facts of the note, under the note's own rules: an untagged line is yours alone,
  `{any}` is shared, a `{chat <id>}` line stays in that chat. Lines that were replaced, removed or ran out of date are
  not facts any more and stay out of search.
- **One change.** The note and its former file change together. The change is written down first
  (`<note>.pending.json` beside the note: the note and its archive by name, the note before and after, the former
  file before and after), then the
  former file, then the note, then the record goes. After a crash Dom finishes the change at start-up (or before the
  note's next write) only when both files are exactly as the change left them at some step.
- **A record is checked before anything is written from it.** Dom finishes a change only from a record that is one
  Dom could have written for that note: exactly its fields, each text; the note and its archive by their own names;
  an archive after the change that is the archive before it with former lines added; each of those a line the note
  held before; and every line the change takes out of the note among them. A record that can't be read, or doesn't
  hold together (a field missing, empty or of the wrong type, another note's path, an archive it would cut, a line it
  would drop or make up), is set aside as below with both files left exactly as they are.
- **When recovery can't be sure.** If either file was edited by hand in between (while Dom was stopped), Dom
  keeps every copy: neither file is overwritten or cut, and a line only the change held
  (one it moved, or one it was adding) that neither file holds any more is added to the former file, a moved line as
  the change wrote it and an added one marked `kept from an interrupted change`. A duplicate line is acceptable; a lost
  line never is. Either way the record is kept beside the note as `<note>.unsettled-<time>.json`, and the note waits
  for your
  look: no more lines move to its archive (a write that needs room is refused for size) until you save the note on
  the Memory page. Open Edit and use **Save unchanged** if the text looks right. The save renames the record
  `<note>.settled-<time>.json`, still kept.
- **What you see.** The import organizer's "Imported memories organized" notice says how many older lines moved and
  from which notes ("Made room by moving 2 older lines to the note's archive, still searchable: places/home.md (2)").
  The Memory health data (`GET /api/memory/doctor`) lists each note with lines in its archive (`archives`: how many
  and the last day one moved) and each note waiting for your look (`needs_look`); the Memory health line on the
  Review tab shows both ("Made room: places/home.md (12 lines, last 28 Nov)", linking to the archive, and "Needs a
  look: places/home.md", linking to the note).
- **Dated lines.** An archived line whose `(until YYYY-MM-DD)` has passed expires like a line in the note: the daily
  sweep marks it `expired` instead of `archived`, and search stops finding it.

`USER.md` and `NOTES.md` are read in every owner-DM prompt, so they stay tight instead: at 95% of its limit the memory
doctor proposes a tidy-up for you to approve (see [The memory doctor](#the-memory-doctor)).

## Layered memory

Layered memory replaces the capped note files with facts in the database. Each fact has a page, says who said it and where, and keeps its history. It is off until you set `[memory] layered = true` (see [Configuration](../reference/configuration.md)).

- **Three layers.** *Always in mind* is read on every turn, within a soft budget (`always_in_mind_tokens`, 2,000 by default). *Recalled when needed* holds one page per person, group, place, project or goal: the pages of the people in a chat are loaded, and other facts come back when something said matches them. *Archive only* holds old wording and replaced facts. Memory never fills up: overnight Dom keeps *Always in mind* to about two thirds of its budget, the facts that matter most first (yours, ones you confirmed, ones he uses), moves down what nobody mentioned for three weeks, moves up what he keeps recalling, and logs why for each.
- **What comes back during a chat.** Dom takes up to 24 search terms across the messages that just arrived, giving short follow-ups a chance alongside longer messages. He checks simple word forms such as “lantern” and “lanterns” and looks for pairs of characters in Chinese and Japanese. He adds at most eight current facts the chat can see, skipping facts already in the prompt. This lookup runs locally. It checks a limited set of matches, so it can miss an older fact in a large collection. You can still look it up in Memory.
- **When a fact counts as used.** A strong match counts once when Dom records the first delivered message of a reply. This includes facts already in mind. Retries and extra bubbles in that reply add no further uses. A failed send, silence or a reaction alone adds none. A fact that was deleted, corrected or made private before delivery has to match again on a later turn.
- **Who can see a fact.** By default, a fact stays where it was said. Something you tell Dom in your DM is for your DM only. Something a friend tells Dom in their DM stays in that DM and yours. Something said in a group stays in that group. A person's page can be set to *Only your DM* or *Anywhere*, and only you can widen a single fact.
- **How sure Dom is.** Each fact knows who it came from (you, someone else, Dom's own guess, an import) and when Dom last heard it. In chat, a fact that was imported or second-hand and never confirmed, or one last heard over six months ago, is one Dom treats as "if I remember right". Now and then, when it fits, he checks one important old fact about you in passing ("still at that job?"), one at a time; saying it still holds counts as confirming it.
- **Undo.** Every change (a chat's memory pass, an import, the overnight move, your own edit) is one unit you can undo. If you undo Dom's move of a fact out of (or into) *Always in mind*, or move one yourself, he asks before moving that fact again.
- **Forget** deletes a fact and wipes its wording from the change log. The log keeps one line saying a fact was forgotten.
- **When someone else asks Dom to forget something.** A friend or group member can ask in the chat ("forget what I said about my job"). The memory pass that follows handles it, so it can take a few minutes.
  - Their own words go without asking you: they said it themselves, nobody else did, and you never confirmed it. The same must be true of its earlier versions, and Jev must be sure that is what they asked. The fact, its earlier versions and any check-in or news Dom planned from it are gone for good. The messages behind it leave Dom's search and his nightly reading. *Recent changes* keeps one line saying who asked, not what it was.
  - Otherwise you decide. If someone else said it too, they had forwarded it, they wrote as the group, you confirmed it, it is Dom's own guess, or it isn't clear what they meant, an **Asked to forget** card in the Inbox offers **Forget for good** or **Keep it**. Nothing changes until you answer.
  - Something they take back before Dom has filed it is never filed.
  - The messages stay in the Telegram chat and in Dom's chat history, and anything already in his journal stays there.
- **Dom's own life stays apart.** His journal, interests and feelings about people are never facts about you or anyone else.

- **Writing.** With layered memory on, the memory pass after a chat proposes facts, and code checks each one before it is filed, as one change you can undo:
  - A fact someone *said* must come from a message a person wrote in that chat, never from Dom's own reply. One that doesn't waits in the Inbox. A reason or purpose that nobody in the chat gave ("…, to leave room for kiln firing" when only Dom said that) is cut from the fact before it is filed. When the words don't match what anyone wrote, Jev reads the chat and keeps a reason a person stated or clearly implied in other words; with no sure answer the reason is cut.
  - From your DM, Dom can file onto any page: yours, a person's, or a place, project or goal. A person's page is one Dom already has, or someone who wrote in the chat.
  - A change to a fact needs a message a person wrote in that chat. A change to a fact you confirmed, or to a dated plan, is made only from your own words in your DM (for a plan, only when you ask for it). Anywhere else it becomes one question in the Inbox.
  - **Your note wins over an old plan.** When you ask Dom to note something in your DM ("note that my dentist is on 20 Dec", "jot down…", "remember that…"), or correct yourself in so many words ("correction: the stall is B-28, not B-27", "oh wait, I meant Sun 17 Jan for the fair, not Sat 16 Jan": Jev confirms it is your own correction, not something you're passing on, and without a confident answer the plan waits for you in the Inbox), and it clashes with a dated plan he already had, your note replaces that plan, as a change you can undo from *Recent changes*. Only the plan your request is about can change: something else in the same chat, a forwarded message, a question, a passing "nope, that was last sat", what someone else said ("Alice texted it's B-28"), a "remember to…", anything from someone else, or a group chat can't change a dated plan.
  - One change is one question. A fact with a change already waiting for you, in the Inbox or in Waiting, gets no second card: the memory pass asks nothing about a fact Dom's own edit card waits on, and Dom files no edit card for a fact the pass already asked you about. When Jev is sure your message is your own correction of that fact, the pass applies the change itself and Dom's card closes with it; when it is unsure, Dom's one card waits for you. Until you answer, Dom's memory in your DM shows the waiting change where the old words stand ("…walk on (pending the owner's OK: Sat 30 → Sun 31) Jan 2027"), so he says it is waiting rather than giving the old version as settled. A correction to [words you picked](#the-memory-doctor) always goes to its card, however sure Jev would be, and the pass files nothing for it even after you turn it down.
  - A dated fact whose day moves keeps its end in step: "Sat 23 Jan 2027" moved to "Sun 24 Jan 2027" now runs until 24 Jan, whether the memory pass, an approved edit card or an accepted Inbox card moved it. Only one sure move between full dates moves it; with several dates, or a day named without its year, the end stays as it was filed.
  - An update keeps the fact's lock, dates and kind, and never lets more chats see it than before.
  - A fact that changed while the pass was thinking (you edited it on the dashboard, say) is left as it now is: your change wins.
  - The note files are no longer written.
  - A pass reads at most 100 messages, the oldest unread first. When more are waiting, the next pass follows a few minutes later until the chat is caught up.
  - When the model's answer can't be read, or the provider refuses those messages (a content-policy refusal, too much text), nothing is filed and the same messages are tried again a few minutes later. After three such tries in a row Dom moves on, and a note in your DM says which chat and days he couldn't take notes on. A busy, down or misconfigured provider never counts.
- **Memory edits and the memory doctor.** With layered memory on, the [memory doctor](#the-memory-doctor) reads the facts Dom uses (not the frozen note files), and each fix it files is a card on one fact. Dom's own `propose_memory_edit` works the same way: `old` names a fact by a few of its words (or `fact`, its id from `memory_checkup`), *replace* rewords it, *remove* takes it out of what Dom uses, and *add* puts new words on a page, for your DM only until you widen it. Nothing changes until you approve. Approving changes the fact as your own change, which *Recent changes* can undo: a removed fact moves to *Archive only*, marked no longer true, so it leaves the prompt and search at once and no restart brings it back. A copy merges into the fact that says it all, and a plan whose day has passed moves to the past. Edits to Dom's journals stay note edits. When two facts disagree, Dom asks you which one is right, as for notes, and your tap takes the other one out.
- **What else reads the facts.** Once the notes have moved, everything that compares or reuses what Dom privately knows reads the facts, by who may see them, not the frozen note files: the leak check and the local checks for private text in public files, plugin inputs and URLs (for a chat, only what that chat may not read), the public journal and Dom's own-work plan (only facts shown everywhere and not about a person), the private journal (the facts on your page), the nightly noticings (your DM's facts and facts shown everywhere; a group's only when that group is approved), and an import's duplicate check (every fact, set-aside ones too).
- **Cards from before the move.** Note edits still waiting when the notes move (Dom's own, or the doctor's) would change a copy Dom no longer reads, so they close on that start as **note moved to facts**, each with a line in your DM's history. The memory doctor then checks the facts and files fresh cards. A doctor question about two note lines that you answer after the move changes nothing and says so.
- **Imports.** Approved imported facts are filed on your page, *Only your DM*. A fact that looks like a password, PIN, code or key is held back, and its words are kept nowhere: not in its Inbox card, and not in the import queue's records.

**On the dashboard.** With layered memory on and the notes moved, the Memory page (`/app/memory`) shows the layers instead of the note files:
- **Memory** shows *Always in mind* (one line says how many things Dom keeps in mind; tap it for the tokens and the room he leaves, or its (i) for how upkeep works), the pages, and *Recent changes*. Each change has its own **Undo**.
- **A page** lists its facts by layer. **Add a fact** puts your own words on it, confirmed, in *Always in mind* or *Recalled when needed*, for your DM only until you widen it. **Merge with…** folds another page about the same thing into this one, and a page whose name nearly matches another ("Harbour Café" and "The harbour cafe") suggests it. A merge keeps every fact, its history and exactly who could see it, sends later links and new facts to the page that stays, and can be undone from *Recent changes*. A person's page tied to their Telegram account is always the one that stays. Its *Who can see its facts* setting applies to every fact on the page that has no setting of its own, including the ones already there. On a person's page, *Anywhere this person is* lets their group facts follow them into other chats they are in. On a place, project, goal or topic page, *Every chat, for facts said in a group* lets those facts reach every chat. Facts said in a DM stay where they were said either way.
- **Clicking a fact** opens it. You can reword it, mark it *It's right* (confirmed), mark it *No longer true*, move it to another layer or page, set who can see it, choose whether Dom may move it on his own, read its history, or **Forget** it. Forget asks first. Showing a fact to more chats than where it was said is your choice alone. The dashboard refuses any widening of a fact shaped like a password, PIN, code or key, whether it comes from the fact's own setting, its page's setting, moving it to another page, or rewording it.
- **Inbox** holds everything that waits for you in memory: what Dom couldn't place on his own (disputed facts, facts with no clear page, changes to facts you confirmed, facts he'd like to move out of mind, facts someone asked him to forget, lines from his journal, imports), and the edits and imports that wait for your yes or no (memory edits, soul edits, imported reminders). A row of pills shows one kind, and the Inbox's count covers them all. You answer each card in place. On a phone, Library's Briefs, Files and Media sit behind **More**, so Memory, Inbox and Dom's life stay on screen.
- **Dom's life** replaces the World tab, and its old address leads there. It shows his feelings about people (kept here, never on anyone's page), his interests (you can only remove a line), his world, and his recent journal. Each night, when the journal entry expresses a feeling about a person or group, Dom may add up to three short lines about it, and you can remove any of them. Nothing in the journal is filed by itself: **Copy to my page**, on a journal entry (shown with its date and mood), opens it in an edit box to reword so it is about you, and **Save to my page** files your words on your page, *Only your DM*. The places his life sheet names (his bakery, his cafe), and places with a reference photo, stay on this page and never become pages of your memory. The World conversation is one link away.
- The note files, the soul file and imports are still one click away. Once the notes have moved, search (yours and Dom's) leaves out the frozen note files the move read, and their pages and facts answer instead; Dom's own files (his soul file, `WORLD.md`, `INTERESTS.md` and his journal) still show.

**Moving over.** `dom memory migrate <home> --dry-run` prints how many lines would go where, with counts only.

On the first start with `layered = true` (or with `--apply`, which also needs `layered = true`), Dom first finishes any interrupted note change. If a note still waits for your look on the dashboard, he waits too. He then copies every note file, untouched, into `memory/_pre_redesign_backup/<time>/`, with your private notes going to `private/_pre_redesign_backup/<time>/`, and moves the notes over once.

Each line keeps the audience it had, never a wider one. The same words twice on a page become one fact only when their audience, kind and dates match too: two plans worded alike with different end dates stay two facts. Lines Dom never showed in a chat before, such as replaced lines of a person's note, stay in your DM. A line Dom can't place waits in the Inbox, and the import queue is left for the importer. A note's header (the `---` block at its top) only says whose note it is, so it is never moved.

On each later start, lines written to the notes since the move are moved too, once each; a fact you forgot never comes back. Forgetting a fact also removes it from the old notes and the backup.

To go back, set `layered = false`: the old notes are still there, as they were when you moved.
