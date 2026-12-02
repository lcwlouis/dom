# Memory file formats

Everything Dom remembers is Markdown in the instance home. This page documents the line format the notes use and the
journal archive, for people editing files by hand and for the dashboard.

## Note lines

People notes (`memory/people/<id>.md`), chat notes (`memory/chats/<id>.md`), entity notes under `memory/places/`,
`memory/projects/` and `memory/goals/`, `memory/MEMORY.md` and the owner's
`private/USER.md` and `private/NOTES.md` are bullet lists. A line may end with metadata groups in braces:

```
- Works as a nurse (as of 2026-11) {chat -100123}
- Hates surprises {any}
- Plans a trip to Japan (until 2027-04-30) {chat -100123} {entities person:123|place:japan|goal:take-a-break} {core dom 2026-11-25: she talks about it all the time}
- Loves tea {core owner 2026-11-25}
```

| Group | Meaning |
|---|---|
| `{chat <id>}` | Told in that chat. Shown only in that chat's prompt (the owner's DM sees every public line). |
| `{any}` | General and not sensitive: the person would share it anywhere. Shown wherever the person is. |
| none | An older line, or one typed by hand. In a person's note it counts as `{any}`; in a chat's note it stays in that chat; in a place, project or goal note it is yours, for the owner DM only. |
| `{core owner DATE}` | A core memory the owner pinned. Dom can't unpin it. |
| `{core dom DATE: why}` | A core memory Dom chose, with the day and his reason. |
| `{entities person:ID\|place:slug\|project:slug\|goal:slug}` | The people, places, projects and goals this fact links. Slugs use lowercase letters, digits and dashes. |

A group counts wherever it stands in the line (`- Secret {chat -100123} (confirmed)` is tagged to that chat), and every
prompt, search result and summary shows the line without it. Source, entity and core groups never count toward a file's size limit. `MEMORY.md` is
read in every chat, so it refuses `{chat ...}` tags. The owner can change any tag by editing the file.

People, chat and entity notes carry source tags. When the memory pass writes anywhere else (`MEMORY.md`, the owner's
`private/` notes) the tags in its text are dropped, and it can never write a `{core ...}` group in any file: a replace
takes the new line's tag from the new text alone (the old line's `{any}` or `{chat ...}` does not carry over).

`(as of YYYY-MM)` and `(until YYYY-MM-DD)` are plain text in the line. The daily upkeep job moves a line whose `until`
date has passed to the former file. Core lines never expire.

### What notes never hold

Notes hold facts about people and Dom's life, never about what Dom himself can or cannot do (the tools he has, what he
can see, send or run, what a setting allows). Dom's code writes that fresh into every prompt as the `<capabilities>`
sheet, and a note's copy would go stale the day a setting or an update changed it, then argue with the sheet. The
memory pass, the memory import organizer and the journal summaries are all told so, and the memory pass and the
import organizer also refuse such a line in code:

- **A bare claim is refused.** An add, replace or pin whose text says Dom (or the bot) can, can't, can no longer, has
  no or has gained something among his own abilities: "Dom can't see videos", "Dom can browse the web", "Dom's tools
  are limited". In Dom's own memory pass "I" and "me" are Dom, so "I can't see photos" is refused too, but only on a
  line that is his alone (not reported speech, a quote, a "Name:" line, or a line naming someone else).
- **A rule or permission someone else states or gives is kept.** It is their directive, not Dom's ability: "Lou said
  Dom can't send stickers in the work group", "Lou allowed Dom to send photos to the family group", "Lou lets Dom use
  the desktop for shopping research". The giver has to be someone: "the setting lets Dom read screenshots" is refused.
- **In an import, "I" and "me" are the owner.** The import paths never apply the first-person check, so "I can't see
  photos" is the owner's fact and is kept.
- **Nothing approved disappears unseen.** The import organizer collects every line it left out and lists it in the
  import's "Imported memories organized" notice to the owner, which also goes into Dom's own context.
