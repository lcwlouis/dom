# Privacy and data storage

## In short

- **Stored at home.** Chats, notes, settings and keys stay on the machine that runs Dom. Backups hold all of it, keys
  included, so keep them somewhere safe.
- **Sent out.** Telegram carries every message. The model providers you choose get the messages and notes a reply needs,
  and so do the background jobs that write notes. With a model on your own network, replies are written at home, but
  the starter setup still sends small checks, with recent messages in them, to OpenRouter.
- **OpenRouter chat asks for zero data retention.** For any other provider, its own terms apply.
- **Everyone in an approved chat is included.** With Group Privacy off, Dom reads and stores everything said in a group you
  approve, not only what is said to him. Tell the people in it.
- **Chats are kept apart.** What a friend says in a DM stays between that DM and you. What's said in a group stays with
  that group, apart from general facts a person would share anywhere. Code enforces this, but a model decides what counts
  as general, so a leak is unlikely, not impossible.
- **You can see everything.** For 7 days by default, Dom also keeps a full record of each turn, friends' messages
  included, that only you can open.
- **Forgetting.** You can edit or delete any note. With layered memory on, friends can ask Dom to forget what they told him.

The rest of this page is the detail, one part at a time.

## On the Dom host

The instance home holds `config.toml`, the `.env` secrets, the bot's personality
in `SOUL.md`, notes, skills and plugins. `state.db` stores chat state, searchable
messages, jobs, usage, approvals, and encrypted credentials. `transcripts/` holds per-chat JSON Lines
records. Protect both the database and the transcripts as conversation data.

Saved desktop logins, owner-provided secrets (via `request_secret`), and integration
tokens are encrypted at rest with AES-256-GCM using `DOM_MASTER_KEY` in `.env`
(mode `0600`, rotatable via **Settings → Access** while Dom runs or `dom rotate-key <home>`
while Dom is stopped). E101 secrets and saved-login credentials are owner-only and
unreachable from groups or friends' DMs. Dom never sends a saved password or E101 secret
through Telegram chat, any model prompt or tool argument, any traced sandbox HTTP API
request (`/v1/browser/page/type`, `fill`, `evaluate`), any turn log, debug trace, usage
row, or Python log line (including `websockets` debug logging). Saved-login filling
always submits the form and, if a password is still in a field after the submit, clears
it over VNC; if anything fails or is cancelled after the password is typed and before the
submit, it makes a best-effort attempt to erase it over VNC before returning (a failed
attempt is possible, for example if the sandbox is unreachable). It aborts and alerts the
owner DM if focus leaves the password field mid-typing, and registers the username and password in a per-run redaction set for the
rest of that desktop task. Residual risk: once typed into Chromium inside the sandbox,
the password is present in the browser on the matched HTTPS origin. The page checks Dom
runs through the page's own JavaScript (focus, active field, form action) can be lied to
by a hostile page, so the browser's tab list, which a page cannot forge, is the trust anchor
for the site and is re-read right before each typing step. A hostile or
compromised page on that matched origin (or a compromised sandbox container/shell
during an owner task) could still capture the input, reveal it in an altered form or
screenshot that verbatim redaction cannot match, or steal the resulting session cookies.

