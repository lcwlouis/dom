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
| `{core dom DATE: why}` | A core memory Dom chose, with its date and reason. |
| `{entities person:ID\|place:slug\|project:slug\|goal:slug}` | The people, places, projects and goals this fact links. Slugs use lowercase letters, digits and dashes. |

A group counts wherever it stands in the line (`- Secret {chat -100123} (confirmed)` is tagged to that chat), and every
prompt, search result and summary shows the line without it. Source, entity and core groups never count toward a file's size limit. `MEMORY.md` is
read in every chat, so it refuses `{chat ...}` tags; a tagged line already in it (typed by hand elsewhere) still shows
only in its chat, and the nightly reflection and Dom's own planning read only its shared lines. In a chat's note, a
line tagged to another chat shows in neither (only in the owner's DM), in search too. The owner can change any tag by
editing the file; a dashboard save takes effect in search at once.

People, chat and entity notes carry source tags. When the memory pass writes anywhere else (`MEMORY.md`, the owner's
`private/` notes) the tags in its text are dropped, and it can never write a `{core ...}` group in any file: a replace
takes the new line's tag from the new text alone (the old line's `{any}` or `{chat ...}` does not carry over).

`(as of YYYY-MM)` and `(until YYYY-MM-DD)` are plain text in the line. The daily upkeep job moves a line whose `until`
date has passed to the former file. Core lines never expire.

### When the memory pass removes a line

On its first reply the memory pass may remove a line of your `private/` notes only when one of these holds:

- your new messages, typed or spoken, or a line it writes in the same pass, share two words with the line, or one that
  is not an everyday word
- you asked it to forget or remove something, and the line uses a word of that request. When the reply removes only one
  line, the model's choice of line stands. A request that only points ("forget that"), and each thing a request names
  that no note mentions ("forget my job", "my locker and my job" naming two), vouches for one line, never for more:
  each other line must pass on its own. A remove spanning several lines counts each one. A request
  whose own sentence names a reminder, an alarm or a timer ("delete the 3pm reminder", "the water reminder, delete
  it") is about that, not your notes, and lets no line go
- the line has expired
- another line in those two files already holds all its words

Anything else stays. Room is made only in the tidy-up that follows a write refused for size, which leaves recent lines
alone. The tidy-up is one change: if any line it adds or rewrites is refused (a recent or dated line, a nag, a line
still too long), none of its edits is written, so the removals that went with a merge never happen without the merge.
A refused removal only keeps its line, and the rest of the tidy-up goes ahead.

Every write keeps a note's lines as bullets: a line added as `• x` or with no bullet, or a bullet replaced by text
without one, is written `- x`, and a numbered list added at once (`1. x`, `2. y`) loses its numbers. A single line
starting with a number keeps it, since it may be the fact's own words ("10. Dez"). A line already in the note word for
word is not written a second time. A rewrite of a whole note leaves the lines it keeps exactly as they were. The word check reads Chinese and Japanese as pairs of characters, and it cannot match a line written in one
language with a message in another.

The pass reads your notes and the new messages, never Dom's journal. It is told that what Dom says about his own life in
those messages is no fact about anyone else.

### What notes never hold

Notes hold facts about people and Dom's life, never about what Dom can or cannot do (the available tools, what Dom
can see, send or run, what a setting allows). Dom's code writes that fresh into every prompt as the `<capabilities>`
sheet, and a note's copy would go stale the day a setting or an update changed it, then argue with the sheet. The
memory pass, the memory import organizer and the journal summaries are all told so, and the memory pass and the
import organizer also refuse such a line in code:

- **A bare claim is refused.** An add, replace or pin whose text says Dom (or the bot) can, can't, can no longer, has
  no or has gained something among Dom's own abilities: "Dom can't see videos", "Dom can browse the web", "Dom's tools
  are limited". In Dom's own memory pass "I" and "me" are Dom, so "I can't see photos" is refused too, but only on a
  line about Dom alone (not reported speech, a quote, a "Name:" line, or a line naming someone else).
- **A rule or permission someone else states or gives is kept.** It is their directive, not Dom's ability: "Lou said
  Dom can't send stickers in the work group", "Lou allowed Dom to send photos to the family group", "Lou lets Dom use
  the desktop for shopping research". The giver has to be someone: "the setting lets Dom read screenshots" is refused.