- **The USER.md rewrite never removes a line already in the file.** It only refuses new ones; a rewrite that drops
  one is refused (see [When a note is full](#when-a-note-is-full)).

Facts about other people ("Sam can't send photos while driving") are untouched. A line the owner types by hand is the
owner's own.

## Entity files and the graph index

People keep their existing numeric files. When the background memory pass first needs a durable place, project or
goal, it may create `memory/places/<slug>.md`, `memory/projects/<slug>.md` or `memory/goals/<slug>.md`. Each fact line
records every entity it is about; entities on the same line are linked. The source chat tag remains the privacy
boundary, so a group or friend's DM can retrieve only lines tagged to it and `{any}` lines, while the owner DM can
retrieve all public lines. Three rules close the gaps a tag cannot: every line of `memory/chats/<id>.md` belongs to that
chat alone, whatever its tag says; an untagged line in a place, project or goal note is the owner's, for the owner DM
only (`{any}` shares it), and a group's memory pass neither sees nor changes it; and another chat sees a person's note
only when that person is in the chat, the same reach as the notes prompt. A chat's memory pass (its size-limit
follow-up included) rewrites or removes only the lines of a place, project or goal note tagged to that chat: an
untagged line there is yours, and an `{any}` line may be too, so it never touches either.
The filter is SQL in code on every mode (keyword, meaning, entity) and on `related`, never prompt text.

SQLite is a rebuildable index, not the source of truth. It records each fact's file, line, source chat, dates, entities
and links, and indexes messages for retrieval. Messages are read incrementally past a cursor; an edit or delete drops
the message's facts in the same transaction, and a rare chunked sweep catches removals from any other path. A vector
belongs to a line's text, so a line that survives an edit of its file is never embedded again. `dom rebuild-index HOME`
rebuilds it from Markdown and message history.
Search mode `keyword` is the fast default; `meaning` blends BM25, embeddings and the same recency weighting, drops hits
under `knowledge.min_similarity` and `knowledge.min_score`, and labels each hit strong, good or weak; every mode sorts
strictly by score; `entity` returns everything visible about an entity and the entities linked on those facts. Entity and core groups are stripped
before a model sees a note.

The dashboard's `GET /api/memory/file` and `POST /api/memory/save` return the raw file text in `content` (groups
included, for the editor) and `entities`, a map from each `kind:key` a line links to the name to show (a person's name,
else `Person <id>`; a place, project or goal as its key with dashes read as spaces). The exact group syntax a
preview parser matches is `{entities REF(|REF)*}`, where `REF` is `person:<digits>` or `(place|project|goal):<key>` with
`<key>` made of lowercase letters, digits and dashes (1 to 64 characters, starting with a letter or digit). A group may
stand anywhere in the line, with the space before it hidden along with it.

### Preferred names

A person's **preferred name** (`people_identities.preferred_name`) is what the People list and the "about" chips show.
It is the owner's alone to set and needs no approval card, because it changes a label and never a remembered fact: the
numeric profile path `memory/people/<id>.md`, the display name and the note's lines, tags and audience stay as they were.
It is one line of at most 40 characters, kept in one Unicode spelling (NFC), without `{ }` or `< >`.

The Memory page sets it at once on the open person note (`POST /api/memory/preferred-name`, behind the dashboard's auth,
same-origin and JSON checks).

In the owner's DM Dom has the same change as a tool (`set_preferred_name`), and a tool call changes nothing: it sends the
owner a confirm card in his DM naming the person and the exact new name ("Set Robin's preferred name → “Rob”? (person
7)"). Only the owner's tap on that card sets it, checked in code (`dom/preferred_name.py` `NameCards.tap`): his user ID,
his DM, the card's own message, and a single-use token that is bound to that person and name, kept only in memory (a
restart forgets it) and expiring with the card (`menu_card_minutes`, or 48 hours when cards stay until closed). Whatever
led Dom to the call, the owner's words, a forward, a quote, an import, a note, a website, a search, a tool result or a
background job, can at most produce a card. Dom's own proposals to rewrite a remembered fact still go through the
approval cards (`propose_memory_edit`).

## Everyday local knowledge: `memory/LOCAL.md`