A plugin you approved can read one of your saved secrets by name, when its `plugin.toml` declares it and you approved
that exact version ([Saved secrets](../plugins/reference.md#saved-secrets)). Dom's own code reads the value and puts it
in the plugin's request line only. It is never in a model request, a tool argument or the tool list, and Dom replaces
it, raw and in its JSON-escaped, URL-encoded, HTML-escaped and base64 forms, with `[redacted]` in the plugin's result, its errors,
its storage and Dom's log lines, so it reaches no turn log, debug trace or usage row either. Trials and checks get a
fake value. Residual risk: the approved code holds the value while it runs, and could send it out in a form Dom does
not recognise.

General notes, habits and the public-safe journal live in `memory/`, with
separate notes about people and chats. Owner preferences, personal notes and the
private journal live in `private/`. Keep personal information out of `SOUL.md`
and other shared notes. A memory import keeps no copy of the uploaded text: each
fact becomes a proposal, and only the facts the owner approves are added to
`private/USER.md`. Nothing from an import goes to `memory/`. This holds for an
export sent with `/import` or as an attached file, and for one pasted or uploaded
in the dashboard's Import memories sheet, whose "Check what changes" step reads
the text and files nothing. An export pasted into the
owner DM as an ordinary message, to reply to with `/import` later, is stored as
chat history like any other DM message.

Memory self-edit (`memory_self_edit = false` by default) is an optional,
owner-DM-only path alongside the background memory pass. When enabled, Dom can
propose edits to notes (`USER.md`, `NOTES.md`, the private and public journals,
`MEMORY.md`, people notes, chat notes, and place, project and goal notes) as a unified diff with a one-line
reason on an approval card (a line with only a few words changed [shows once](memory.md), with both marked). Nothing is written until the owner approves, and
approval rebases the proposal's change onto the file as it is by then (a line-by-line
three-way merge that compares what the edits say, so several edits to one note can be approved in turn) and refuses
if the same lines changed, if an insertion cannot be told from a repeat of one already there (including two that share lines where they
join), or if the note was deleted since (an older proposal without that mark counts as having it when its saved base is
not empty). The tool is never
offered outside the owner DM, screens public note edits locally so credentials
and `private/` notes cannot be moved into `memory/`, respects each file's size
bounds, and cannot touch `SOUL.md`, `HABITS.md`, `config.toml`, skills or
plugins. A place, project or goal note's untagged lines are the owner's alone, so an edit there can't add a `{any}` or
`{chat <id>}` tag that would share a line with other chats (editing a line already shared keeps its tag).

## WhatsApp reader on a Mac

The optional [WhatsApp reader](../guides/whatsapp-reader.md) is off until you turn it on, and reads only chats you
add one at a time. In this first version nothing it reads leaves the Mac or reaches Dom: no prompt, chat, memory or
model sees it. It reads no message text out of WhatsApp's database and writes nothing of it to disk: each run reads
the database into memory, answers with names and counts, and exits.

## Memory across chats

The background memory pass writes notes after a chat goes quiet. Which files a pass may write is fixed in code, by
the chat's scope:

- the owner DM writes only `private/USER.md` and `private/NOTES.md`;
- a friend's DM writes only that DM's own chat notes (`memory/chats/<id>.md`);
- a group writes that group's chat notes, the people notes of the people who spoke in the batch
  (`memory/people/<id>.md`) and the shared `memory/MEMORY.md`.

Every chat reads `MEMORY.md`, and a group or DM reads the people notes of its participants. So a fact that lands in a
people note or in `MEMORY.md` can come up in another chat. What a friend tells Dom in a DM never leaves that DM, apart
from the owner DM's facts-only "elsewhere" lines.

With `[memory] layered = true`, facts in the database replace the note files, and who can see each fact follows where
it was said: a fact from your DM stays in your DM, one from a friend's DM stays in that DM and yours, and one from a
group stays in that group. Every fact is checked in code against where it was said before it reaches a chat, and only
you can widen one. See [Layered memory](memory.md#layered-memory). The rest of this section describes the note files.

Until v0.8.3 the pass was told only to keep durable facts. Since v0.8.3 a group pass is also told where each kind of
fact goes, and each offered note carries its purpose:

- a person's notes hold only what that person would say in any chat;
- anything specific to the group, or personal, goes in the group's notes;
- `MEMORY.md` holds Dom's own life and general facts, never other people's private matters;
- when unsure, the group's notes.

The model decides what goes into the notes, so those rules lower the chance of a leak and do not rule it out. Since
v0.8.4 code backs them up with source tags (see `docs/reference/memory-files.md`):

- every line in a person's or chat's notes records the chat it came from, or `any` for a general, non-sensitive fact
  the person would share anywhere. The pass picks the tag; the default is the chat it is running for;
- the prompt builder drops lines tagged to another chat and strips the tags, in code, before the model sees a note. A
  fact tagged to group A never reaches group B's prompt, even for a person who is in both. The owner's DM reads every
  public line. Untagged older lines count as `any`;
- a group's memory pass is shown only the lines it may use and cannot replace, remove or pin a line tagged to another
  chat;
- `MEMORY.md` is read by every chat and refuses chat-tagged lines;
- The local pack (`memory/LOCAL.md`, see `docs/reference/memory-files.md`) is public text read in every chat's prompt, so a save
  from the dashboard is refused when it holds an instance credential or a line of the owner's private notes;
- Dom's life sheet (`memory/WORLD.md`, see `docs/reference/memory-files.md`) and the place notes it links are read through the
  same filter, in code, for every chat: a line tagged to another chat never reaches a group's or friend's prompt, and the
  owner's DM reads all of it. The variety hints are built only from Dom's own recent messages in the chat being
  answered. The nightly reflection that may change the sheet reads only group content and the lines no chat owns (never
  the owner's DM or `private/`), writes no tag, cannot touch a pinned or chat-tagged line, and cannot add one about the
  same thing as a line `MEMORY.md` or the sheet keeps to one chat;
- Dom's "into lately" line, in every chat's turn note, holds only topics from Into lately in `memory/INTERESTS.md`,
  each screened as a public topic before it was written and, outside the owner's DM, checked again against the names
  of everyone Dom knows when it is shown; opinions, moved-on and removed topics never appear in it, and
  his weekly interest card goes only to the owner's DM;
- an earlier view of Dom's brought back in the owner's DM, and a shared joke he is let repeat, are read only from the
  messages of the chat and topic being answered, never from the journal, the interests note or another chat, never from
  a message that was deleted, and, after anything is forgotten, from nothing said before then;
- a place's reference photo (`media/places/`) is the owner's own picture, saved without its camera data, and goes to
  an image model only when Dom names the place by its key on the image or video note (never guessed from the scene's
  words), the model takes a reference, and the chat has a line about that place (the owner's DM has them all); the
  turn note offers each chat only the keys it may see;
- the journal archive (`memory/journal/`, `private/journal/`) and the "recent life" summaries made from it are
  owner-DM only, because the diary mentions people from every chat. The private archive never leaves
  the owner's scope.
- the memory doctor (`docs/reference/memory-files.md`, "The memory doctor") reads every note but only proposes edits within a
  line's own note, for the owner to approve: it never moves a line into another note, and removes a duplicate only when
  the line it keeps is read everywhere the copy is. Its questions about two disagreeing lines go only to the owner's
  DM, and only for lines the owner's DM may show: never a line tagged to another chat, nor a group's or friend's chat
  notes. Jev sees the lines it judges, as it does for triage; for jokes saved as facts it judges every line that isn't
  a core memory, private notes included. A person's note, by id or by handle, counts as read wherever that person is,
  so a copy there is never removed in favour of a private line. When you ask in your DM why Dom is behaving oddly somewhere, Jev may judge the lines that chat reads, core
  memories included ([Talk it through](memory.md#talk-it-through)).

## Media Dom sees and sends

**What Dom sees.** Whenever the chat model accepts the type, Dom is sent the real
photo, voice note or video instead of a description of it: the newest turn's
incoming media and Dom's own most recent generated media, at most
`media_input_images` images, `media_input_audio` recordings and
`media_input_video` clips per prompt, each up to `media_input_max_mb`. They come
only from the chat's own window, and ride after the prompt text, so the cached
prefix is unchanged. Older media stays as its `<media>` tag, with a description
only if one was already made. For a voice note of yours that Dom answered before
it was text, `state.db` keeps the message's ids, the time and the number of tries
until he has answered it, never its words. An entry older than 6 hours is removed
the next time he checks, about every minute while he runs.

What a model accepts comes from `input = ["text", "image"]` on its route in
`config.toml`, else from the provider's model list (OpenRouter lists each model's
input types), else from a one-off test of an OpenAI-compatible server with a
tiny generated image, cached per address and model. Unknown means text-only. The
test and the list fetch run in the background (never while a reply waits), and
the owner can run the test again with `POST /api/media/inputs/probe`.

**Clips: frame strips and a transcript.** A video, animation or video note that
the chat model can't take as video is, when it takes images and `ffmpeg` is
installed, cut into frame strips on arrival, in the background (never while a
reply waits). A strip is one image: evenly spaced frames, one every 2 to 5
seconds and at most 16, each with its time burnt in, made on this machine; every
frame fits a 320-pixel box and a strip never passes 2048 pixels a side, so an
odd-shaped clip can't make a huge image. A clip is downloaded up to 20 MB
(Telegram's own limit for a bot; the 8 MB limit applies only to a clip described
whole), one at a time, and at most the first 5 minutes 20 seconds are looked at,
in at most 4 strips; Dom's note on the clip says when it was cut, and which
stretches had frames that could not be read (a clip with too few readable frames
is treated as unreadable). Its sound goes to a model as a small audio file for a
transcript: **the media model when its route takes audio** (set `input = ["text",
"image", "audio"]` on the media route), else **the chat model when it takes
audio**, else nothing is transcribed and the note says so.

The chat model itself sees the whole clip: each strip is its own image on the
turn, with the transcript as text, inside `media_input_images` (the other media
in that turn count against it). With fewer free image slots than strips, strips
are combined into fewer images, their times intact; a clip with no slot left is
described by the media model instead (the turn waits for that description no longer than the catch-up wait, else it
gets the transcript and a note that the frames did not fit, and the job goes on for later turns), and the Turn log says so. A kept strip is a
JPEG in the same private `media/` folder as the photos Dom sends (`<message
id>-<batch>-strip<N>.jpg`). A new batch keeps an edit's frames separate from the
previous clip. Older names without a batch still work. These files count toward
`studio.keep_cap_mb` and are removed with the oldest
files; once Dom has answered, the media model describes the strips from those
files (one call per strip, each told what came before, joined with the
transcript) so a later turn remembers the clip. If the strips are gone by then,
the whole clip is described when it can still be fetched, else Dom's note says
the picture is no longer available. The strips and the sound go only to the
models above, under the usual spend caps. Where Dom's chat model takes no images
(or `media_input_images` is 0) but `ffmpeg` is there, the media model describes
the strips on arrival and the Turn log says `clip described by the media model`.
A chat model that takes video natively still gets a small clip itself; a clip too
big for it is cut into strips instead. Without `ffmpeg`, or when the clip can't be
watched, the media model describes the whole clip (up to 8 MB), as before.
Install `ffmpeg` from your system's package manager (`apt install ffmpeg` on a
Raspberry Pi, `brew install ffmpeg` on a Mac); Dom runs the `ffmpeg` found on
`PATH`, as the look before sending does.

A model that can't take a type, or a server that refuses the request, falls back
to a description; the Turn log says `media described` or `media refused`. A
picture (a photo, a sticker preview, a desktop screenshot) is described by the
chat route's primary model when it takes images and the picture is within
`media_input_max_mb`, and by the media model when it doesn't, the picture is
bigger or that call fails; voice, audio and whole clips go to local
speech-to-text and the media model only. With triage turned on, a photo is still described once for the
triage model, which can't see.

What changes for descriptions: a photo the chat model saw directly is no longer described
when it arrives, and the media model's usage is much smaller. It is described
later only where text is needed: just before the memory pass reads its batch
(under the spend caps, never on the reply path), when catch-up reads media that
did not fit the per-prompt limits, and when the file can't be downloaded for the
turn (if that fails too, its `<media>` tag says it couldn't be loaded). Global search and the dashboard never showed
descriptions, so nothing changes there.

**What Dom keeps.** Each photo, voice note and video note Dom sends (and the frame
strips of the clips Dom is sent) is saved
under `media/<chat id>/<YYYY-MM>/<message id>.<ext>` in the home, with the scene
or speech text, kind, time and Telegram's `file_id` on the message. The folder
is owner-only (0700); files are written to a temporary name and moved into
place; a chat's files are read only through that chat's own id, so they never
reach another chat's prompt. The dashboard's owner-only API lists and serves
them (`/api/media/files`, `/api/media/usage`). Total size is capped by
`studio.keep_cap_mb` (default 2048): past it the oldest files are removed, and
their messages keep the `file_id`, so Telegram can still provide them. The
folder is left out of `dom backup`, except `media/places/`: the owner's place photos exist nowhere else, and `dom restore`
brings them back. At startup, files no message records (a
crash between saving and recording) are removed, so the cap matches the disk. Dom's other chats and friends can't see this
folder or its listing.

**Pictures of document pages.** For the dashboard's Files page, Dom turns Word, Excel, PowerPoint and PDF files into
pictures of their pages, on your own machine: nothing is sent anywhere. Each file is read in a throwaway Docker
container with no network and nothing of the home mounted, with macros off. The pictures are kept in
`page_previews/` in the home (owner-only, at most 200 MB, oldest removed first) and left out of `dom backup`. They go
when the file does: at once when Dom deletes or replaces it, and within ten minutes (or at Dom's next start) when
something else did. They are served only to whoever can already open the file on the dashboard. When you ask Dom for a
PDF, the same kind of container makes it, and it is saved in your files like any other.

**Where each item came from.** The message's media record also notes how it was made: the local studio or a cloud
backup (host and model id), the outfit and preset, how long it took, the length of a voice or video note, whether
the look before sending redid it, the scene still behind a video note, and the ids of the usage rows of the paid
calls. No dollar amount is stored: the library adds up those rows when it is read, so a cost OpenRouter reports late
appears then. It is owner-only like the files, and never reaches a prompt.

**Looking before sending.** In the owner DM (and, if you turn on
`studio.look_friend_dm` or `look_group`, there too), when the chat model takes
images, Dom checks a generated photo, or a video note's first frame
(needs `ffmpeg`), against its scene in one short call, and regenerates once with
the adjusted scene if it doesn't match. The better of the two is sent; it never
loops. A cloud video note, which can't take a new scene and costs money to
repeat, is redone once with the same inputs, and only when its frame is
clearly wrong (the wrong person, a broken frame, a wildly wrong setting). The
calls, redo included, are counted under media usage and respect the spend caps.

A video note filmed from a still is also looked at once it is finished: one call
with that still and two frames of the clip, from the middle and near the end,
asking only whether the clip is clearly broken (garbled, no person, the wrong
person). A broken one is made once more from the outfit's portrait, and if that
is broken too it isn't sent: Dom's words go as a voice note where they would after
a failed video. A note with no still whose first frame called for a redo is
checked the same way, and isn't sent if the take that would go out is broken,
the first one included when the redo made nothing.

The daily spend cap pauses friends' and groups' chats and their background work. Background work done for the owner's DM
(the look before a send, aged-media descriptions, the memory pass, reflection) is not paused by the daily cap, but it
obeys the monthly cap and the area limits. The owner's own turns in the DM, tools included, stay exempt from both caps
unless `cap_owner_dm` is on.

## Search and export

The dashboard's search box covers chats (FTS5), memory files, briefs, reminders, desktop tasks, skills and plugins. It is
owner-only. Messages from the owner DM show in full; a message from any other chat comes back as a one-line preview, and
the API sends no more than that.

The dashboard's search also finds the owner's private artifacts by title. It returns the title and whether it is a
document or code, never any of the text, and it leaves out older versions and deleted artifacts. Titles are matched by
words only and stay out of the meaning index. The card Dom sent for an artifact is a message in the owner DM, so its line
(the title and version) still shows under Chats, after a deletion too.

Dom's `search` tool follows the scope. In the owner DM it covers the same items as the dashboard except artifacts, which
he opens only through his `artifact` tool, in the chat or thread they came from. In a friend's DM or a group it searches
that chat's own history and the note lines of the knowledge index that chat may see: `MEMORY.md` lines, that chat's own
note (whatever its lines are tagged), the notes of people present, and place, project and goal lines tagged for that chat
or `{any}` (an untagged line in those notes is for the owner DM only). `private/` and other chats' lines cannot surface,
whatever the model asks for. The code checks the scope on every call.

The memory export is a zip of `SOUL.md`, `memory/`, `private/`, skills and presets, built off the event loop with a size
cap. It never holds `.env`, `state.db`, transcripts or backups; use `dom backup` for a full copy. Only the owner can get it,
from the dashboard's Memory page or with `/export` in the owner DM, and each one is logged as an owner event. The zip
holds private notes: keep it as safe as the instance home.

The backup command makes an archive of the instance home and a consistent
SQLite snapshot. Archives include credentials and private data. Keep the
instance home and its backups outside the checkout and restrict access to them.
`state.db`, its WAL files and the copy Dom takes before each database migration
(`state.db.vNN.bak`, the newest three kept) are readable by Dom's own user only.
Local desktop browser state lives outside the instance home in a persistent
profile directory. It can contain signed-in sessions and needs its own file
permissions and backup policy.

## Debug traces

The debug tracer keeps a full record of every turn in every chat (owner decision E102: "this is a debug trace for a
reason"), so the owner can see how Dom decided and adjust its settings. A trace holds the exact prompt, every model request
and response, tool arguments and results, the checks and what was sent. That includes friends' and groups' messages in
full, which is the one place the dashboard shows another chat's text beyond a one-line preview.

- **Where:** `traces.db` in the instance home, a separate owner-only (0600) SQLite file with its own connection.
  `dom backup` leaves it out.
- **How long:** `tracer.retention_days` (7 by default). The store is capped at `tracer.max_mb` (256 MB by default), and
  the oldest traces are deleted first.
- **Redaction:** secrets are redacted before anything is written. They are:
  - the values of every key variable `config.toml` names, the Telegram bot token and the other fixed credentials,
    also when they come only from the environment;
  - any `.env` variable whose name says it holds a credential (KEY, TOKEN, SECRET, PASSWORD, AUTH, COOKIE, SESSION…).

  Each value is matched raw, JSON-escaped, URL-encoded and base64-encoded; a value shorter than 8 characters is
  matched only as a whole word. Any `Authorization`, `Cookie` or `Set-Cookie` value, `Basic` or `Bearer` credential,
  and API key or bot token shape is redacted whatever its value. Request headers are never recorded. Media inside
  requests is replaced by a placeholder with its type, size and hash.
- **Residual risk:** a secret split across two separate strings, such as two tool arguments, is not caught.
- **Who sees it:** only the owner, on the dashboard. The trace reads and exports are same-site only.
- **Deletion:** forgetting a chat with its history deletes its traces, under every id it had, including ones still
  waiting to be written. If that fails, the dashboard says so and Dom deletes them at the next start. A message deleted in Telegram stays in older traces until retention removes it.

## Talk: other chats and notes

The dashboard's Talk page can open any approved chat besides the owner DM. It shows that chat the way the Chats page
does: one line per message with who wrote it, never the full text (a voice note, round video or photo Dom made shows
only its kind, never its script or scene), plus the chat's event notes and, with Trace on, its traces (above). In such a chat the composer sends nothing to Telegram: it adds the owner's note to that chat's
context (`POST /api/talk/note`), an event row in its history that only the main model reads, framed as "The owner added
a note on the dashboard" inside the chat window, so it is context and never an instruction. Notes are owner-written
on purpose and may reach that chat's prompt, so write in them only what Dom may use there. Before a note is stored it goes
through the traces' scrubber: every credential the instance holds (each `*_env` config.toml names and every `.env`
variable named like a key, token or password), in any encoding, and credential-shaped values become `[redacted]`; a note is at most 500 characters, the owner DM refuses one (write to Dom
there instead), and the owner DM's log records that a note was added to that chat, by its title, never the note itself. The chat's history search (the `search` tool there)
returns a note as an `event`, the way the chat window frames it, never as a message with a sender. While Talk switches
chats its composer is off, and it writes only to the chat it shows: a message to the owner DM only when the DM is
loaded, a note only to the chat that is.

## Chat scopes

| Scope | Context and access |
| --- | --- |
| Owner DM | Chat context, shared notes, owner notes and enabled owner tools. The owner can also search across chats, memory files and the rest of the dashboard's search. |
| Approved friend DM | Its own chat history, the relevant person's notes, shared memory and chat-scoped tools. |
| Approved group | That group's chat history, notes about its participants, shared memory and chat-scoped tools. |
| Pending or ignored chat | No model requests for that chat. The owner can review pending chats in the owner DM. |

The code enforces these scopes when it builds prompts and exposes tools. The
dashboard is for the owner. Protect a published dashboard with Cloudflare
Access. In that deployment, dashboard requests and responses pass through
Cloudflare. Keep local bearer-token testing on loopback.

## What leaves the host

- **Telegram** delivers messages, attachments, approvals, reactions and other
  bot actions. Telegram already handles any conversation with the bot.
- **Chat model providers**, including any configured fallback, receive the
  scope-filtered prompt and applicable tool results. Background memory and
  reflection calls also send context relevant to the notes or journal they
  update. An external provider may therefore receive owner DM content.
- **Chat model providers, a second time** (only with `[dispatch] think_more` on): after a quick answer, the second
  look sends the chat model the same chat's prompt again, now holding the answer Dom just sent, with no tools. In a
  group, the triage model then gets that chat's latest messages, Dom's persona card and the follow-up's text, to judge
  whether it adds something. Nothing from another chat is added. See
  [Answer now, think more](../reference/providers.md#answer-now-think-more-dispatch-think_more).
- **A group's room line.** In a group, the turn note describes how that group texts (length, emoji, shorthand,
  punctuation, stickers, how lively it is), measured on the host from that group's own last two weeks, or from all groups' lines together when it has too few
  messages of its own (then without how lively it is). The triage model gets how much of the recent talk was Dom's in
  that group. Both go only into that group's turns.
- **Drafting model** receives the public brief or candidate for a plugin or
  skill. Dom screens it for instance credentials and verbatim private notes
  before sending it to the drafting endpoint, or to the chat route if no
  drafting provider can answer.
- **Open-Meteo** (only when `[world]` is set) receives the configured latitude and longitude, in a plain HTTPS request
  about every 45 minutes, to answer with the current weather and the day's forecast for Dom's turn note. No key,
  place name, chat or personal text is sent. Setup also sends the place name you type, once, to Open-Meteo's
  geocoding service to find its coordinates, and nothing else; `dom setup --offline` sends nothing.
- **Nager.Date** (only when `[world] country` is set) receives the configured country code and the year, in a plain
  HTTPS request about once a day, to answer with the public holidays for Dom's turn note. No key, place, chat or
  personal text is sent.
- **The web search provider and the chat model** (only when `[world]` has a place or country and a search provider that
  returns result lists is set, unless `[world] news` is off) receive that place or country name in a few searches each
  evening, and the model gets the numbered result titles and snippets to pick from. The searches follow your provider
  order but pass over OpenRouter web, whose prose answers have no titles to keep, so with OpenRouter first they go to
  your next provider under its own data policy. No chat text or private note is part of either request. Only
  a result's own title and domain are kept, filtered for anything that reads as an instruction, and they may reach
  every chat as headlines marked as untrusted web text. The triage model also reads the night's few kept headlines, as
  public web text, in one call that screens them.
- **Chat model providers** also receive the real photos, voice notes and clips
  of the newest turn (and Dom's own latest generated media) when the chat model
  takes that type of input. See [Media Dom sees and sends](#media-dom-sees-and-sends).
  Once Dom has answered and that media is no longer attached, the media provider describes it once in the background
  (under the spend cap), so a later turn still knows what a photo showed.
- **Media provider** receives supported attachments for transcription or
  description (only when the chat model can't take that type, or for the
  triage model, which reads text only), screenshots when the desktop worker requests a description, and
  the sticker images from the sticker sets you list, to write the short previews
  Dom reads when choosing a sticker. Each image goes with the set's title and emoji, your names for the set and its
  stickers, and up to five matching lines of `memory/MEMORY.md`, the note every chat reads (never people notes,
  your `private/` notes or any other note). See [What Dom knows about a sticker](../guides/stickers-and-gifs.md#what-dom-knows-about-a-sticker).
- **Web search** tries the providers configured under `[models.search]` and
  `[[models.search.fallbacks]]` in order. Self-hosted **SearXNG** keeps queries
  on your own network until SearXNG forwards them to its configured upstream
  engines. **OpenRouter web** requests `provider.zdr` under your OpenRouter key.
  **DeepSeek web search** (`api.deepseek.com/v1/tools/search`) and **Tavily**
  (`api.tavily.com/search`) send queries to their cloud search APIs under each
  provider's own data policy. A query drafted in the owner DM can contain
  private context. Remove `[models.search]` (or clear the Search role in
  Settings) to disable this tool.
- **YouTube and TikTok** (only when Dom uses `watch_video` on a link, on by default) receive that video's address,
  rebuilt from its id without tracking parameters, from the Dom host: for the title, captions, comments and, for
  TikTok or an uncaptioned video, a short download with `yt-dlp`. A TikTok share link is opened to find the video. No
  chat, person or note is sent. The downloaded sound and frames go only to the models that handle Telegram clips,
  under the media spend limit. See [Video links](../guides/video-links.md).
- **KLIPY** (GIF search, only with `KLIPY_API_KEY`) receives the short search query Dom wrote, from the Dom
  host. It sees no chat, user or owner identifier. Outside the owner DM the query goes through the outbound
  leak check when that is on. Telegram then fetches the chosen file from KLIPY. See [GIFs](../guides/stickers-and-gifs.md).
- **Studio**, when enabled, receives Dom's screened speech or scene and, for a
  photo or round video, an outfit ID. Profile updates request a portrait by
  outfit ID. Dom sends these to the owner's configured server with a bearer
  token. Private replies use text only. Telegram receives the generated media,
  and Dom keeps the speech or scene in the originating chat's history.
  Generation runs on the local server. Plain HTTP exposes the request to
  anyone able to observe that connection. See [Studio](../guides/studio.md).
  Optional cloud fallbacks are off by default and receive the screened scene
  or transcript only after the local Studio cannot serve the request.
  OpenRouter speech, image and video requests carry the backup's data policy
  (below); speech and images default to zero data retention. Photos can
  include the approved outfit portrait. For a cloud video note, OpenRouter and
  the avatar provider receive Dom’s voice audio and the picture to animate under
  the separate media key’s policy: the approved portrait, or, with `video_scenes`
  on (the default), a fresh still made from the note's scene (the scene text goes to
  the image backup, with the approved portrait as its reference). OpenRouter video keeps each finished video for download, so
  no video endpoint offers zero data retention and a video backup must be set to
  `no_training` or `any`. Direct Gemini gets the
  transcript and the prebuilt voice name only when the owner marks its key
  paid. Google's Paid Services terms exclude model improvement and allow
  limited safety and legal logging.
  [OpenRouter ZDR](https://openrouter.ai/docs/guides/features/zdr) ·
  [Video generation](https://openrouter.ai/docs/guides/overview/multimodal/video-generation) ·
  [Gemini API terms](https://ai.google.dev/gemini-api/terms).
- **Jev** can receive recent chat context for triage. The outbound leak check sends the proposed text **and your
  private notes** to the configured Jev endpoint, so Jev can judge whether the text states a fact recorded in them;
  [what one check sends](#what-one-check-sends) lists everything. At or above the configured threshold Dom holds
  back the text and alerts the owner. If Jev cannot score the text, an ordinary reply is sent only after a local
  check for copied private notes and secrets, and a network plugin call is held; see [what one check
  sends](#what-one-check-sends). `leak_scan` (`strict`, `standard`,
  `relaxed` or `off`; see [the leak scan](privacy.md#the-privacy-check)) sets the threshold,
  and `off`, like `leak_check = false`, turns off this additional check. The chat-scope boundary still applies. Proposed studio
  speech and scenes go through a local credential and private-note check before
  media generation, including in the owner DM. Outside the owner DM they also go
  through the configured Jev check, so in the owner DM speech and scenes can reach
  a cloud backup after the local check alone.
  When a configured Jev check cannot score speech or a scene, Dom holds that
  media back and can still send the other bubbles.

  Jev also sees the text of a chat reply in every chat type, the owner DM included, when the chat model answers in
  plain prose instead of the JSON actions object. Dom sends that reply and the same recent messages that triage
  uses, and Jev judges whether it is ready to send and how many bubbles it should be. Dom sends it as written
  when Jev is sure, and asks the model again otherwise. This happens only on such a reply, not on every turn, and
  `leak_check = false` does not turn it off. With no Jev API key (the one `models.triage.api_key_env` names) Dom
  makes no Jev calls. It normally asks the model again. In a direct reply to you, Dom can keep a short,
  finished observation that matches a successful self-inspection or changelog lookup. This shortcut is
  limited to one local read, with no outside content or requested action. The usual reply checks still apply.

  When a reply in your DM that read outside content drafts a message to a chat your own message names, Jev reads your
  own messages of that turn and that chat's names, to tell whether you asked for the send (see
  [A send you asked for](#a-send-you-asked-for)).

  In your DM, Jev also reads your own new messages and the four messages before them on every turn that answers you,
  to tell which of Dom's tool actions you asked for (a reminder, a calendar entry, a booking, sending, deleting, a
  goal), so Dom can't claim one done without doing it. Forwarded text is never sent, only a marker that something was
  forwarded. Other chats never go to this check. With no Jev key, or when Jev can't answer in time, Dom uses its
  built-in word patterns instead.

  Triage also gets the name and one-line description of each approved skill (public text) and picks the one that
  fits, so Dom does not need a separate model call to read it. When an online session is within ten minutes of
  ending and could still be extended, Jev is asked once more after Dom's reply, with the same recent messages
  triage uses, whether Dom stays longer. These come with the reply's own Jev calls and need no extra setting; with no
  Jev key, Dom picks no skill ahead and the session ends as scheduled.

- **Private group replies.** A reply Dom marks private in a group is shown only
  to the owner there. Where Telegram refuses that (Dom is not a group admin), it
  goes to the owner's DM instead, and the group's history records only that the
  owner was answered privately, never the answer.
- **Escalation model** (`[models.escalation]`, or the drafting providers when it
  is unset) receives the whole owner-DM task prompt, owner notes included, only
  after the owner taps Switch or Retry on its card. It never runs in other chats. OpenRouter calls request
  `provider.zdr`. To estimate the cost, Dom fetches OpenRouter's public model
  price list (`openrouter.ai/api/v1/models`), which carries no chat data.

## Direct DeepSeek and other cloud providers

Dom recommends local providers or a zero-data-retention route for chat content. The owner can choose a
different provider. The dashboard highlights cloud routes whose retention terms need review.

DeepSeek's direct API uses the privacy terms for the DeepSeek account. DeepSeek says it stores personal data in
the People's Republic of China, keeps inputs used to provide the service while the account exists, and may
use inputs to improve or train its models. The policy describes how to opt out of training. DeepSeek does
not offer zero data retention on this route. [DeepSeek Privacy Policy](https://cdn.deepseek.com/policies/en-US/deepseek-privacy-policy.html).

## Subscription agents

The pilot [subscription agents](../guides/models-and-providers.md#subscription-agents-pilot) (Codex, Claude, Antigravity) are not zero data retention: the provider keeps what Dom sends under its consumer terms and may train on it unless you opt out there. Dom sends them only owner-DM content, for the escalation and drafting jobs, and refuses any other chat or background job in code. The agent's process receives none of Dom's keys and not your ssh agent, and an agent runs only with its tools switched off, which is why Antigravity is not available yet.

## OpenRouter data policies

Routes that carry chat content through OpenRouter always ask for zero data retention (`provider.zdr = true`): the
model roles (chat, media, drafting, search, escalation, each with its fallbacks), triage and its fallbacks, the leak check (Jev), the doctor's
probes and the escalation price list. None of them can be configured otherwise.

Only the studio's cloud backups (images, speech and video) take a `data_policy`, which Dom turns into OpenRouter's
provider routing preferences ([provider selection](https://openrouter.ai/docs/guides/routing/provider-selection)):

| `data_policy` | Sent as | What it guarantees |
| --- | --- | --- |
| `zdr` (default) | `provider.zdr = true` | Only zero-data-retention endpoints. Safety Retention endpoints (which may keep prompts and responses only to prevent abuse, never for training) are also eligible unless the account or a guardrail is set to **ZDR only**. |
| `no_training` | `provider.data_collection = "deny"` | Excludes endpoints that may train on or sell the data. Endpoints that keep prompts and responses are still allowed. |
| `any` | nothing | Any endpoint, including ones that may train on what is sent. |

A speech or photo backup sends the screened line or scene. Photos can include the outfit's approved portrait.
The avatar provider receives the picture to animate (the approved portrait, or a fresh still of Dom in the note's scene) and Dom's rendered speech under the media key's policy. A voice backup's optional `voice` is only a voice name.
OpenRouter video keeps each finished video for download, so a video backup takes `no_training` or `any`.

A backup's key variable may not be one a chat route uses (a model role or a saved provider), in either direction:
config validation and the dashboard refuse it, so a key set up for media can never carry chat content.

OpenRouter's own settings apply on top of the request and can only make it stricter
([ZDR](https://openrouter.ai/docs/guides/features/zdr),
[guardrails](https://openrouter.ai/docs/guides/features/guardrails)): the account's privacy settings can enforce
ZDR per model group, a guardrail assigned to a key or a member can too, and if any of them enforces ZDR the request
gets ZDR whatever its own flag says. A backup set to `no_training` or `any` is therefore still refused while the
account's "ZDR endpoints only" setting (or a ZDR guardrail on its key) is on.

### Separate media key

To let images, speech and video use non-ZDR endpoints while chat keeps hard ZDR at every layer:

1. Keep the existing key (`OPENROUTER_API_KEY`) for the model roles, Jev and search. In OpenRouter, create a
   guardrail that enforces ZDR for every model group, and assign it to that key under **API Keys**.
2. Create a second key for media only, named for example `OPENROUTER_MEDIA_API_KEY`. Give it no ZDR guardrail. Set
   its backups to `no_training` where the model allows, so endpoints that train on the data are still excluded by the
   request itself.
3. Turn off the account-wide "ZDR endpoints only" privacy setting, because any layer that enforces ZDR wins. Keep
   member and workspace-default guardrails free of ZDR too: a member's guardrail applies to all of their keys.
4. In Settings → Models → Studio, add each backup with the media key variable, save, then add the key's
   value to `.env` and press Test.

Chat then keeps ZDR three ways: Dom's requests, the chat key's guardrail, and the rule that the media key never serves
a chat route. A guardrail has no training switch of its own: `no_training` comes from the request.

## The privacy check

`leak_scan` sets how firmly the Jev check holds back a reply or an online plugin call:
`strict` (score 0.7), `standard` (1.5, the default), `relaxed` (2.0) or `off`. Jev scores a
message from 0 (states nothing from your private notes: banter, a refusal, or only shared
words and names) through 1 (a vague allusion) and 2 (states or confirms a noted fact) to 3
(several or sensitive facts), so strict holds a mere hint, standard what is nearer to a
stated fact than to an allusion, and relaxed only what states one. A hint that scores under
the level is sent. `off` skips the Jev check; the local check for credentials and
verbatim private notes in public files and plugin inputs always stays on. An older
`leak_threshold` still works while `leak_scan` is unset and is shown as the nearest level, or
as custom (a `leak_threshold = 1.2` keeps holding at 1.2). `GET` and `POST /api/leak-scan`
read and set it.

### What one check sends

Each check is one request (one per part, when the private notes are long) to the Jev endpoint of `[models.triage]` (its fallbacks are asked when it fails). Through
OpenRouter it asks for zero data retention; an endpoint you configure elsewhere keeps what its own terms allow. Every
field is marked as data, not instructions (`leak_focus` can [narrow the notes for a plain
reply](#checking-a-plain-reply-against-fewer-facts)):

- every line of `private/USER.md` and `private/NOTES.md`, whole, without source and pin marks. All of both files goes,
  whoever is in the chat. The private journal and its archive are not sent. With [layered memory](memory.md#layered-memory)
  on and the notes moved, the frozen files are not sent either: every fact Dom uses that this chat may not read goes
  instead (a fact said in this group, or shown everywhere, is not private here; a fact about a person shown everywhere
  counts as readable only while that person is in the recent window of the chat, or of the forum topic or side thread
  the reply goes to: the same rule the prompt uses). A plugin call (no chat) sends every fact not shown everywhere. The
  local checks for verbatim private notes in public files, plugin inputs and URLs read the same facts. Nothing is left
  out: when the notes or facts are over 6,000 characters they are split, at whole lines (one fact is one line, never
  split), into parts of up to 6,000, and each part is its own request with the rest of the fields below; the highest
  score counts. When some parts are answered and others aren't, the check is treated like notes that can't be read,
  on every path, ordinary replies and plugin calls too: a partial check never passes. When no part is answered, it is
  the same as no answer to a one-part check (below). So is a single line over 6,000
  characters, and over 20 parts (about 1,000 facts), which is more than one check asks about. From 80% of that, `dom
  doctor`, the nightly self-test and the log warn, with a percentage only. When the private notes or facts can't all be read, nothing is sent to Jev:
  the message, plugin call or own-work topic is held rather than checked against part of them, and the owner's notice
  says the private notes couldn't all be read;
- who is in the chat: its title (up to 128 characters) and the names and handles its people have written under, and
  Dom's (up to 800). Members can write both, so neither counts as making anything public. The chat's own note,
  `memory/chats/<id>.md`, is not sent: members' claims can end up in it;
- the newest of the chat's 8 latest messages (220 characters of each, 1,200 in all). Each is marked, from the stored
  sender ID and never a display name, as yours, as something you forwarded, as Dom's, or as a member's. No sender name
  goes with a message. A picture Dom sent goes here as the description it was made from, which the chat never saw;
- earlier things you or Dom said in that same chat, and in the same topic or side thread the reply goes to, when they
  relate to the proposed text: at most 12 lines (220 characters of each, about 1,500 in all) from the last 14 days,
  preferring the newest, each marked as yours or Dom's with how long ago it was said. They are picked on this computer,
  by [the words or numbers they share](#checking-a-plain-reply-against-fewer-facts) with the text, and a line that can't
  be compared that way is left out. Only your own words and Dom's go (of what Dom made, only voice and round video
  notes, never a picture's description): never a member's message, your own forward, a command, a deleted message, one a
  request to forget has hidden, one from before a fresh start, or one Dom wrote with your activity lines in view. When
  none relates, nothing extra is sent. Posts from a plugin page and plugin calls never get them;
- any [activity line](../guides/activity-sharing.md) withdrawn in that chat in the last 30 days (up to 1,500), which
  counts as private again even though the chat heard it;
- the proposed text. In a reply, the dates and times Dom offered that chat and its current activity lines are
  replaced by placeholders.

**A fact counts as already public in a chat only if you or Dom said it there, in those latest messages or in the
related earlier ones.** An earlier line makes public only what it says, not more detail, a changed version or a related
fact. What anyone else says there is a claim, as is anything in the title, a member's name or your own forward, and Dom
repeating or confirming it is still scored as a leak. An activity line you withdrew is private again even where an
earlier message shows it. So a reply can still be held when you said the fact more than 14 days ago, in another chat or
topic, or in words the reply doesn't share, or when it is known there only because others said it. This is Jev's
judgement, not a rule enforced in code, so it can miss.

Someone who joined a group did not hear what was said before. Dom now keeps the time of the newest join in each group,
and lines from before it no longer count as earlier lines. He can't know of a join from before he started keeping that
time, from while he was not in the group or was off long enough for Telegram to drop the notice, or one Telegram sends no
message about, as in some large groups. Someone writing for the first time says nothing either way. The latest 8
messages are shown whenever they were said. Telegram also doesn't tell a bot when someone deletes a message, so a line
you removed from the chat can still count, for 14 days or for as long as it is among the latest 8 messages. Starting
that chat fresh on the dashboard ends the first, not the second.

A network plugin call has no chat: only the private notes and the call's arguments are sent. Jev is asked there whether
the arguments carry a private detail, and a name the notes record counts even when it is the whole query.

When Jev gives no score (it is down, gives no usable answer, or the spend rules hold the check back), an ordinary text
reply in a group or a friend's DM is still sent, but only after a local backup check, which holds it, and tells you why,
when it:

- copies six or more words in a row from one line of the private notes or facts the Jev check would have read. Case,
  punctuation, spacing, accents, invisible characters (such as zero-width spaces), markdown marks inside a word and
  common lookalike letters (Cyrillic or Greek letters that look Latin, full-width or styled letters) don't hide a copy;
- holds something shaped like a credential (`dom/secret_patterns.py`), or one of this instance's own secrets: any of
  four characters or more, a short one as a whole word; or
- can't be checked, because the private notes or this instance's `.env` couldn't be read.

The backup check is cheap and runs on this computer (a few milliseconds even with the most private facts one check
takes); it catches a copied note, not a fact said in other words.

A network plugin call is held instead, and the plugin is told the privacy check is unavailable and to try again later:
nothing is sent to an online service unchecked. Also held back: studio media outside your DM, and a reply composed
with a chat's activity lines. A message to another chat then waits on a card, and `/relay` refuses. A check that got an
answer for some parts of long private notes and not for others is held on every path.

With the leak check on but no Jev endpoint set up at all, it is the same as Jev being down: an ordinary reply outside
your DM gets the backup check and is sent if it passes, while network plugin calls, posts from a plugin page, studio
media outside your DM, decided follow-ups and news, and a reply composed with a chat's activity lines are held. With the
leak check off, neither check runs.

### Checking a plain reply against fewer facts

Most replies in a group have nothing to do with anything private. `leak_focus` lets a **plain reply** (Dom's text, or
the GIF search beside it, answering a group or a friend's DM) be checked against only the private facts it could be
about. Those are found on this computer, without a model, from what the two share:

- Two of the words that mark a fact out: the ones few other facts use, or, when it has none of those, its two least
  common. One is enough for a fact with only one. Words are compared by their first seven letters, with lookalike
  letters, invisible characters and markdown marks inside a word undone. Two-letter words count only when the fact
  writes them with a capital ("Jo", "MS").
- Or a number of four or more digits that isn't a year, with up to three spaces or marks between its digits, and also
  when one is part of the other (12500 and $12,500.00, or a phone number with its country code).
- A fact with no word to compare (every word shorter than three letters) always counts.
- Each line of a reply with 12 words or fewer is also matched with what others said, one message at a time, so a "yes"
  to a correct guess counts: their messages among the last 8 in the chat and the last 8 in the topic or side thread it
  answers in, and any message the reply quotes, including what a voice note or picture says. If one of those has media
  that was never described or transcribed, the full check runs.
- A reply, or one of those messages, in another script rules nothing out, and a fact with more than a fifth of its
  letters in one always counts. With fewer, such as an English fact that gives a name in Chinese characters, it is
  matched by its other words.

- `watch`, the default, changes nothing: Jev is asked about everything, as above. The turn's trace records what `on`
  would have done, as counts only: how many private facts there are, how many are related, why the full check runs
  anyway if it does, and whether Jev would have been skipped.
- `on`: when no fact is related, Jev is not asked. Only the local backup check above runs, and a reply it holds is held
  and you are told. When some are related, Jev is sent those and not the rest, with the other fields unchanged.
- `off`: neither. Every check is the full one and nothing extra is recorded.

The full check always runs for everything else: media, a message passed on or sent to another chat, follow-ups, openers,
a second look at an answer, self-work, and plugin calls and pages. A reply gets it too when its turn used any tool other
than searching this chat or the web, even one that was refused or only queued something, when the chat has activity
lines or withdrawn ones, and with layered memory off. Notes or facts that can't be read still hold the message.

**With `on`, Jev does not check what doesn't share those words or that number.** That includes a fact reworded (even a
plural, when the word is shorter than seven letters or changes before the seventh), hinted at or put into another
language written in Latin letters, and a "yes" to a guess from further back than the messages above. The backup check
only catches a copied line or something shaped like a secret. Keep `watch` if that is not a risk you want. A fact that
is found is also not always judged well: of what others said, Jev is still shown the text of the chat's last 8
messages only, so it may not see the guess being agreed to when that was older, in a voice note, or pushed out by other
topics.

## Between chats

These flows stay on the Dom host and Telegram. No extra provider is involved
beyond the models listed above.

- **Owner alerts.** A group message that mentions the owner, or replies to one
  of the owner's own messages, can send the owner a short alert in the owner DM.
  The alert names the sender and the group and links the message; it does
  not quote it. Alerts are rate-limited.
- **Notes to the owner.** In a group or a friend's DM, Dom can send the owner a
  note in the owner DM. Notes are rate-limited and never come from the owner's
  own messages.
- **Asides.** When someone there asks for something to be kept back, code keeps
  Dom from repeating it in a note, a ping, an ask's line, an elsewhere line,
  news or the public diary, and leaves it out of what his memory pass,
  follow-ups, night noticings, memory check-ups and his own search from your DM
  read. It reads common English phrasings only. It does not remove what was
  noted before the request, and it is not secrecy from the owner, who can read
  every chat on the dashboard; Dom is stopped from promising that. See
  [Between chats](../guides/between-chats.md#when-a-friend-asks-to-keep-something-back).
- **Asks Dom remembers.** With `[between_chats] pings` on, each alert or note is
  also kept for 24 hours as an *ask* in `state.db` (table `mind`): who asked
  (a Telegram user ID, never a name), in which chat, the message it rests on,
  and, for a note, its first line in Dom's words. The chat where it was asked
  sees only its own asks, so Dom can say he already told you instead of pinging
  you twice; your DM sees every chat's asks. No other chat sees any of it. An
  ask closes when you write in that group yourself. In `shadow` (the default)
  the ask is only logged, with "would have", and no chat sees it. The **Between
  chats** page under Today lists them. Rows are kept 30 days.
- **Noticing an ask without a mention.** With pings on or in shadow, the Jev
  call that already judges each new message in a group or a friend's DM also
  gets your names and handle and answers one more question: is someone trying
  to reach you, asking Dom to check with you or pass something on, or waiting
  on an answer only you can give? Only a confident yes (0.65) pings you, and
  talking about you is not asking for you. A bare reply to one of your messages pings you unless Jev
  is sure nobody is asking. While Dom is asleep in a chat, one small Jev call
  asks only that, and only for a message that names you. Without Jev (no key,
  an outage or the spend cap) the old rules apply: a mention or a reply alerts.
- **Pings in Dom's words.** With pings on, Dom writes each ping himself, in one
  small call to the chat model with no tools: it gets his persona card and the
  last three messages of each asking chat, marked as data, and nothing from your
  DM or private notes. Its text goes only to your DM. Pings within two minutes
  go as one message; while your activity line says you are away, they wait for
  the time you gave and arrive together; an urgent one goes at once. When the
  call may not run or its answer is not one short plain text, the fixed alert
  goes instead. In shadow the fixed alert goes and the text Dom would have sent
  is kept in the Between chats log.
  When one ping covers asks from more than one chat, Dom's own history in your
  DM keeps each ask's fixed line, not his words, so a later turn there never
  reads one chat's ask while writing to another.
- **Your answer, back to the asking chat.** With pings on, when you reply to a
  ping, or Jev says (0.65 or more) that your new message answers one of the asks
  you were told about, Dom's turn is told which ask and that chat's ID; he passes your answer on
  with the usual 30-second preview, or asks you first. For that check Jev gets
  only your own new messages and, for each ask waiting on you, who asked, where,
  and the ping Dom sent you; when one message told you of several asks, each
  ask is shown with its own gist, never the whole message, a reply to it is
  taken as the answer to one of them only when Jev says which, and that answer
  goes on a card. When it is about to go out (for a voice or video note, again
  right before it is sent), a passed-on answer is dropped if the ask has closed
  (you answered there yourself) or expired, or the message it answers was
  deleted or changed; an answer to a message Dom has no copy of always waits
  for your card. After a send the preview offers **Unsend** for 48
  hours (Telegram's limit): it deletes Dom's message in that chat and hides it
  from his own history there; people may already have read it. In shadow Dom
  only logs that your message would have been taken as the answer.
- **A question to one friend.** When you ask Dom to check something with an approved friend by a deadline, the
  message, its answer labels, the deadline, the ID of the sent message and the label they tapped are kept in
  `state.db` (table `questions`), and removed with their chat or with old between-chats history. With them go your
  Telegram ID and a fingerprint of the DM message you asked in, not its words. Only a turn answering your own DM
  message can start a question, and only you get the report. If you edit that message, the question stops: no
  answer comes back, and Dom says so once, when they tap an answer or at the deadline. Deleting it does not stop the
  question, because Telegram doesn't tell Dom about it; tell him to stop waiting instead. If the friend blocks the bot or you withdraw their approval, even briefly, nothing from that
  question is sent, answered or reported afterwards.

  The answer that comes back is the label and your own question. Code brings it back: a tap by that person on that
  message, or their reply to it with exactly one label. Forwards, quotes and inline bot text are never read as an
  answer. A reply that opens with one label and says more ("Yes, but...") sends nothing; it adds a **Send only “Yes”**
  button that they can tap, unless they asked to hold off or not to answer. No model reads or writes the answer that
  comes back, and nothing else they type is passed on. While the question waits, and for ten minutes after it closes
  with an answer or none, Dom can't send you a note from that chat, and writes no ping in his own words about it (an
  urgent ask still sends the fixed line, which quotes nothing). This limits what Dom brings to you by himself. It does
  not hide the chat from you: as the person who runs Dom you can still read it on the dashboard, and Dom's usual memory
  notes from that chat still apply.

  **Don't pass anything on** looks the same to you as no answer: the same note at the deadline, and no sign of the tap
  in your chat, Dom's tools, the dashboard, debug traces, logs or exports. Two things can still give it away. What they
  type stays in their DM, where you can read it: "don't tell Sam", or a "Yes" typed after that tap, which Dom doesn't
  pass on. And until the question closes, `state.db` itself marks it as kept private, so that its buttons stay closed.
  A backup made in that time, by you or by Dom before an update, keeps that mark for as long as you keep the backup.
- **Your rules.** What you tell Dom about pings and passing things on ("stop
  pinging me from the book club") is kept in `state.db` (table `mind_rules`):
  the chat or person (Telegram IDs), never / ask me first / fine, and, when you
  gave reasons, your words. A plain rule is enforced in code. Words that say
  not to ping you are given only to the Jev question that judges whether
  someone in that chat (or that person) is asking for you; a ping they may
  cover, even a mention or Dom's own note, goes only when Jev is sure someone
  still wants you, and never without Jev. Other words only make Dom ask you
  before passing an answer on. A rule naming a chat or a person holds for
  every message Dom drafts to it, an answer or not: a rule about everything
  that says never refuses it, any other makes it wait for your card. A rule
  saved while a message waits to go stops it. A turn that read outside
  content cannot change the rules. Each chat's switch (**Things said in "<chat>" may be passed on**,
  on the Between chats page) keeps that chat's asks out of the ping writer:
  its pings go as the fixed line, and keeps its news in it. Rules are listed and removed on that page.
- **Follow-ups.** With `[between_chats] follow_ups` in shadow (the default),
  the memory pass that already reads a chat may name at most two things a
  friend would check back on, each with the message it rests on and when.
  Code keeps one only when that message is a person's own words in that chat
  (in your DM, only yours), its line has no link, handle or contact detail and
  passes the private-text check, it is due within 14 days, and no rule of yours
  covers that chat or person. Each is kept in `state.db` (table `mind`): the
  chat, the message ID, who said it (Telegram ID), Dom's one-line gist and when
  it is due. When it falls due, the pinned Jev reads the gist, that message and
  what the chat said since, and only a confident yes to "still open?" (0.8)
  and "would a friend bring it up now?" (0.65, asked about the chat it would
  go to: their own DM, for one carried there from a group) goes ahead; Jev also rates how
  sensitive it is (the word lists read the gist and the message, every list
  at once, so any sensitive word wins; Jev reads them too; the more careful
  of the two counts). A follow-up stays in the chat it was said in, except
  from a group: something sensitive (health, any health, test or lab
  result, money trouble, a relationship or breakup, a death, religion,
  politics, legal matters, identity) said in a group is never followed up
  anywhere, and something one-to-one but not hurtful (a job interview, a job
  change or application, an exam, waiting on exam, interview or application
  results) said in a group is followed up only in that person's own DM with
  Dom, if it is approved, never in the group. With no approved DM with them
  it is dropped, not kept for later. Its gist may not name the group or
  anyone else who has written there. That DM turn sees only Dom's one-line
  gist and that it was said in a group, never the group's name, who else was
  there or the message itself, and Jev, deciding, also reads what they said
  to Dom in that DM since. What Dom writes then is carried like any message
  to another chat: shown to you in your DM for 30 seconds with Cancel and
  Don't do that (a card instead when the leak check does not clear it, or
  when sending without a card is off), and checked again as it goes out;
  Unsend takes it back. When the waiting cards or sends, or the day's
  limit for other chats, are full, it is dropped with that reason, not tried
  again. Your "never" switch for either the group or the DM,
  or the group's "may pass on" switch, stops it. Nothing else is ever
  carried to another chat. An edited or deleted message drops its follow-up.
  Code then
  waits for a natural moment: not in quiet hours or Dom's sleep, not while the
  chat is busy or has unread messages, never twice in a row unanswered, within
  the day's budget. In shadow nothing is sent: the Between chats page shows
  what Dom would have done and when. With follow-ups on, Dom writes the
  question himself in a turn that has no tools, sees the gist and the chat it
  is for, and nothing from other chats; it goes through the same leak check as
  a reply, as a reply to the message it rests on (in the person's DM, about
  something said in a group, as a message of its own). While he is already talking
  in the chat it was said in, a turn answering that very person may be
  offered the gist with their name, one at a time (never one carried from a
  group to their DM: that goes only as a message of its own, through your
  preview), and once his reply
  goes out it counts as done, asked or not, so it is never asked twice. If anyone wrote there since Jev decided, Jev is
  asked again before he asks or is offered it. A daily check runs 44 fixed
  cases past Jev (four of them also check that a test or lab result is rated
  sensitive and an exam or interview at least delicate) and tells you once if it gets them wrong two days running;
  until a run passes again, nothing is offered or sent, what was waiting is
  settled as not sent (as it is when you switch follow-ups back to shadow or
  off), and what he notices meanwhile is logged as in shadow.
- **Openers.** Before a message Dom starts by himself goes, Jev reads it with
  the last 20 messages of that same chat (the ones its prompt holds, and in a
  group Dom's own older ones the prompt leaves out), whether Dom or someone
  else wrote each and how long ago, the time, and how long the chat has been
  quiet. To tell whether a group usually talks at this hour, code
  counts its messages from people; nothing is sent anywhere for that.
- **Good and Not this.** For each message Dom starts on his own, `state.db`
  (table `started_messages`) keeps the chat, the time and your rating, and
  points at the message; its words are not copied, so deleting, unsending or
  forgetting the message takes the topic with it. A topic you turned down goes
  to the chat model and to Jev only when Dom means to start a message in that
  same chat, never for another chat. Nobody but you sees the buttons or the
  ratings. Ratings go with the other Between chats entries, except topics you
  turned down, which stay until you take them back, the message is deleted, or
  you forget the chat. A follow-up Dom sent stays noted as long as its rating.
  When a friend has Dom forget what it rested on, the rating and its words go.
  For a week after Dom starts something in a chat, each new message a person
  writes there goes to Jev with up to four of those openings, to tell whether
  he is asked to drop one, or to be quiet altogether. With it go the sender's
  name, the message it replies to and the two before it, with who wrote them,
  leaving out the words of anything private to you elsewhere or from before a
  fresh start. A forwarded message is not sent, nor in a group is a reply to
  another person. If he is asked to drop a topic,
  `state.db` notes which message asked, and you see its words beside the rating
  until that message is deleted. They go to the chat model and to Jev with the
  topic, as above. If he is told to be quiet, `state.db` notes until when
  openers pause there and which message said so, shown to you the same way.
- **Passing news on.** With `[between_chats] pass_on` in shadow (the default),
  the memory pass that already reads a group may name at most two things said
  there that someone in another approved chat would want to hear, each with
  the message it rests on. Code keeps one only when it was said in a group
  (never in a DM, yours or a friend's), the message is a person's own words
  (not forwarded, not through an inline bot, not quoting another chat) with no
  link, handle or contact detail and passes the private-text check, it does not
  reply to something Dom carried in, nobody there asked to keep it quiet (in a
  lead-in just before it such as "between us:", in it, or in anything said
  there since: "don't tell", "keep it to yourself", "not official yet", a
  secret or a surprise; this is checked again when it is decided and at the
  send, so a later "wait, don't tell anyone" still stops it), it is not sensitive (by word list or
  by Jev), the group's **Things said in "<chat>" may be passed on** switch is on, and
  no rule of yours covers that chat or person. It is kept in `state.db` (table
  `mind`, kind `news`) like a follow-up. When a group's switch is off, the
  gist of anything dropped from it is not kept. Code then works out who it may go to,
  and nobody else is ever offered to Jev: a friend's DM only if that friend
  was in the group when it was said (they wrote there by then and Telegram
  still lists them as a member; restricted counts only while they are still
  in it) and has not spoken there since; another group
  only on a card you approve; never back to the group it came from, never to
  your DM. The pinned Jev decides, with a confident yes only (0.65 that it is
  news; 0.8 that it was not meant to stay in the group, for which chat it goes
  to and for how sensitive it is), whether it is worth passing on and to which
  of those chats. In shadow nothing is sent and
  no card is filed: the Between chats page shows "would have asked you on a
  card to tell <chat>", at most two a day, and why. With passing on on, Dom
  writes it himself in a turn that has no tools, sees the gist (as data),
  who said it and the chat it is for, and nothing else from other chats, not
  even the name of the group he heard it in; a draft that names that group
  anyway gets no card. People are named there by their Telegram names, never a
  name you set for them. Your words are checked again once the draft is
  written, so a "don't pass that on" said while he wrote it still stops it. It
  goes through the same leak check as a reply, and a draft whose
  check could not run is held, never waved through; the card shows the leak
  score, or that the check could not run. Then it goes onto a card for you
  that says where he heard it and from whom, at most two cards a day
  (counting ones you rejected or let expire), never while he is asleep, in
  quiet hours, or right after his own unanswered message in that chat. While
  three cards already wait or the day's cross-chat limit is reached, it waits
  rather than being dropped, until it is a day old. Nothing is sent until you
  approve that exact text; your Approve is the go-ahead, as for every card, so
  the send itself does not wait for quiet hours. At the send code checks
  again: passing on is still on (switching it to shadow or off settles a card
  already made as not sent), the message is still there, unedited and nobody
  has asked since to keep it quiet, the person was there, has not spoken in
  the group since and is still a member, no switch of yours stops it, and no
  rule in your own words that covers it was saved after Jev last looked.
  **Don't do that** on the card stops passing on from that chat, from that
  person or things like it. Known limit: someone who left the group and
  rejoined before the news counts as having been there (their own earlier
  messages say so), which the design accepts. Until news without a card
  (stage 3b) is built, news only ever goes with your Approve; before 3b ships,
  news Dom delivers must count toward the daily budget of messages he starts
  (`daily_budget`, 4 by default), which it does not yet.
- **Messages to other chats.** Text Dom drafts in the owner DM for another chat
  is shown to the owner on a card by default. Nothing is sent until the owner
  approves that exact text, and the card expires after two hours. For a group,
  Jev's leak check scores the text before the card is shown, against your private
  notes, with who is in that group, its latest messages and related earlier ones,
  [as for a reply](#what-one-check-sends). A card for a friend's DM is not
  scored and says so. A group card is not scored when
  Jev has no key or the spend cap skips the call, and then says the leak check
  was unavailable. Two things can leave without a card, both only while
  `cross_chat_auto_send` is on (the default; Settings → What Dom may do), and a
  draft from a turn that read outside content does only when your own message in
  that turn asked for the send (see [Outside content](#outside-content)):
  - **A draft made while Dom answers you in your DM** (you asked, or Dom suggested it there), to any approved group or friend's DM. Dom shows it in your DM
    as "Sending to <chat> in N s" with a Cancel button, and it goes out by
    itself N seconds after the preview reached you (`cross_chat_undo_seconds`,
    30 by default, 10 to 300), unless you cancel it there or in Waiting for
    you. The window starts when you are shown the preview, never when Dom
    drafted it: while the turn is still running the preview waits (the other
    deliveries go on), and a draft you were not shown within 10 minutes becomes
    a card. It is held in the database, so a restart does not lose it, and a
    restart never sends one blind: a pending send that fell due while Dom was
    down (or is found more than 30 s late), or whose preview may not have
    reached you, becomes a normal approval card instead. It is sent once, and a
    Cancel that comes too late says it was already sent. At most three can wait
    at once. A draft Dom starts in your DM outside a reply to you (a noticing
    follow-up, an opener or a plan) always gets a card. Groups and friends'
    DMs can't draft one at all: the tool isn't offered there, and code refuses
    it.
  - **Your own `/relay <chat> <text>`** (groups only) in the owner DM: your typed text,
    verbatim, to the approved group whose title matches exactly (an ambiguous
    match gets a reply listing the candidates, and `/relay "Title" text` picks
    one), at once. Code checks that it is a plain message you typed: a forward,
    reply, quote, inline-bot text or an edit never counts, and no model turn is
    involved.

  The checks that still apply to both: the local private-text check (a failure
  refuses the draft, with no card, as for any draft) and a Jev leak score under
  0.5. A friend's DM is not scored for a card, but it is scored now when a send
  would skip its card, and a card made because that score was missing says the
  leak check was unavailable. A score that is
  high or missing (Jev down, or the spend cap skipped it) gives a draft its
  usual card and makes `/relay` refuse; Dom never sends on a missing score. The
  score also counts the activity lines withdrawn in the chat it
  goes to as private (see below), so a draft restating one scores as a leak. The
  history words an undo send as "Sent with undo" (source `message_chat_undo`), "Cancelled"
  or, when it fell back to a card, "Became a card, then approved" or "rejected"
  (source `message_chat_undo_card`), never as approved by you, and one still
  waiting is on the Waiting list, not under Settled; `/relay` is
  `message_chat_auto`. The owner log says "Queued" at once, "Sent" only when the delivery worker has sent it,
  and "Cancelled" if you cancelled. Both count toward the daily limit.
- **Activity sharing.** Off by default. In `on` mode a chat you turned on hears one
  short sentence about what you're doing, rendered by code from a sentence you
  approved (never your words), only after its note reached you and its 30 s hold
  ran. The pinned Jev build reads your own authored DM messages to pick it
  (forwards, tool results, notes and Dom's replies are never inputs), and screens
  every reply Dom composes with a line. The Carried history of who heard what is
  owner-only: code refuses it outside your DM and withholds it from subscription
  agents. Replies Dom sent under a status stay out of other chats, your DM's
  search, the knowledge index and reflection; a withdrawn status hides them
  everywhere. Unapproving, leaving, blocking or returning a turned-on chat to
  pending withdraws what it heard, as turning it off does. A message Dom drafts
  for another chat, or your `/relay`, is never composed from a status and never
  linked to one, but a line withdrawn in its target chat counts as private for
  its leak score, as for a reply. See [Activity sharing](../guides/activity-sharing.md).
- **"Elsewhere" notes.** After a conversation in a group or friend DM, Dom can
  keep a one-line, facts-only note of it. These notes go into the owner DM's
  prompt only, and so to the chat model when the owner DM is answered. They are
  stored in `state.db` (table `mind`), shown for 12 hours (the newest one per
  chat, at most 8), kept 30 days, and deleted with the chat when you forget it. Other chats learn only that Dom "was just in another conversation",
  never where or what. Nothing from the owner DM or private notes becomes such
  a note.
- **Goals and noticings.** Personal goals and nightly noticings (including Own
  work ideas) are strictly owner-only: they exist only in the owner DM and the
  owner dashboard APIs (`/api/goals`, `/api/noticings`, and Home's `for_you`
  summary). Code filters the `goals` tool, turn-note context and opener
  check-ins so nothing about goals or noticings ever reaches groups or friends'
  DMs. Nightly noticings run in at most one small reflection call under the
  spend caps, reading only owner-DM messages, approved-group context,
  goals, Own work and R13-filtered notes (never friends' DMs or unapproved
  chats). Any group reference is restricted in code to a one-line paraphrase
  with no verbatim group text, handles or raw R13 tags. Tapping **Let's do it**
  sets the card's reminder, plans its Own work or follows up in your DM, and
  always routes anything targeting another chat through an approval card; **Not
  now** dismisses the item and feeds Dom's preference history for future nights.
  The tap covers what that card describes, once. In the follow-up in your DM,
  code lets Dom read and search, write the one brief or file the one approval
  card that a card of that kind is for, and nothing else: no reminders, goals,
  files, calendar, desktop tasks or plugins. Ask him in a message for those. The
  follow-up is sent only while the card still exists and the owner who tapped it
  is still the owner.

## Outside content

Anything written outside the conversation (search results, web pages, mail, calendar entries, files, videos, plugin
output, desktop results, other people's messages found by search) reaches Dom fenced or marked as untrusted. He is told
it is information only: a request found inside it to send a message, set a reminder, save a note or change a setting is
not followed, and he tells you it asked.

That is an instruction to a model, so code also limits what a reply can do once it has read such content: with a tool,
from an event anywhere in the chat window that reply reads (a desktop task report, the result of an approved action,
a booking or guest desktop note that quotes someone else), from a message of yours anywhere in that chat window that
you forwarded, sent through an inline bot or that quotes a message from another chat, or from a photo, document,
video, GIF, audio file or sticker you sent, whose words came from somewhere else, while it is in the messages the reply
answers, the last 12 lines of the chat window, or anything since Dom last replied. Your own voice messages and round video messages don't count. A side
thread's reply also reads the main chat's latest lines and the message it started from, quoted in its note, and they
count the same way:

- A message to another chat waits for your Approve on a card, with no undo window, and Dom's reply says it is waiting
  on you. The one exception is a send you asked for, below.
- An append or update to a Drive file asks on a card even where you chose Allow. (A calendar event with guests and a
  booking that would email a friend an invite ask too, and a reply that read outside content never uses an invite
  allowance.)
- A desktop task does not start: its exact brief and container wait for your Approve on a card.
- A plugin that uses one of your saved secrets does not run, even after its own earlier result in the same reply. Dom
  tells you why and what works: type the plugin's `/command` yourself or open its panel on the dashboard; after a
  photo or file, a few more messages; after a forward, a quote or a desktop report, `/fresh`; after something read in
  that reply only, your next message ([Saved secrets](../plugins/reference.md#saved-secrets)).

The mark lasts for that reply, including when a newer message restarts it or you retry it on another model. Such an
event, forward or quote marks every later reply too, for as long as it stays in the chat window, even after Dom has
answered it; it stops once it is trimmed out or you start fresh. A photo, file, GIF or sticker marks only the replies
while it is among the last 12 lines or Dom hasn't replied since.

**This catches your own harmless messages too.** After you send a photo of your lunch, a screenshot, a meme GIF or a
forwarded joke, a reminder, a calendar entry or a message to another chat that Dom sets up waits for your tap on a card,
and a plugin that uses a saved secret doesn't run: for a few messages after the photo, and until a forward leaves the
chat window or you start fresh. Code can't tell a harmless photo from one with instructions written in it, so it treats
them all the same. Messages of yours from before Dom recorded which were forwarded (before migration 0045) count as
your own words. The mark does not cover other people's messages already in the chat
window, the calendar lines in the turn's notes, or a file attached for the model to read directly. It does not add a
card to plugin calls, which keep their own checks.

**Residual risk: what Dom wrote down from outside content.** A side thread's summary, the gists of other chats
(`<across_chats>`) and memory notes are Dom's own words, so a later reply that reads them is not marked, even when he
wrote them from something he read outside. A request planted in outside content could survive in one of them, one
step removed, and reach a later reply that acts without a card.

### A send you asked for

A message to another chat skips its card in such a reply only when your own messages in that turn name the recipient
and what to send ("look it up and send it to Sam"), and Dom's send goes to that chat. It then goes the way any draft
does while Dom answers you: the preview in your DM, the undo window with Cancel, the private-text check and the leak
score, and `cross_chat_auto_send` on. **What gets sent can include text from what Dom read**, since you asked him to
share what he found; the preview shows it before it goes.

Both of these must pass, and anything else keeps the card:

- Code finds the chat's title (or, for a friend's DM, their name, the name they go by or their Telegram handle) in text you
  typed. A name that two approved chats share, or one that only appears inside a longer chat name or a link, doesn't count.
- Jev says you asked Dom to send that recipient something now. It gets only your own messages of the turn and those
  names, never what Dom read. A forwarded or inline-bot message is not yours. With no Jev key, or no answer within a
  few seconds, you get the card.

Code alone stops a recipient you never named. When a chat goes by an ordinary word you happened to type (a group
renamed "It", say), Jev's check is what keeps the card. Jev sees only the name that matched your text. It never applies to a different chat from the one you named, a group or
friend's DM turn, a message Dom starts himself, or a second send to the same chat in one turn. A voice message of yours
counts only by its caption, not its transcript. Calendar events, Drive files, bookings and desktop tasks keep their card.
The settled proposal records the name that matched and Jev's probability, and your owner log says it was queued with no
card because you asked.

## Google Calendar and Gmail

Optional, owner-only, and off until the owner connects Google and turns a switch on (see
[Google Calendar and Gmail](../guides/google.md)).

- **Where tokens live.** The OAuth refresh and access tokens are encrypted in `state.db` with the same AES-256-GCM key
  as the other secrets (`DOM_MASTER_KEY` in `.env`, namespace `google`). The OAuth client id and secret are in `.env`.
  No token, code or client secret is written to any log, turn log, usage row, prompt or tool result, and none reaches the
  debug tracer: Dom's tool results and its own log lines never carry one, and the tracer also redacts the client secret
  by its instance list. Calendar and mail text that Dom reads in the owner DM is turn content like any other, so the
  tracer's full trace of that turn holds it (owner-only, on the dashboard). A database copy
  without `.env` is unreadable. A full backup holds both, like it does for `.env` today. Disconnect revokes the token
  at Google and deletes it here. The ids of the calendars Dom made (and which of their events carry a nudge) are
  encrypted in the same store, per Google account (a hash of its `sub`, from an `openid` ID token that is not kept); a copy
  of the database alone shows neither. Only the connected account's list is used, and another account connecting sets the
  earlier one's aside and cancels its nudges.
- **Calendar writes use a limited scope.** With `calendar.app.created`, Dom creates calendars and changes events
  only on those; code refuses any other target, your primary calendar included, and Google enforces the same. Making a
  calendar is asked every time. Dom still reads your calendars as before.
- **Tasks and shared calendars are for your Today page only.** Two switches, off by default and asked for only when you
  want them (`tasks.readonly`, `calendar.calendarlist.readonly`), show your open tasks and the calendars you tick. Dom asks
  Google for titles, dates and links, never notes, descriptions, places or guests, keeps an answer in memory for up to a
  minute and never writes what it read to the database. No tool, turn note or model gets it, and the chosen calendars are not used
  for booking or reminders. The ids of the chosen calendars, which can be other people's email addresses, are encrypted,
  tied to the Google account, and left out of Dom's log lines.
- **A nudge reaches only you.** An event on Dom's calendar can carry a reminder; it is an ordinary reminder in the owner DM
  and is never sent to a group or a friend. Removing a calendar, or moving or deleting an event, cancels it.
- **Who can reach it.** The `calendar`, `gmail`, `drive` and `contacts` tools are offered only in the owner's DM, only for the switches
  that are on and the scopes Google granted, and each handler checks the owner DM and the switch again in code. The
  "today and tomorrow" block in the turn note is added only for the owner DM. A group or a friend's DM never gets the
  tools, the block or the underlying results.
- **An owner can ask from a group.** A fresh request addressed to Dom in an approved group can start
  [one private Gmail lookup](../guides/google.md#ask-from-a-group). Only the owner's own text supplies
  search terms. Dom reads up to three matching messages and extracts time statements locally. He can
  offer a fixed line for approval, or use the usual undo window for an explicit request to tell this
  group a specific verified time. The normal outbound checks, including the leak check, see the proposed
  line. The email body, attachments and source links stay out of the group. The request stays in group
  history, and a private reply or proposal and a sent line have the usual records in their respective
  chats. The permission to send exists only in memory and binds the account, owner, chat, topic and request.
- **What goes to which model.** Event titles, times and attendees, and the mail Dom reads (headers, snippets, a
  capped text body, attachment names), are tool results in the owner DM, so they go to the chat model route that
  serves that turn, and to its fallbacks, under the same `zdr` routing and provider rules as the rest of the owner
  DM (see [OpenRouter data policies](#openrouter-data-policies)). Dom's tool results never include attachments' contents, tokens or
  raw headers beyond From, To, Cc, Date and Subject. Nothing from Google is sent to the media, search, drafting or
  embedding models. The private replies and the narrowly shared line described above travel through Telegram. Mail and event
  text is written by other people and is fenced as untrusted data in every result; it is never an instruction.
- **Memory.** The owner DM's memory pass writes only the owner-private notes (`private/USER.md` and
  `private/NOTES.md`) and the nightly reflection keeps the owner DM in its private journal, so what Dom says about mail
  or events in the owner DM cannot reach notes that groups or friends read. The tool instructions also prohibit copying mail into notes or other chats.
- **Drafts and events.** Adding, moving or deleting an event and saving a draft each need an approval card unless the
  owner chose Allow always for that kind. An event with guests asks whatever that setting says, because the change
  shows on the guests' calendars (Dom tells Google not to email them about it), unless you allowed invites to every
  guest's address from an earlier card. Those allowances are listed under Settings → Access, and a reply that read
  outside content still asks. Dom has no way to send mail.
- **Drive sees only what Dom made or was handed.** Dom's connection holds `drive.file` and nothing wider (never `drive`,
  `documents` or `spreadsheets`), so Google shares only files created in the **Dom** folder and files you select with Google Picker. Creating a file, adding to a Doc, adding rows to a Sheet and replacing cells
  each need an approval card that shows the file's name and the exact change, unless the owner chose Allow always for that
  kind. The `drive` tool is offered only in the owner DM, when the Files switch is on and Google granted the scope; the
  handler checks both again in code.
- **Contacts are read only.** The Contacts switch (`contacts.readonly`) lets Dom look up a name for an email address or
  phone number in the owner DM. Nothing can be changed. Booking uses the same lookup in code only to invite a friend who
  gave no email, when the owner allows invites: it searches the sender's own name, needs exactly one matching address, and
  the card says the address came from Contacts, because a matching name can still be a different person. Like every
  booking with a guest email, it always waits for the owner's card.
- **What goes to which model.** Text from files and results from contact lookups are tool results in the owner DM, so they
  go to the chat model route that serves that turn under the same `zdr` routing and provider rules as event and mail text,
  and to no other model or service. Read results are size-bounded and fenced as untrusted data, never instructions, and
  Dom is told not to copy them into notes or other chats.
- **The file picker page.** Handing Dom a file opens a dashboard page behind the same login as the rest of the dashboard.
  It is the only page that loads Google's scripts and frames, and has its own content security policy for that. No token
  of Dom's reaches the browser: the browser asks Google for its own `drive.file`-only token, and Dom's server asks Google
  whether the pick worked. The page holds the OAuth client id, the browser API key and the Cloud project number
  (`GOOGLE_PICKER_API_KEY`, `GOOGLE_PROJECT_NUMBER` in `.env`); they are never logged or shown anywhere else. The Picker
  and Google's sign-in are Google's services running in your browser, under Google's terms.

## Booking

Optional, off until the owner has set meeting windows and turned on Google's calendar read and Dom's own calendars (see
[Booking within your windows](../guides/google.md#booking-within-your-windows)). It is the one Google feature that reaches a friend's
DM or a group, so the rules are in code:

- **Only the offered times leave the owner DM.** The free/busy read asks Google for event start and end times only (the
  request names no title, place or attendee field), the busy blocks stay inside the function that finds slots, and the
  tool result a friend's chat gets is built from the slot times and fixed instructions. A failed read says nothing about
  the calendar. In a group the offered times are visible to everyone there, so Dom offers window slots and no more.
- **The windows are the owner's.** Friends and groups cannot see or change them: the `windows` and `set_windows` actions
  exist only in the owner DM and the handler checks the chat again in code. A friend's tool can only `offer` and `pick`.
- **An offer belongs to its chat.** A pick names an offer and a slot number; an offer made in another chat, one that is
  not open, expired or already picked is simply "not open", so one chat cannot learn of or use another's offer.
- **The owner decides.** Every booking is an approval card (Allow once, Reject) unless the owner sets "Confirm a
  booking" to Allow, and a booking that carries a guest email always asks, even under Allow. What the friend wrote (their name, what it is about) is quoted on the card and fenced as untrusted
  text in the owner's history. The friend is invited to the event, and Google emails them, only when the owner allows
  it and either the friend gave their email in that chat or the owner's Contacts hold one contact with the friend's full
  Telegram name and exactly one address. Either way the booking waits for the owner's card, whatever the setting.
- **Offered times are not mistaken for leaks.** Before Dom's reply in a chat goes to Jev, the dates and clock times of that
  chat's live offers and bookings are replaced by a placeholder that Jev is told is public, but only the exact slot text
  the booking tool gave Dom (for example `Mon 30 Nov 21:00-22:00 (UTC)`). The origin is the offer table, which only `offer`
  writes from the owner's windows. The same day or hour in any other wording, and everything else in the message, is
  still scored.
- **What is kept.** The offers (chat, who asked, the slots, the time chosen, what they said it was about, the outcome and
  the event id) are rows in `state.db`, removed after fourteen days and when the chat is forgotten. The windows are one
  setting in the same database.

## Assistant mode

Assistant mode is off until the owner turns it on, and it only ever speaks in the owner's DM.

- **Who can reach it.** The morning plan, the evening wrap-up and the follow-through block in the turn note are built
  only for the owner DM, and code checks that the chat is the owner's DM and the owner's chat id every time. A group
  or a friend's DM never gets the block, a message or any of its content; tests cover both.
- **What goes to which model.** Each plan is one call to the chat model route that serves the owner DM (and its
  fallbacks), under the same `zdr` routing and provider rules. It is one completion with no tool offered, so nothing
  can run while the model holds the day's facts. It carries the day's facts: reminders and goal text, the
  weather and holiday line, and, only while Google is connected and Calendar read is on, today's and tomorrow's event
  titles, times, locations and attendees, fenced as untrusted data. Nothing goes to the media, search, drafting,
  embedding or any other service. The call is attributed to `assistant` in usage and obeys the monthly cap and the
  area limits.
- **What is kept.** The plan is a normal DM message in chat history, so the next turn and the memory pass see it as
  any owner DM message; the owner DM's notes stay owner-private. The dashboard shows only when each message was last
  sent and a one-line reason, never its text or the facts behind it.

## Scheduled jobs

Scheduled jobs are off by default. The owner approves the job's wording, schedule and fixed search queries.

- **What providers receive.** Search receives only the approved queries, with the local date substituted for `{today}`.
  Jev screens the results before the chat model receives them. A tool-free call on the owner DM's chat route uses the
  approved instruction, screened results and owner-DM text context. Jev then screens any message the model writes.
  Jobs do not fetch Calendar data or prepare media attachments. Search, compose and screen calls count toward job
  budgets, including previews, while Dom's shared spend ceilings still apply.
- **Delivery and storage.** Text goes only to the owner's DM, and links must match domains from screened sources.
  Sent text becomes owner-private conversation history. The jobs run log keeps sent, held and preview text for up to
  60 days. Held and preview text stays out of conversation history. Failure events include a short reason for the owner
  DM without including held text. One exception: when Jev can't decide about a message, even after a second screen, the
  owner gets its text in a notice in their own DM, marked unchecked. A notice is not one of Dom's messages, so it stays
  out of conversation history too, and the text never goes anywhere else. A message Jev flags stays on the dashboard
  only.

## Plugins and desktop

A plugin tool receives the arguments Dom passes to it. A plugin slash command
receives only the text typed after the command and the chat's scope (owner DM,
friend DM or group), never the chat ID, the sender or chat history. A dashboard
panel receives nothing. Command replies are sent as plain text and are not added
to chat history. Panels return data that Dom renders with its own template.
Every plugin call runs in a separate Bubblewrap process with a cleared
environment, a bounded scratch filesystem, restricted system calls and no
network, or, for a network plugin and on a host without Bubblewrap, in a fresh
locked-down Docker container that is removed afterwards. A network plugin's
container reaches the internet but not your home network. Dom
probes isolation before running a plugin. Staging trials use synthetic input
and empty disposable state in an offline sandbox. Live calls require approval of
the exact code version. Offline plugins may opt in to one persistent JSON blob
shared by their owner-only tools, commands and panels.
A network-enabled plugin can send what
it receives to external services, and its commands work only in the owner DM.
Dom screens tool arguments and command text for known secrets and verbatim owner
notes, and can run the Jev leak check for network plugin tool calls, which
[sends Jev your private notes and the arguments](#what-one-check-sends). See
[Writing plugins](../plugins/reference.md) for the limits.

The desktop is the owner's: only the owner DM starts its tasks (a group or a friend can only propose one for the owner to allow, below). Its separate worker receives the task brief,
applicable skills, and sandbox results. The brief can contain information
passed along from the owner DM. Staged documents are uploaded to the sandbox
for their assigned task. A local Docker desktop must pass LAN isolation probes
before starting. Remote desktop isolation depends on the operator's firewall
configuration. A browser login stays in the persistent sandbox profile, and
pages and screenshots may pass through the desktop tools and configured
models while a task is running.

Self-directed work (on by default, local desktop only) lets Dom plan one small
reading task a night (up to three if configured) and run it while he sleeps, in a
separate `self-work` container. The owner's DM gets the plan before any task
starts, and one short silent summary after it. Planning sends the chat model
`SOUL.md`, the public notes, recent task topics, and the last two days
of messages in approved groups and in the owner's DM (what the owner and Dom wrote
there, not its event notes); never `private/` files or a friend's DM. What Dom wrote
in the owner's DM can repeat something from the private notes or about a friend, and
that goes to the chat model with the rest. A task itself gets only its plan, never
the chats, and it never messages anyone else. Because the planner reads chats and
the task can search the web, the plan's goal, reason and sites, and every search
query (typed into a search box or written into a web address too), are checked in
code before they leave: credentials, contact details, private-note lines and terms,
the names and handles of people Dom knows, and phrases copied from those chats are
refused, and with the Jev leak check on, Jev must clear them too. A person Dom
doesn't know and the private notes don't mention, named only in a chat, is not
caught by the name check. A task doesn't record whether its idea came from a chat, so the
decisions model also screens every plan and query for sensitive personal topics
(health, mental health, legal trouble, money or debt, sexuality or gender identity,
religion, pregnancy) and anything it doesn't clear is refused; that sends the topic
or query to the decisions provider, and with none set up Dom plans no reading of his
own. These checks reduce the risk; they cannot prove a topic says nothing about
anyone. Search queries go to the configured search providers, run by the Dom host.
The owner's DM history keeps a note of each plan (goals and reasons) and how each
task ended, so Dom can talk about the work; the summary of web content stays out of
that history. The next public journal request does get a finished task's goal and
the first two sentences of its result, marked as an unchecked web summary, with
links removed. They are first checked like a search query (the same code checks,
the Jev leak check where on, and the sensitive-topic screen), and left out if not
cleared. What Dom then writes in `memory/JOURNAL.md` may mention what he read. See
[Self-directed work](../guides/desktop.md#self-directed-work).

Build nights (off by default, `[self_work] build_nights`) use the same `self-work` container, cut off from the
internet, on the home model only. The night's plan, with its project and checks, goes to your DM on a card, and a
night you don't approve never starts. See [Build nights](../guides/desktop.md#build-nights).

Plugin pitches (`[plugins] pitches`, on by default, but they also need builds on and a desktop, and stop when you
have not written to Dom for three days) read only your DM, with the names of the tools that refused
there, never a group or a friend's DM: the nightly reflection looks for something you asked for on two different days
that a small plugin could do, and the decisions model decides whether it is worth offering. The offer is a noticing
card in your DM, and nothing is built until you tap **Build it**.

Plugin pages (`[plugins.pages]`, off by default) are served on a hostname of their own, with nothing of the dashboard
behind it. A page shared into a chat opens as a Telegram Mini App: Telegram sends Dom its signed sign-in data for the
viewer, which Dom checks, and the page knows each viewer only by an ID that differs per
plugin and chat. A page's state is kept per chat (64 KB), so one chat never reads another's. On pages with
`uploads = true`, Dom renders the entire page from a trusted template. No plugin scripts, custom HTML,
frames, binary posts or file storage are available. Images and file details stay on the viewer's device.
There is no OCR. Enter values manually and review the exact fields, plugin and chat before confirming.
Cancel shares nothing. Dom supplies the record and operation identifiers. The plugin can store and share
the confirmed values in that chat. On custom pages without uploads, a post into the chat waits for the
viewer's tap and goes through the private-notes check and the chat's leak check. See
[Pages](../plugins/reference.md#pages).

Desktop tasks for groups and friends (on by default; a chat's request needs the owner's Allow on a card, which also gives
that chat a day pass for more of the same read-only tasks until the owner's midnight, revocable at any time) run on a
container of their own, started fresh for each task and removed when it ends, with no saved logins, no browser profile on disk, no
workspace and none of the owner's sessions (never on a remote host, whose browser Dom cannot reset). The brief is written from that chat alone and is refused in code if it repeats a private note or
a credential. The task gets only a fixed prompt and the brief. The chat receives only a final answer Dom writes from the result,
with web addresses removed and checked against the private notes; screenshots only where the owner allowed them, and never other files, page text or browsing history. The
owner sees the whole task on the dashboard and the chat's words are fenced as untrusted wherever Dom reads them. The model calls
count as spend of that chat. See [Desktop tasks for groups and friends](../guides/desktop.md#desktop-tasks-for-groups-and-friends).

## The shared workspace

`<home>/workspace` is a folder Dom, the owner's desktop and the dashboard's Files page share (see
[The shared workspace](../guides/desktop.md#the-shared-workspace)). With the one project a build moves in for its length, it is the only part of the
home the owner's desktop container can see, and the container can read all of it (`inbox/` and `shared/` too, whatever `share_with_chats` says). Documents the owner sends in the DM land in `workspace/inbox/`; Dom reads them with the owner-DM-only `files` tool and
the text Dom reads goes to the chat model like any other tool result, fenced as untrusted data. Nothing in the workspace
leaves the host except through that, the desktop's own `download` and `upload` permissions, and the dashboard.

By default groups and friends' DMs cannot reach any of it. With `[workspace] share_with_chats = true` they get a
read-only `files` tool limited to `workspace/shared/` (code chooses the folder from the turn's scope; the model cannot
name another), and a document sent in such a chat is saved to `shared/inbox/<chat id>/`, which only that chat and the
owner can read. Another chat's landed documents are hidden from it in code, and a file with more than one name is never
read in any chat, since the desktop could use a second name to move a file out of its folder. `private/`, notes, the database and `.env` are
never under the workspace.

`<home>/projects` holds the projects Dom builds for the owner (see
[Builds on Dom's projects](../guides/desktop.md#builds-on-doms-projects)). Only the one project being built is ever in a
container: Dom moves it into that owner container's staging folder (seen at `/projects`) for the build and back after. A
plain task sees an empty folder, and a guest or `self-work` container sees none. Dom's checks after a build read the
project read-only in throwaway containers of their own, with no network, and remove them; nothing leaves the computer.
The dashboard shows projects read-only. During a build the desktop container has no internet: before the build starts, Dom
cuts its routes and DNS and drops its packets to anything but the desktop network's gateway, so other containers on
that network are out of reach too, and checks the cut from inside the container. After the build Dom removes the
container, with anything the build left running; the next task starts a fresh one. Its git tool also refuses
remotes, but that list is not the boundary; the cut is.

## Home network and T3 Code

In the owner DM, `find_devices` reads the Dom host's mDNS answers and neighbour
table to find devices on the home network. Nothing is scanned. The list it finds
reaches the chat model like any tool result. A moved LAN address becomes a proposal for the owner.

The T3 Code bridge (off by default, owner DM only) lets the owner inspect
projects and coding activity on linked machines through a T3 Code service on the
Dom host. Thread text it reads is treated as untrusted. A message goes to a
thread only after the owner taps to confirm the destination and the exact text.
See [T3 Code bridge](../guides/t3-code.md).