- **In an import, "I" and "me" are the owner.** The import paths never apply the first-person check, so "I can't see
  photos" is the owner's fact and is kept.
- **Nothing approved disappears unseen.** The import organizer collects every line it left out and lists it in the
  import's "Imported memories organized" notice to the owner, which also goes into Dom's own context.
- **The USER.md rewrite never removes a line already in the file.** It only refuses new ones; a rewrite that drops
  one is refused (see [When a note is full](../concepts/memory.md#when-a-note-is-full)).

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
owner a confirmation card in their DM naming the person and the exact new name ("Set Robin's preferred name → “Rob”? (person
7)"). Only the owner's tap on that card sets it, checked in code (`dom/preferred_name.py` `NameCards.tap`): the owner's user ID,
the owner DM, the card's own message, and a single-use token that is bound to that person and name, kept only in memory (a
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

Dom's life sheet lists home, work, routines and regular spots. It is a note like the others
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
  toast`). When Dom has said one of them in the last two days in the same chat, the turn note tells Dom so and lists the
  others, so lunch and dinner aren't the same dish.
- **Places.** `{entities place:slug}` on a routine line links it to `memory/places/<slug>.md`; what that note says, as
  that chat may read it, is added to the turn note.
- **Who changes it.** The owner edits the sheet on the Memory page or the World page, and those lines are pinned like
  every hand edit. Dom changes it only through the nightly reflection, at most once a week and with a reason
  (`memory/WORLD.change.json`, written before the sheet in one atomic step and checked and written without yielding,
  records the day and reason, so a crash or two proposals at once can never open the week twice; the World page shows them), or when
  the owner talks it over with Dom on the dashboard: the conversation about SOUL.md and WORLD.md (opened from either
  file or from the World page) may propose one line to add, replace or remove, filed as a waiting proposal that
  changes nothing until the owner approves it. An approved one is the owner's decision, so it neither waits for nor
  uses up the reflection's week, and its line is written as Dom's (not pinned). Dom's edit can never replace or remove a
  pinned line or one tagged to a chat (checked when Dom proposes it and again when it is approved), and can't write a
  `{core ...}` or `{chat ...}` group. A reflection change about the same thing as a line `MEMORY.md` or the sheet keeps
  to one chat is refused, so such a line never spreads to every chat through the sheet.
- **Who sees it.** The tag rules above apply as for any note: a line tagged `{chat <id>}` (by hand) shows only in that
  chat and in the owner's DM; untagged and `{any}` lines show everywhere. The block is built on every turn and sits
  after the chat window, so it never changes the cached prompt prefix.

A place may also have a reference photo, kept at `media/places/<slug>.jpg` (see `docs/guides/studio.md`).


## Former files

When a line is superseded by the memory pass or an approved note edit, or when it expires, the old line is appended
to `<file>.former.md`
(`memory/people/7.md` becomes `memory/people/7.former.md`, `private/USER.md` becomes `private/USER.former.md`) with the
day and the reason:

```
- Works at the bakery (as of 2025-06) {any} [former 2026-03-01: replaced]
```

A place, project or goal note's former file is also its archive: lines moved out to make room are marked `archived`
(see [Notes with room](../concepts/memory.md#notes-with-room)).

Former files are not in any prompt and have no size limit. The owner can read every one on the Memory page; Dom's
search reads only the archived lines of place, project and goal notes. They are read-only to the memory pass, the
owner-DM edit tool and the pin tools; they are the record of what changed.

## The nightly journal

In the hour before he sleeps, Dom writes one entry in `memory/JOURNAL.md` and, if there were messages in your DM, one in
`private/JOURNAL.md`. The request never includes an earlier entry: shown his own past writing, he writes it again. He is
asked to write about one real thing from the day, with the routine on his life sheet as background only, and a quiet day
may be one line.

- Each reply names up to three general topics, kept on the entry's `topics:` line (short plain words, anything else is
  dropped). The next requests list the topics of the last seven days' entries as ones not to write about again. The
  public journal sees only public entries' topics and the private journal only its own.
- The public entry also gets what Dom [read on his own](../guides/desktop.md#self-directed-work) since the last run: up
  to three finished tasks, each as its goal and the first two sentences of its result, marked as an unchecked web summary,
  with links removed. The public journal is public, so each is first checked like a search query. One that is not cleared
  is left out of the journal, and stays on the dashboard as before. A night spent on your goals (a task you started
  from a noticing card) is never in it: that topic was yours, not his.
- A new entry that shares more than half of its words of five letters or more with any entry of the last seven days is
  asked for once more. The earlier entries are compared in code and not sent.

## Dom's interests: `memory/INTERESTS.md`

What Dom is into lately (at most 5), the opinions he formed (at most 8) and the topics he moved on from (at most 15).
It grows only from his own stream: his own reading, the approved groups and his journal. Nothing you add or ask for.

```
## Into lately
- how ports schedule ships (since 2026-12-04, last 2026-12-06, reading:s3f9a0c1d2e4b5a6)
## Opinions
- thinks tide tables are underrated as design (2026-12-05, journal:2026-12-05)
## Moved on
- mechanical keyboards (2026-11, chat:group)
```

- **One writer.** Only the nightly public journal request changes it, in the same model call as the entry. No other
  writer can: note edits, `propose_memory_edit`, the memory pass, the memory doctor, imports and the dashboard's note
  editor all refuse the file. When someone tells Dom "you should get into knitting", he answers in the chat and
  nothing is written; the memory passes are also told such a request is never a fact to save.
- **Every line names its source:** `reading:<task id>` (one of his own readings shown to the journal that night),
  `chat:group` (the approved groups talked that day) or `journal:<date>` (his own reflection). A line with any other
  source, or none, is dropped at the next write.
- **Checked before it is written.** Each new line must pass the same local check as an own-work topic (no name of
  anyone Dom knows, nothing from the private notes), then one Jev call for the night's new lines asks whether it
  points to a particular person or chat, reads like an instruction, or is something you asked him to take up (it
  reads the last 14 days of your DM for that). Without a decisions model, nothing new is written.
- **Fading.** An interest untouched for three weeks moves to Moved on. Repeating it in a journal reply keeps it fresh.
  Moved on is the already-done list: own-work planning and the journal see it.
- **The first night.** With no note yet, the journal is shown up to six of his own earlier readings (never a night
  spent on your goals) and may start the note from them. The note is written that night even if it stays empty, so the
  offer is made once.
- **Your control:** read it on the Memory page under Dom's life, and **Remove** a line. A removed line moves to Moved on,
  marked `removed`, and its words are kept so it never comes back, even after you remove that line too.

**In conversation.** Every chat's turn note carries one "into lately" line with two of his Into lately topics, the most
recently touched first, after the chat window. A topic he brought up in that chat in the last two days drops out of
its line. Its specific words decide, never an everyday noun like work, game, music, book or coffee: one of them is
enough for a topic of one or two ("been reading about ports" for "how ports schedule ships"), two for a longer topic,
and a topic of everyday nouns only ("coffee") needs all of them. Chinese and Japanese are matched as pairs of
characters, and two of the topic's pairs must appear ("我想去日本" does not hide "日本料理"). Opinions and Moved on (including
removed lines) never appear. Outside your DM, a topic that names someone Dom knows now is left out of the line, even if
he met them after the line was written. Only the owner's DM is told he may bring one up; groups and friends' DMs are
told never to start on them and to join in only if the chat gets there. At most once a week he makes an interest card
for your DM, about something he touched in the last seven days, after the night's noticings and without taking one of
their three places; it goes out as the next noticing opener, ahead of newer noticings, and one not sent within two days
is settled as never sent and leaves the pending list. **Let's do it** has him tell you about it from what he actually
read, and **Not now** means that topic is never carded again, nor one holding all its words ("tide tables of Europe"
after "tide tables"). A card whose topic he moved on from (or you removed), or that an earlier card already used, is
never sent. The card is made in code from the note. With `[dispatch] companion` on, a card about a finished reading
instead [says what he found](../guides/doms-own-life.md#takes-jokes-and-discoveries), drafted by one model call, and a
reading with nothing worth telling gets no card that week.

Own-work planning reads Into lately and Moved on. Its plan check also asks Jev, in the same call as the sensitive-topic
question, whether a topic is there only because you asked Dom to take it up in your DM; such a task is never planned.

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
dated after `Through` (at most 9, each cut to 200 characters), read straight from `JOURNAL.md` with no model call. An
entry's `topics:` and `nudges:` lines are left out of this block and out of the summaries.


See [Memory](../concepts/memory.md) for core memories, reviewing edits, importing notes and the memory doctor.
