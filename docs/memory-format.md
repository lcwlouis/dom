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
only when that person is in the chat, the same reach as the notes prompt.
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

The organizer works through the approved facts in batches of 20 during Dom's downtime. It sees `USER.md` and
`NOTES.md` in full and the project, goal and place notes with their lines, all of them while they fit in 6,000
characters; past that, the notes the batch's facts name (by the note's name, or a line sharing words with a fact) come
first, and the rest are listed by name only. The organizer model numbers each line it writes with the facts it holds,
but those numbers are never taken on its word: every check below is by **content**.

**What "carries" means.** A fact's distinctive words are its words without stop words (function words and the generic
verbs a note line starts with, such as "has", "likes" or "prefers"), lightly stemmed ("mysteries" and "mystery",
"hiking" and "hike" match; so do "allergy" and "allergic"), with month names as numbers and numbers without leading
zeros. A line carries a fact when it holds at least 70% of those words; a word a negation governs ("not", "never",
"can't"…) matches only a word negated the same way, and a date, time or count the line doesn't repeat makes it another
fact. So a fact of up to three distinctive words needs all of them ("Plays tennis on Sundays" doesn't carry "Plays chess
on Sundays"), and a longer one may lose under a third to rewording ("Reads mysteries every night before bed" carries
"Reads mysteries at night"). The threshold leans strict because a wrong "carries" would drop a fact silently, while a
wrong "doesn't" only keeps it queued.

A fact leaves the queue only when:

- **it was placed**: the lines the plan tied to it that were written (and the reminder made for it, if any) carry it
  together, or one written line carries it. A line tagged with several facts counts only for the ones it carries; a
  line that carries none of its facts is not written at all.
- **it is already known**: a line already in `USER.md`, `NOTES.md`, an entity note or any other live note carries it,
  whatever the organizer said (a "known" entry naming a heading or an unrelated line counts for nothing).
- **it states Dom's own abilities** (see above): it is left out and reported. A fact whose only line was refused for
  stating Dom's abilities, but which doesn't itself, stays queued.

Everything else stays queued, with the reason:

- **A full note.** A line that would take `NOTES.md` (2,200 characters), an entity note (1,400) or `USER.md` (1,375)
  past its cap is not written, and its fact waits for room in that note. The other lines of the plan, in that note
  and in the others, are still written. A waiting fact is not tried again until the note changes (you edit or trim
  it, or Dom's own memory pass does) or you press **Try again**; the organizer's own writes to that note don't count
  as a change.
- **`USER.md` is never cut to fit.** The organizer's rewrite of `USER.md` must keep every line already there (a
  rewrite that drops one is refused, checked on exactly the text that would be saved); a file with a pinned line only
  gains new lines. A rewrite over the cap is sent back once to be condensed, keeping every line already there and every
  fact, unless even the shortest line that could carry one of the facts can't fit beside the lines already there (then
  no condense is asked for). The file then gets the new lines that fit, in order; the facts of the rest, and the facts
  the condense dropped, wait as "`USER.md` is full". Which facts the saved file carries is worked out again from the
  final text, never taken from the first rewrite's numbers.
- **A failure.** A fact the plan ignored or didn't carry, a write that failed, a rewrite that was refused or an
  organizer reply that failed is tried again 5 minutes later, then 10 minutes after that: three tries in all, then it
  waits for **Try again**.

A reminder is made once per fact: the queue notes it on the fact as soon as it exists, so a retry (after a full note
or a crash) never makes a second one, and the reminders themselves refuse a second active reminder with the same text,
time and source.

When nothing more can be tried, Dom sends you **Imported memories organized**: how many facts were filed, how many
were already in your notes, the notes it updated, the reminders it set, how many wait for room and in which full
notes (up to three by name, then "and N more (see Memory)", and always "Held until you make room there."), how many
will be tried again shortly, how many failed three times, and the lines left out. The same report goes into Dom's own
context as an owner event, which quotes at most three left-out lines, each shortened, and counts the rest. It is sent
again only when something new was filed or what waits changed. The Memory page's "N approved facts wait to be
organized" line names the full notes (each opens its note) and the facts that failed, with a **Try again** button
(`POST /api/memory/organize-retry {}`), and `GET /api/memory` reports them as `organizing_full` (`[{"file",
"count"}]`) and `organizing_stuck`.

Approving an imported fact and queueing it happen in one database transaction, so a crash between the two can't
leave an approved fact outside the queue.

### Re-queueing approved facts that never reached a note

Before v0.9.0 the organizer could mark a fact handled without writing it. `dom memory requeue-import <home>` finds
those facts: it checks every approved imported fact against every live note line and reminder with the same content
check, and counts them as **in a note**, **partly in a note** (the best line holds between 40% and 70% of it), **in no
note**, **already queued**, or **left out** (it states Dom's own abilities). It prints counts only, overall and per
import source, never a fact's text.

- Without flags (or with `--dry-run`) it changes nothing.
- `--apply` backs up `state.db` first (the same archive as `dom backup`, and it refuses to go on without one), then
  queues the facts in no note; `--include-partial` queues the partly-there ones too. It needs Dom stopped, as his
  organizer rewrites the same queue. Running it again queues nothing new: a fact already queued or in a note is skipped.

## Former files

When the memory pass replaces or removes a line, or a line expires, the old line is appended to `<file>.former.md`
(`memory/people/7.md` becomes `memory/people/7.former.md`, `private/USER.md` becomes `private/USER.former.md`) with the
day and the reason:

```
- Works at the bakery (as of 2025-06) {any} [former 2026-03-01: replaced]
```

Former files are not in any prompt, have no size limit, and are searchable by the owner. They are read-only to the
memory pass, the owner-DM edit tool and the pin tools; they are the record of what changed.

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