A short public file of the everyday facts and usage rules of where the owner lives: how people there text, the words
that are used and what they mean, food, transport, housing, school and the calendar. It is free text (not note lines),
up to 8,000 characters, edited by the owner on the Memory page (Shared memory → LOCAL.md) and never by Dom: no memory
pass, memory edit or tool writes it. Every chat reads it, groups and friends' DMs included, in the system prefix after
`HABITS.md`; a home with no file carries no block. The prefix changes only when the owner edits the file, so it costs
one cache write and then cache reads. Saving it from the dashboard runs the private-text and credential check, so a
line copied from `private/` or a key is refused.

At start Dom copies the pack shipped for `[world] country` (`dom/packs/<COUNTRY>.md`, today `SG`) into the file, once:
never over an existing file, and never again after the file is deleted (the key `local:seeded` remembers). Another
country gets nothing until a pack for it exists, and the owner can write the file by hand. **To turn it off, delete
`memory/LOCAL.md`.** The Singapore pack's facts were checked against official sources (MOM, LTA, IRAS, MOE and SEAB,
MINDEF, NEA and the weather service, CPF Board, HDB, MAS, UNESCO); what could not be confirmed or changes often was
left out, and its first rule is not to caricature: Dom uses a particle only when the room's own line says the room does.

## Dom's world: `memory/WORLD.md`

Dom's life sheet: where he lives, where he works, his routine and his regular spots. It is a note like the others
(bullets, the same metadata groups, 2,400 characters) under four headings the starter home creates:

```
## Home and work
- Lives in a small flat near the river
## Routine
- Weekday lunch: cai fan, laksa, kopi and toast {entities place:hawker-centre}
- Thursday evening: usually gym {entities place:the-gym}
- Weekend mornings: a long walk in the park
## Regular spots
- Coffee: the kopitiam on the corner
## Projects
- A picture book about a fox
```

- **Routine lines** start with a label before the colon: a weekday (`Thursday`), `Weekday` or `Weekend`, or none for
  every day, plus optionally a part of the day (`morning`, `lunch`, `afternoon`, `evening`, `night`; `breakfast` and
  `dinner` work too). The line whose label covers the moment is Dom's "slot for now" in the turn note.
- **Options.** After the colon, a comma-, `/`- or `or`-separated list is a set of choices (`cai fan, laksa, kopi and
  toast`). When Dom has said one of them in the last two days in the same chat, the turn note tells him so and lists the
  others, so lunch and dinner aren't the same dish.
- **Places.** `{entities place:slug}` on a routine line links it to `memory/places/<slug>.md`; what that note says, as
  that chat may read it, is added to the turn note.
- **Who changes it.** The owner edits the sheet on the Memory page or the World page, and those lines are pinned like
  every hand edit. Dom changes it only through the nightly reflection, at most once a week and with a reason
  (`memory/WORLD.change.json`, written before the sheet in one atomic step and checked and written without yielding,
  records the day and reason, so a crash or two proposals at once can never open the week twice; the World page shows them), or when
  the owner talks it over with him on the dashboard: the conversation about SOUL.md and WORLD.md (opened from either
  file or from the World page) may propose one line to add, replace or remove, filed as a waiting proposal that
  changes nothing until the owner approves it. An approved one is the owner's decision, so it neither waits for nor
  uses up the reflection's week, and its line is written as Dom's (not pinned). His edit can never replace or remove a
  pinned line or one tagged to a chat (checked when he proposes it and again when it is approved), and can't write a
  `{core ...}` or `{chat ...}` group.
- **Who sees it.** The tag rules above apply as for any note: a line tagged `{chat <id>}` (by hand) shows only in that
  chat and in the owner's DM; untagged and `{any}` lines show everywhere. The block is built on every turn and sits
  after the chat window, so it never changes the cached prompt prefix.

A place may also have a reference photo, kept at `media/places/<slug>.jpg` (see `docs/studio.md`).

## Core memories

