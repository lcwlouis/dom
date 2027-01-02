# Voice notes, round videos and photos

Dom is a personal bot. The optional studio generates its voice notes, round
videos and photos on a separate machine you run. Enable it in the instance's
`config.toml` and put the matching bearer token in `.env` as `STUDIO_TOKEN`
(or the name in `token_env`). Set `base_url` to the server origin and restart
Dom after changing the connection settings. Under **Settings → What Dom may
do**, you can change the five feature switches while Dom runs. All five start
off. Special videos are available in the owner DM only.

Dom sends ordinary bubbles first. When generation is unavailable or a quota
blocks a note, the words can arrive as text. A failed video job can use a voice
note first if enabled and within quota. Generated photos are skipped when they
cannot be sent. See [Privacy](../concepts/privacy.md#what-leaves-the-host) for what Dom shares
with the generation service and Jev.

Studio can refuse a particular kind of media when a model fails or memory
runs low. Dom pauses that kind for 15 seconds. A smaller job, such as a local
voice note after a failed video, may still fit. A full Studio queue pauses
all local renders. Memory checks still run before each render.

When the chat model writes a bubble that promises media ("sending you a pic",
"here's a voice note") without setting its field, nothing is sent. Dom puts the
reply back to the model once, to set the field or drop the promise (only to drop
it when that media isn't on offer), and the turn log shows a `media promise`
step. A promise still standing after that one nudge is cut out of the bubbles, never sent, and a reply left empty
becomes "Can't send that right now." Only a direct promise to the reader counts: not a question, a negation, a
third party ("to her"), "take a look", a link, or words in quotes.

Dom checks the studio's health every minute with a 10 second deadline. One failed check (Wi-Fi
is rarely perfect) keeps the last good health for one more minute and logs at INFO; two in a
row, whether refused, timed out or broken off, mark the studio away and log one warning ("studio lost"). A media
request that cannot connect marks it away at once. While away, the next check comes 70 s later, then 140 s, 280 s and so
on up to 30 minutes; a check that works starts the 70 s again and logs "studio back". The repeated checks log at DEBUG,
so a studio that is off leaves a handful of lines a day, not one per minute. A media request that finds the studio away
looks once at once (at most every 2 minutes, and only when a probe is not already running). While the studio is away
Dom is not offered the kinds only it can make, so Dom never asks for them; a turn in a chat where such a kind is on
therefore starts that look itself, in the background (the reply waits for nothing), and the next turn finds the
studio back if it answered. Away
for 30 minutes, the owner gets one note in their DM history ("The studio host has not answered since HH:MM"), naming
only what the outage actually stops (the switches that are on and have no cloud backup with a key; when a backup covers
every one, it says nothing Dom sends is held up), and another when it answers again (what was told is kept in the database, so a restart in the middle of an outage neither
repeats the first note nor loses the second); Dom reads them like any failure independently work, so Dom can say why there are no voice
notes. Settings → Services shows "away since HH:MM UTC, next check HH:MM UTC". Once the studio
is set up, its card there also shows the version from the last good health check and why the studio last refused a
request (low memory, a failed model, a full queue, a refused token and so on), with the kind of request and when. Opening the page
sends the studio nothing, and the refusal is kept only until Dom restarts or you save the studio. Every studio log line names the request
(`health`, `voice`, ...).

A studio can be on and still refuse everything, most often for lack of free memory. When every job has been refused for a
day, and at least three were, Dom sends you one silent note with the last reason and what to try. Voice notes count too
when `[stt] base_url` is on the studio. The first job that works ends it, and a later run of refusals gets its own note.
A restart of Dom changes nothing.

A failed, refused or limited generation leaves one short, rate-limited event in
that chat's history; it never crosses into another chat.

Dom saves each photo, voice note and video note it sends, plus frame strips from incoming clips, under
the home's `media/` folder (size-capped by `studio.keep_cap_mb`), and Dom looks at
a generated photo before sending it when Dom's chat model takes images. See
[Media Dom sees and sends](../concepts/privacy.md#media-dom-sees-and-sends).

## Set it up

**Settings → Setup → Studio**, or `dom setup <home> studio`, asks where the studio runs (on this machine, on a rented
cloud GPU, or external APIs only), asks for its address and token, and tests it with a harmless health request. See
[Choose where the studio runs](#choose-where-the-studio-runs). Outside Dom you run the studio itself on its host
([studio guide](../../studio/README.md)) and, for a cloud GPU, join it and Dom's host to one Tailscale network.

## How readily Dom adds media

`studio.spontaneity` sets how readily Dom adds a voice note, video note or photo unprompted, in replies and when
Dom writes first. `studio.proactive` (on by default) turns good-moment nudges and opener media on or off. Settings →
What Dom may do → Media limits shows both:

| Level | The turn note says | Per-chat limits | Gaps | Proactive nudge (DM / group, spacing) |
|---|---|---|---|---|
| `rarely` | keep media for the rare moment one truly adds something | halved (rounded down, at least 1) | doubled | 20% / 10%, every 6 h |
| `sometimes` (default) | most replies stay text; use these sparingly | as set | as set | 35% / 15%, every 4 h |
| `often` | send one when it fits; a voice note or a photo now and then makes you feel real | doubled | halved | 50% / 25%, every 3 h |

The level multiplies the per-chat limits and gaps of [Limits](#limits) below; it never raises past the global daily
total, the spend caps or the switches, and a limit set to zero stays off. The level is your own baseline.
An event day's multiplier applies on top of it, but it can only raise a limit, and its ceiling
(`event_day_max_multiplier`) bounds only what the day adds: the two never stack past the ceiling. A configured limit of
2 with a 2x ceiling is 4 at most at any level. With a 1.5x ceiling, "often" already puts it at 4, above the ceiling of
3, so that day adds nothing; at "sometimes" the same day raises it to 3.

### Good moments and proactive media

With `[studio] proactive = true` (the default), code marks a turn as a good moment for a voice note or a photo at all
three paces and the turn note opens by saying so, naming only the kinds on offer right now ("This is a good moment for a
voice note or a photo: they asked what you're up to…"). A good moment is a hello or Dom's first exchange of the day in
that chat, someone asking what Dom is doing or how the day went, someone sharing a photo, a relaxed chat with no studio
media from Dom there for 3 hours, or an opener (Dom texting first, matching Dom's preset and mood of the day). Never: task
mode, a skill or a document arriving, a goal check-in, a factual question or a request for detail, someone asking for
media (Dom sends it then anyway), a bot's message, an owner message in a group (it may be answered privately, and private
replies never carry media), or when no kind is on offer (switches, limits, gaps, an away studio with no cloud backup). A
question counts as factual with or without a question mark, also after a lead-in ("hey, quick question: what is…", "btw
where…"). A turn that calls a tool is told, with the tool results, that the nudge has been withdrawn. Dom drops any
voice note, photo, round video or special video from the final reply and cuts any promises to send them. Media
explicitly requested in the message being answered follows the usual studio rules.

The pace sets how eager it is (one table, `NUDGE_PACE` in `dom/studio/policy.py`): at "often" a good moment wins its draw 50% of the time in a DM and 25% in a group, at most once per chat per 3 hours; at "sometimes" 35% / 15% / 4 hours; at "rarely" 20% / 10% / 6 hours. A won draw wins over the pace's own wording ("when in doubt, send text" at "rarely"): the note asks for media and an answer without it is put back once.

With `[studio] proactive = false`, no good-moment nudges fire and Dom's openers stay text at any pace; media you ask
for, and media the model adds on its own in replies, still follow the normal limits and switches.

Each nudge is rate-limited on its own from `NUDGE_PACE` in `dom/studio/policy.py`: at most one per chat per spacing
(6 hours at `rarely`, 4 hours at `sometimes`, 3 hours at `often`), and a good moment must also pass a draw (20% / 35% /
50% in a DM; 10% / 15% / 25% in a group). A turn that wins the draw claims the chat's spacing in the store before its
note carries the nudge, whatever Dom then sends (or doesn't), so an opener and a reply at the same time, or a reply
composed again after a newer message, never both hear one. When a nudged answer carries no voice note, photo or video
note (a sticker isn't one), it is put back once using the turn's shared single put-back. That second pass can only add
the media: the words Dom wrote first go out unchanged. A voice note or video note that only says the text again, or
that repeats the request's own words, is left out, and the text goes alone. Everything else stays as
it is: the per-chat and daily limits, the gaps, the spend caps, `local_exempt_from_budget`, the privacy screen, and the
style gates (a voice note is spoken, so its text never counts as a long reply). `dom eval tone` prints studio media per
day, split asked for and unprompted, with the nudges given, so the change can be read after a few days. The split is a
15-minute word-match estimate: an item counts as asked for when the sender of the message it answers asked for media in
the same chat and forum topic, since Dom last spoke there and in the 15 minutes before.

## Where the studio runs

`dom setup <home> studio` (see [Choose where the studio runs](#choose-where-the-studio-runs)) offers three paths:

- **On this machine.** The studio runs beside Dom (default address `http://127.0.0.1:8080`).
- **On a rented cloud GPU.** The studio runs on a machine you rent by the hour. Join that
  machine and Dom's host to one Tailscale network and use its MagicDNS name or Tailscale
  address as `base_url`, as [the studio guide](../../studio/README.md) describes for any
  studio on another network. Never open the studio's port to the internet; the bearer
  token is still required. Paste the token at the setup prompt or in Settings → Services:
  it goes to `.env` as `STUDIO_TOKEN` and is never shown again.
- **External APIs only.** No studio: `[studio] enabled = false` and the cloud backups below
  make the media.

Settings → Services edits the address and token later, and tests them with a harmless
health request.

## Limits

These are rolling windows per chat. The whole studio allows 12 delivered items
in 24 hours. A special video uses its own allowance and counts toward the gap
and studio-wide total.

| Chat | Voice | Round video | Photo | Special | Gap |
| --- | --- | --- | --- | --- | --- |
| Owner DM | 3 per day | 1 per day | 2 per day | 1 per day | 30 min |
| Friend DM | 1 per day | 2 per week | 1 per day | — | 3 h |
| Group | 1 per day | 1 per week | 1 per week | — | 6 h |

Customize these via `[studio.limits]` (`daily`) and
`[studio.limits.owner_dm]`, `[studio.limits.friend_dm]` or
`[studio.limits.group]`. Tier keys are `voice_daily`, `video_daily`,
`video_weekly`, `image_daily`, `image_weekly`, `special_daily` and
`gap_minutes`. A daily setting takes precedence over the corresponding
weekly setting.

**A gap per kind.** `gap_minutes` is the gap for every kind that has none of its
own. A kind can have its own with `voice_gap_minutes`, `video_gap_minutes`,
`image_gap_minutes` or `special_gap_minutes` (minutes, up to a week; `false`
unsets one). A kind with its own gap is spaced only from the last item *of that
kind*; the kinds without one share `gap_minutes` and space each other as before.
So with no per-kind gaps nothing changes, and with `voice_gap_minutes = 0` and
`gap_minutes = 30` a voice note and a photo can arrive together, two photos stay
30 minutes apart, and a voice note never holds back a photo. Settings → What Dom
may do → Media limits edits all of them (the per-kind gaps sit under "Gaps for
one kind"; empty uses the general gap).

When this chat's own gap or limit holds a kind back, Dom is told which and, for a gap, roughly when it ends, so asked for
a round video he can say he just sent one. The global daily total, an away studio and a private reply are never given as
the reason.

## Event days

Dom may raise the day's media limits for a special day such as a trip, a concert or a birthday. Dom declares it with the owner-DM tool
`declare_event_day` (a title, and optionally a date up to two weeks ahead and a
multiplier). On that calendar day (Dom's time zone) every per-chat limit and the
studio-wide daily total are multiplied by up to `[studio] event_day_max_multiplier`
(default `2`; `0` turns event days off). At most `event_days_per_week` (default
`1`) may fall within any rolling week; a cancelled one does not count.

The spend cap still holds. Every item beyond the normal limits must pass
`usage.may_spend_one_off`: it uses only the month's unused budget under
`monthly_spend_cap_usd` (and the media area's monthly limit, if you set one) and
never passes it. Each extra item is held to an assumed cost before its real cost is
known (voice $0.02, photo $0.05, round video $0.50, special $1.00); the real cost is
recorded as usual when a cloud backup makes it. With no monthly cap there is no
budget to run out, so the multiplier alone limits it. Gaps are not raised.

Dom is told in that day's turn note. `/studio` lists today's and the coming event
days, and Settings → What Dom may do → Event days lists them with a Cancel button
(the limits go back to normal at once). The API is `GET /api/studio/event-days` and
`POST /api/studio/event-days/cancel` with `{"id": ...}`.

The `[studio.timeouts]` keys are `health` (10 s), `voice` (65 s),
`video_notes` (185 s), `special` (425 s), `images` (125 s), and
`portrait` (10 s). Run `/studio` in the owner DM to see status and counts.

## A scene for every video note

A video note used to animate the outfit's wardrobe portrait, so even the
background never changed. With `[studio] video_scenes = true` (the default) each
round video starts from a fresh still of Dom in a scene that fits the moment. Dom
writes the scene in the note's `scene` field (up to 200 characters); without one
the still is made from what Dom says. The image model makes the still with the
outfit's portrait as the identity reference (the local studio's image worker, else
a cloud image backup that takes a reference), Dom looks at it before it is
animated when `look_owner_dm`, `look_friend_dm` or `look_group` is on for that
chat, and it is animated in place of the portrait. If the still can't be made, or
the studio is older than 0.8.4 and cannot take one, the note uses the portrait
as before.

The same setting has Dom look at the video note again once it is finished: one
call on the chat model with that still and frames from the middle and near the end
of the clip (this needs ffmpeg), asking only whether it is clearly broken
(garbled, no person, the wrong person). A broken one is made once more from the
outfit's portrait. If that is broken too it isn't sent, and his words go as a
voice note where they would after a failed video.

A round video note is a talking head, so the still has to give the animator a
face to move. Every still's prompt, a retake after the look included, ends with
"Facing the camera, face clearly visible, nothing covering it." (the scene is
shortened to keep the whole prompt within 300 characters), which rules out a
mirror selfie with the phone over the face. The local studio's FlashHead worker
then crops each still to the face with head and shoulders around it (2.5 times
the face's width) before animating, so the mouth and eyes fill enough of the
frame to move while the scene still shows behind Dom. A still with no face uses
the outfit's portrait instead. A still with several faces (the crop could land
on someone else) is animated whole; small faces far in the background do not
count. Special notes use their own worker and are not cropped.

The face detector (YuNet) ships with the worker and has no stand-in. The worker
checks it on a test picture as it starts, and does not start if the check fails.
It also looks for a face in a few frames after the first 1.3 seconds, and again
over the finished clip: when the picture had a face and most of those frames have
none, the note fails and no clip is sent. The studio's health reply names the
last failure of each kind under `problems`: `face-check-failed`,
`no-face-in-clip`, `no-face-in-any-clip` (a second in a row) or `worker-failed`.
It stays until that kind next works. A failed render is also forgotten after a
day, but a worker that can't start stays listed until it starts. The nightly
self-test only notes one bad clip, and counts the rest as broken. The studio's
log gives the kind of error and the line it came from (`where=`), never its text.

**What it costs.** The still is made inside the video note's reservation, so one
note can never be refused for lack of a photo allowance, and a refused note makes
no still. It counts as one more item toward the studio-wide `daily` total (the
note counts twice there). It leaves the chat's photo allowance intact. Dom holds
both slots during generation so a second chat cannot claim either one. If you
exempt local renders from the daily limit, a cloud backup still needs room
under that limit. A local
still costs nothing. A cloud image backup records its cost as `studio_image`
usage and obeys the spend cap, so a cloud-only video note costs the image plus
the avatar video (and the voice): if the video then fails, the still's cost is
already spent. Each look is one call on the chat model, and a cloud redo of a
broken clip is one more video at the same price. The still is kept beside the
video in the home's `media/` folder as `<message id>-still.png` (kept and cleaned
up with the video, counted with it against `keep_cap_mb`) and shown in the
library.

**Provenance.** Each kept item records where it came from: the local studio or a cloud backup (provider host and
model id), the outfit and preset, generation time, duration, whether the look before sending redid it (and which try
was sent), its voice and still, and the usage-row ids of its paid calls. The Media page (Library → Media) shows it in
an item's details, and `GET /api/media/files` returns it as `made`. Cost is read from those rows each time, so it is
`local, free` for the studio, and `cost pending` until a late-reported cost lands. A cost the provider settled at $0 (a failed video job bills nothing) is final, not pending; a redo shows its own cost, or `local, free` when the studio made it. A studio worker can name its model
for this with `model = "…"` under `[workers.<name>]`; the studio then lists it in its health reply, and local usage
rows and the library show it instead of `local-studio`.

The studio service takes the still as an optional `still` field (base64 PNG, at
most 3 MiB) on `POST /v1/video_note` and reports `"video_still": true` on
`/v1/health`.

## Reference photos of known places

A place Dom knows (a note under `memory/places/`) may have one reference photo, added by the owner on the dashboard's
World page. It is saved as `media/places/<slug>.jpg` (a JPEG of at most 1024 px, decoded and written again, so a phone's
location data is dropped, in a private folder and moved into place atomically, like kept media) and is not counted
against `keep_cap_mb`.

When Dom's photo, or the still of a video note, is made by a cloud image backup that takes a reference
(`supports_reference`) and Dom names an offered place by its key (`image_place` on a photo, `video_note.place` on a video
note) that has a photo, the photo goes as a second reference, with a line telling the model to keep how that place
looks. It is never chosen from the scene's words: no key, no photo. A chat only sees a place's key, and so only gets its
photo, when it has a line in the place's note (the owner's DM always does). The local studio's image
worker takes one reference, the outfit's portrait, so local photos are not changed.

## Preset outfits

Add an inline list of your server's wardrobe IDs to a preset's front matter,
for example `outfits: [casual, formal]`. The first ID is the default for that
preset. Presets without a list use `[studio] default_outfit` if configured.
With `profile_photo_follows_preset` on, Dom uses the default portrait of the
Everywhere preset. Telegram photo updates are attempted at most once per `profile_photo_every_days`
(1, 7, 14 or 30 days, default 14). A refused update is tried again after an hour.

## Model licences

The generation models have separate terms from Dom's source code. Review the
terms for the checkpoints and the voice and portrait references you install.

- [Higgs Audio v3 TTS](https://github.com/boson-ai/higgs-audio) uses the Boson
  Higgs Audio v3 Research and Non-Commercial License for its weights.
- [FLUX.2 Klein 4B](https://github.com/black-forest-labs/flux2) uses Apache 2.0.
- [SoulX-FlashHead](https://github.com/Soul-AILab/SoulX-FlashHead) uses Apache 2.0
  for its repository. Check the terms of the Lite model's upstream dependencies.
- [LTX-2.3](https://huggingface.co/Lightricks/LTX-2.3) uses the LTX-2 Community
  License.

## Optional cloud fallbacks

Configure only the providers you want to use when the local Studio cannot
complete a request. Put the key value in the instance's `.env`. Keep the
corresponding media switches on. A backup can also serve on its own, with no
local studio configured.

```toml
[[studio.voice_fallbacks]]
provider = "openrouter_tts"
model = "google/gemini-3.8-flash-lite-tts"
api_key_env = "OPENROUTER_MEDIA_API_KEY"

[[studio.image_fallbacks]]
provider = "openrouter_image"
model = "google/gemini-2.5-flash-image"
api_key_env = "OPENROUTER_MEDIA_API_KEY"
```

OpenRouter speech usage is recorded immediately. A background check updates the
same row when the provider reports the cost. Seedream 5.5 photos request 1K
square output. Cloud photos above 1280 px on either side or 2 MiB are encoded
as JPEG at quality 90 before delivery.
[OpenRouter Image API](https://openrouter.ai/docs/guides/overview/multimodal/image-generation) ·
[Seedream 5.5](https://openrouter.ai/bytedance-seed/seedream-5-5/).

An optional video backup makes round video notes through OpenRouter when the
local studio can't. It must not be zero data retention (OpenRouter keeps each
video for download), so it takes `no_training` or `any`:

```toml
[[studio.video_fallbacks]]
provider = "openrouter_video"
model = "heygen/heygen-avatar-6-turbo"
api_key_env = "OPENROUTER_MEDIA_API_KEY"
data_policy = "no_training"
```

Dom makes the audio through the voice note path, then sends the voice track and
the outfit's approved portrait to the avatar for lip-sync. The supported models
are `heygen/heygen-avatar-6-turbo` and `heygen/heygen-avatar-6`, with 1080p
as their smallest advertised resolution. In the 2026-11-24 live test, Avatar IV
rejected inline WAV with an HTTPS-only error, while Avatar 6 Turbo accepted it.
Replace existing Avatar IV backups in Settings → Models. The cloud job shares
one deadline from speech through encoding. An estimate is reserved before
submission to protect the spend cap. If the deadline fires during that
reservation, Dom releases it. An accepted job keeps its estimate until the
provider reports its final cost.
Dom downloads the clip through OpenRouter's authenticated content URL and
maps Dom's own audio into the Telegram video note. If the avatar fails, eligible
voice-note fallback can reuse that audio. See [provider data handling](../concepts/privacy.md#separate-media-key)
for the required separate media key.

A voice backup takes an optional `voice`, the provider's voice name (`Achird`
when unset), also in Settings → Models. A direct Gemini backup, and OpenRouter's
`google/` speech models, accept only Gemini's prebuilt voices (for example `Kore`,
`Puck`, `Charon`, `Achird`; the 30 names are listed in
[Gemini's docs](https://ai.google.dev/gemini-api/docs/speech-generation#voices)),
and Dom refuses to save another name. Other OpenRouter speech models name their own
voices; Dom checks only the format (a letter, then letters, digits, `-` or `_`),
so a wrong name there fails when the provider answers and the next backup is tried.

```toml
[[studio.voice_fallbacks]]
provider = "openrouter_tts"
model = "google/gemini-3.8-flash-lite-tts"
api_key_env = "OPENROUTER_MEDIA_API_KEY"
voice = "Kore"
```

Voice and video conversion require `ffmpeg` with `libopus`, `libx264` and `aac` on the **bot host**
(Debian's and Raspberry Pi OS's `ffmpeg` package has them). Copy each
approved reference to `DOM_HOME/studio-portraits/<outfit>.png` so the bot can
use it when the local Studio is unreachable. References must be PNG files no
larger than 4 MiB. Direct Gemini (`provider = "gemini_tts"`) requires a direct
Gemini model ID, a separate key variable and `paid = true`. See the
[configuration reference](../reference/configuration.md) and [provider data handling](../concepts/privacy.md).

## Choose where the studio runs

`dom setup <home> studio` (or `dom setup <home> --studio ...`) asks where the media studio (voice notes, round videos and photos)
runs and writes the matching `[studio]` settings, keeping the old file as
`config.toml.bak`. It first says once, as plain text, that zero data retention is
recommended for every cloud model that sees your chats; the dashboard afterwards shows
that as an info glyph, never as a warning.

| Choice | What it writes |
| --- | --- |
| On this machine | `[studio] enabled = true` and `base_url` (default `http://127.0.0.1:8080`), with the token in `.env` as `STUDIO_TOKEN`. |
| On a rented cloud GPU | The same, with the GPU's address and its token, both required. Reach the GPU over Tailscale, as [described above](#where-the-studio-runs). |
| External APIs only | The studio off (`enabled = false`, no address), the voice and photo switches on, and OpenRouter voice and photo backups using `OPENROUTER_MEDIA_API_KEY`. Add that key to `.env`. Video stays off until you choose a backup: no OpenRouter video endpoint offers zero data retention. |

Skip the questions with `dom setup <home> --studio local|cloud|apis --studio-url <address>`. External APIs use no
address, so `--studio-url` is ignored for `apis`. Setup refuses the address of Dom's own dashboard: if your dashboard
already listens on port 8080, run the studio on another port and enter that address.
The token is only ever asked for at a hidden prompt, never as an argument. Backups you
already configured are kept.