A core memory is a pinned line. It never fades, the memory pass never rewrites or drops it, and a period summary links
it. Lines the owner adds or changes on the Memory page are pinned automatically (editing only a tag doesn't pin).
Dom pins and unpins his own in the background memory pass, which runs after his reply, never before. The cap is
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
Review and focuses that card.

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
same fact: one with no verb of its own ("Thai food upsets him" for "Likes Thai food"), a person named mid-line without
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
  [Entity files](#entity-files-and-the-graph-index)). A batch starts **at most 3 new entity notes** (it is told so):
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
- **A failure.** A fact the plan ignored or didn't carry, a write that failed, a rewrite that was refused or an
  organizer reply that failed is tried again 5 minutes later, then 10 minutes after that: three tries in all, then it
  waits for **Try again**.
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
room in a full note loses its wait, so the organizer tries it afresh. Nothing else changes: a fact waiting for your
word ("Dom thinks it is already in your notes") keeps waiting for you and is never judged again (a fact that reverses
its line, "anna owes ben" for "ben owes anna", can read to the word check like the line itself, and only you can say),
and a fact stuck after three failures keeps waiting for **Try again**. No paid call is made. The next **Imported
memories organized** notice says how many got a fresh try ("After the update, Dom looked at the waiting facts again: 30
facts held for room got a fresh try."). The release is recorded in `kv` as `import:rejudged`, so this runs once, never
in a loop. (v0.9.1's look also asked Jev again about the facts waiting for your word; that is gone.)

A fact found already in your notes leaves the queue only while the line holding it is still there: the judging reads
your notes before its Jev decision, so if you remove the line meanwhile, the fact stays queued and is tried again. The
check and the queue's rewrite are one step (one store transaction, with note writes held), so a save of the note
can't slip between them: it waits the moment it takes, and lands after.

An imported routine with a schedule is always filed in your notes through the normal organizer path (room, judge and all), and an extra reminder proposal card goes to **Waiting for you** (and **Memory → Review**).
Approve a plain reminder to schedule it (a repeating card whose first time has passed moves to its next occurrence; a one-off past its time is refused). A routine that asked another assistant to do work, such as preparing a brief or monitoring a price, says
Dom can't run it on a schedule yet and can be dismissed without losing the note. Rejecting, dismissing or letting a card expire loses nothing, and only pending cards count as existing duplicates. When a cancelled reminder has the same text and schedule,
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
  stopped, as his organizer rewrites the same queue. Running it again queues nothing new: a fact already queued, or
  placed or confirmed since, is skipped.
- The organizer then takes the queue 20 facts per model call during Dom's downtime, plus at most one condense call for
  a batch whose `USER.md` rewrite is over the cap, each under the spend rules (a call the rules hold back waits 5
  minutes, a busy day waits for the next downtime). 600 facts are 30 batches: about 30 to 60 calls, more only for the
  facts that fail and are retried (at most three tries each) or that are re-planned once after finding a note full,
  plus at most two Jev decisions per batch.

## The memory doctor

While Dom is offline or asleep, and once the import organizer has nothing left to try, the memory doctor
(`dom/memory_doctor.py`) reads every note: `USER.md`, `NOTES.md`, `MEMORY.md`, people, chats, places, projects and
goals. It never reads a journal, `WORLD.md` or a former file, and it never writes a note. Each fix is a memory edit
proposal (source `memory-doctor`) with a reason, one per line, grouped by note under Waiting for you on the Memory page's Review tab and
Waiting pages, where a note's **Approve all** takes them together. Approving one is the same as approving any memory
edit, so a removed line lands in the note's former file. It runs only while **Let Dom edit his own memory**
(`memory_self_edit`) is on, the switch that lets Dom propose note edits at all.

What it looks for:

| Check | How | The fix |
| --- | --- | --- |
| Two lines that disagree | Lines about one subject (the note's person, place or project, a linked entity, or two rare words in common) with a conflict the word check sees (another date, month, name or number, an open status against a done one, a negation), confirmed by Jev | A question to you in your DM (below) |
| A dated plan you contradict in your DM | The background memory pass finds an alternative in your own message and keeps the existing dated plan in place | A question to you in your DM with the saved plan and the version from chat |
| Lines about what Dom can do | A line under a heading about Dom, or naming Dom or an assistant with words like can, sees, connected, access, is read by Jev with its heading. Your own rules about Dom ("never call me X") stay | Remove the line: Dom's capability sheet says what he can do |
| A previous assistant's residue | To-do wording ("unanswered", "reminder delivered", "item completed", "offered to"), ids from another system (`goal_2a79f`), an assistant's name as the one acting, judged by Jev | Remove the line |
| Duplicates | The same text twice, or two lines sharing at least two rare words that Jev says repeat each other | Remove the copy, only when the line kept is read everywhere the copy is (a `MEMORY.md` line is read in every chat, a private note only in your DM, a person's note, by id or by handle, wherever that person is), and never a core memory |
| Out-of-date lines | A past date in a line about a plan, "next week" or "tomorrow" in a line at least 21 days old, "pending" or "preparing v2" in one at least 30 days old, confirmed by Jev with today's date and the day each line was first seen. Lines with `(until …)` are left to the code that moves them out | Remove the line |
| Export dates | When at least five approved facts from one import, and half of them, end with the same `(Sep 2026)`, that is the day the other assistant exported them; a line that uses it as a start date ("since Sep 2026", "from Sep 2026", "started Sep 2026", "taken on Sep 2026"). Any other use stays: "trip to Japan in Sep 2026" may be a real date | The same line without that date |
| Double bullets | `- - text` | `- text` |
| Notes almost full | A capped note past 90% of its limit (never a place, project or goal note: those make room) | One notice to you, and the Memory health line; it warns again only after the note drops below 85% |
| A tight `USER.md` or `NOTES.md` | Either at 95% of its limit: the memory model proposes merging lines that say the same thing and shortening wordy ones, once per version of the note and not while the doctor's fixes to it wait for you. An edit is kept only when it merges at most 4 lines under one heading with one source tag, is shorter, keeps every detail of each line it replaces (every content word, name, number and date) with each line's content words, numbers and dates together and in order (so a merge keeps the right amount with each person), and touches no core memory. The model is asked once per version of the note: its answer is kept, so an edit the day's room leaves unfiled is filed on a later run without asking again, and a spend hold after one note's answer keeps that note's edits | One fix per merge or shortening ("Tidy-up: …"); a line it replaces lands in the former file when you approve |

It stays quiet on what the audit of a real home showed to be fine: an entity link with no note file (entities can
live in the index alone), a group's line that carries its own `{chat <id>}` tag, untagged lines in place, project and
goal notes (they are yours by design), and journals and former files (records, never fixed).

**Two lines that disagree.** Only you know which is right, so Dom asks: one short message in your DM with both
lines and their notes, and three buttons, **1 is right**, **2 is right** and **Both are true**. A tap on 1 or 2 files
the removal of the other line as a memory edit and approves it in the same tap, so it is checked and recorded like any
approval; **Both are true** leaves the notes alone and that pair is never asked again. You can also answer in words:
the question is in the DM's history, so Dom reads your answer in his next turn and proposes the edit with the usual
approval card. He asks at most 3 questions a day, one at a time, at least 3 hours apart, when he is online in your DM
and it has been quiet for 15 minutes. Running a memory check with **Run now** preserves the time he last asked.
A question unanswered for 2 days stops waiting so the next can come (its
buttons still work). A tap checks that both lines are still as they were asked; if either changed, Dom says so,
changes nothing and closes the question. A pair is asked only when the DM may show both lines: never a line tagged to a
group or another chat.

**A date from chat differs from a note.** Dom checks his notes before agreeing and asks whether the date moved. If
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
the out-of-date check reads every note but asks Jev about a line again only in a new month. At most 12 fixes are
filed a day, and none while 20 of its fixes wait for you. Without Jev only the checks that need no model run (double
bullets, export dates, exact duplicates, full notes), and no note counts as checked, so once Jev is there (a config
reload can add it) every note gets the full check. A fix that couldn't be filed in a run (the day's cap was reached, or
a note couldn't be read just then) leaves its note to be looked at again, and a question whose note couldn't be read
waits for a later moment: only a line that is really gone, or a fix the proposal rules refuse, is closed. Each problem
is recorded once in `doctor_findings` by its kind and its exact line, so a fix you rejected is never proposed again; a
finding is settled when you decide its fix (or answer its question), and its note text is blanked 30 days later.
Its fixes waiting for you don't count toward the 10 memory edits Dom may have waiting from his own chat turns, so an
answer in words still gets its card. **Run now** on the Memory page's health line (Review tab) starts a run at once.

**Spend and failures.** The doctor is background work: like the organizer and its Jev judge, it stops at the monthly
spend cap and at the memory area's monthly limit even in your DM, where the daily cap doesn't apply unless
`cap_owner_dm` is on. A run that fails tells Dom in your DM ("The memory check failed: <reason>; it will try again"),
once until a run succeeds again, shows on the health line as the last attempt failing, with its time, and is tried
again at a downtime at least 30 minutes later.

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
  he could have written for that note: exactly its fields, each text; the note and its archive by their own names;
  an archive after the change that is the archive before it with former lines added; each of those a line the note
  held before; and every line the change takes out of the note among them. A record that can't be read, or doesn't
  hold together (a field missing, empty or of the wrong type, another note's path, an archive it would cut, a line it
  would drop or make up), is set aside as below with both files left exactly as they are.
- **When recovery can't be sure.** If either file was edited by hand in between (outside Dom, while he was down), Dom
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

## Former files

When a line is superseded by the memory pass or an approved note edit, or when it expires, the old line is appended
to `<file>.former.md`
(`memory/people/7.md` becomes `memory/people/7.former.md`, `private/USER.md` becomes `private/USER.former.md`) with the
day and the reason:

```
- Works at the bakery (as of 2025-06) {any} [former 2026-03-01: replaced]
```

A place, project or goal note's former file is also its archive: lines moved out to make room are marked `archived`
(see [Notes with room](#notes-with-room)).

Former files are not in any prompt and have no size limit. The owner can read every one on the Memory page; Dom's
search reads only the archived lines of place, project and goal notes. They are read-only to the memory pass, the
owner-DM edit tool and the pin tools; they are the record of what changed.

## Journal archive

`memory/JOURNAL.md` and `private/JOURNAL.md` keep their last 30 entries. Older entries move, one at a time, into
`memory/journal/YYYY-MM.md` and `private/journal/YYYY-MM.md`, each holding every entry (`## YYYY-MM-DD`) of its month,
oldest first. The archive is written before the live file is trimmed, so an interrupted move leaves an entry in both
places, never neither.

A background job adds summaries above the entries of a month file:

```
# Journal 2025-12
Week 2025-W49: <a few sentences>
Core 2025-W49: <a core memory pinned that week>
Month 2025-12: <a short paragraph, rolled up from its weeks>
```

A week lives in the file of the month its Monday falls in. `YYYY.md` holds a year's summary (`Year 2025: ...`).
A period is summarised the day after it ended (so a late entry still lands), whether its entries are in the archive or
still in the live `JOURNAL.md`; the job only reads the live file. A week or month needs all its weeks or months
summarised first, and a month with no entries in a week (the private journal only has days with private messages)
simply has no summary for that week. Older periods get longer spans in shorter text; the entries below the summaries are
never changed.

## The recent-life block

`RECENT.md` next to the month files holds what a reader needs, finest first, with no period left out:

```
Through 2026-02-15
Weeks:
- 2026-W06: ...
Months:
- 2026-01: ...
Years:
- 2025: ...
```

- Weeks: the last 4 weeks, plus any older week whose month or months have no summary yet.
- Months: the last 6 months, plus any older month of a year with no summary yet.
- Years: the last 3 summarised years.
- `Through` is the last day a week summary covers. It is for the code and is never shown to the model.

A coarser summary takes a period over only once it exists, so nothing falls into a gap while the next summary waits to be
written. The text changes about weekly: when a week completes, or one ages out of the window. The block reaches the
owner's DM only, after the chat window, and starts with `Latest days, not summarised yet`: each live journal entry
dated after `Through` (at most 9, each cut to 200 characters), read straight from `JOURNAL.md` with no model call.
