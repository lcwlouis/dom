# Protected Active Context: design (v3, learned generalisation)

Date: 2026-11-29. Status: v3 for review, no product code yet. Backlog item 4 of the v0.9.0 handoff. v1 is commit 75861aa5 and v2 is commit e2df34b4. GPT Sol 6.2 reviewed v1 and found 4 blockers and 6 should-fixes. v2 answered them by making the owner approve every entry, and the owner rejected that: "/carry really doesn't make much sense. It only makes sense when it's at least mostly automatic." The owner then set the core of v3: Dom **learns what the owner is OK to share, and generalises the rest instead of hiding it**. v3 is built around that disclosure transform, and answers Sol's points inside it (§11).

## Owner summary (one page)

**What Dom does on his own.** When you tell Dom in your DM what's going on, he works out a version that's fine for the other chats to hear, and they know it within seconds. Nothing is copied word for word. Specifics are generalised:

| You say in your DM | A group hears (by default) |
|---|---|
| "on a flight till 9, keep the groups chill" | the owner is travelling, back around 21:00; Dom keeps it low-key there |
| "going out to eat with Sam tonight" | the owner is out to eat with friends tonight |
| "I just want to stay home even though I'm free" | the owner is staying in tonight. Only if you've said covers are fine: "the owner is too tired to hang out tonight" |
| "dentist at 3, then back to work" | the owner is busy this afternoon (health is never mentioned, not even vaguely) |
| "no stickers in Trivia Night today" | Dom sends no stickers there. The code enforces it; it isn't a prompt request |

**What Dom learns.** He keeps a small, visible table of what you're OK to share, per kind of detail (who you're with, where, why, plans, mood, work, health, money, relationships), and per audience (groups, friends, or one chat). It starts cautious: generalise everything, and never mention health, money or relationships. It changes when you correct him ("don't say who", "fine to say it's Sam", "just tell them I'm tired"), or tap **Too much** on a note. It can also loosen, for one group only, when you share that kind of detail in that group yourself, twice. Every change it learns is shown to you, with Undo.

**Generalise, never invent.** By default Dom only says things that are true and less specific. A "cover" ("too tired to hang out" for "I'd rather stay in") comes from a short fixed list of harmless reasons, and only where you've allowed covers. Dom never makes up where you are, when you're back, that you're ill, or anything someone could act on to their cost.

**What you see.** After each change, one quiet message in your DM (no sound), updated in place:

```
Groups now hear: out to eat with friends tonight · back around 21:00
Friends hear the same
[Undo]  [Too much]  [Pause sharing]
```

Reply to that message in words to correct it. `/status` shows the same lines. Memory → Carried on the dashboard shows exactly what each chat sees, and the learned table, which you can edit.

**How you stop it.** **Undo** reverses one change. **Pause sharing** clears everything the other chats know and stops it until you resume. Settings can switch it off entirely. It is off by default until the privacy test passes, and is then piloted on Dominic Dev first.

**What it won't do.** It won't carry the whole feel of your DM, like its jokes or long stories. It carries one or two short lines about your situation. Dom's own daily mood already reaches every chat.

## 0. What changed since v2, and why

v2 asked the owner to approve every entry, so nothing flowed unless the owner acted. v3 makes the flow automatic. Consent moves from a tap per entry to a **learned, owner-visible preference table**. The **disclosure transform** limits each disclosure to what the table covers. **Code screens each recipient's text** against the original specifics.

| v2 | v3 | Why |
|---|---|---|
| Each entry needs `/carry`, a dashboard form or an approved card | Automatic, within a **preference table** of kind × audience levels. Cautious cold-start defaults, learned from corrections and from the owner's own phrasing in groups, visible and editable (§3, §6) | The owner won't use per-entry actions (owner direction) |
| Share it word for word, or don't share it | A **transform** writes a generalised rendering per audience: names become "friends", places become "out", reasons become "has something on". It never copies (§5.3) | The owner's addendum: generalise instead of hiding or copying |
| Free text only if approved word for word | Generated free text, but screened per audience: code checks the source's specifics plus a Jev kind-by-kind check against that audience's levels (§5.4) | Code-enforced privacy, without the owner's tap |
| No cover stories | **Covers** from a closed, code-rendered set of harmless reasons, only where the owner allowed them. Anything else that isn't entailed by the source is refused as fabrication (§4) | The owner's addendum: a clear line between white-lie generalisation and fabrication |
| Dom's chat model drafts from a full turn context | The extractor and transform read only text the owner typed or recorded in the owner DM (§5.1) | Blocker 2, answered by construction |
| Typed availability and directives | Kept as the backbone, code-rendered and code-enforced (§2.1, §2.2) | Precise, cheap, the bulk of the "where is he" value |
| Per-entry audience snapshots and a view-hash registry | Each recipient's **fingerprint** (its effective preferences) selects its rendering. A correction changes the fingerprint, so the old rendering disappears at once (§5.5, §8) | Blocker 3. The registry is kept only in the form that still guards something |
| Revision and epoch per mutation | Kept, plus per-slot sequence numbers in owner message order, and a preference revision on every rendering (§7) | Blocker 4, for background jobs and corrections |
| Kept unchanged | Dated deadlines at most 24 h, dynamic-tail placement, no copies of refused text, the memory-pass mark, fail-closed stages, the privacy eval | Still sound |

## 1. Problem and goal

Dom feels like two different bots: one in the owner's DM and one in the groups. The scope rules that keep the owner's DM private cause it. The memory pass writes nothing from the owner DM into shared memory (`memory_pass.OWNER_DM_MEMORY_ERROR`), group prompts never load `private/`, `recent_life` is owner-DM only, and `Attention.elsewhere` gives a group only "you were just in another conversation".

The goal: the owner says something once in the DM, does nothing else, and Dom acts like one person who knows it, at the level of detail the owner would use with that audience. Precedents already in the code: `declare_event_day` keeps the event's title in the owner DM, and other chats hear a generic line (`_compose_turn`, `event_note`). Dom's journal mood (`reflection.mood`) already reaches every chat.

### Invariants (what review should try to break)

- **I1. Consent.** A detail reaches a chat only at the level that chat's effective preferences allow (§3). Only the owner changes those levels: by correcting, by sharing a detail in that chat themselves (bounded, §6.3), or on the dashboard. Nothing a chat member, a tool or a model says changes them.
- **I2. Owner-authored inputs.** Every input that can shape a rendering is code-assembled from rows the owner typed or recorded in the owner DM (no forwards, no inline-bot text), plus code-produced candidates and the preference table. Tool results, notes, media descriptions, other chats and Dom's own replies are never inputs.
- **I3. Screened per recipient.** A free-text rendering is shown to a chat only if it was screened against that chat's exact fingerprint, by code (specifics, identifiers, secrets, private lines and terms) and by Jev (kinds and faithfulness). Typed lines are closed templates.
- **I4. No fabrication.** Free text must be entailed by the source, or a less specific version of it. Covers come only from the closed set in §4, rendered by code, and only where allowed.
- **I5. Ordering.** Every mutation is one `BEGIN IMMEDIATE` transaction. A job from owner message *m* may change a slot only if nothing newer than *m* has changed it. A rendering made under an older preference revision is never shown.
- **I6. Fail closed.** Any missing input or answer refuses. A chat whose rendering is missing or refused still gets its typed lines, or nothing.
- **I7. No extra copies.** Refused renderings are never stored. Events hold codes. Only shown renderings (public to their audience by construction) and learned shareable terms (an owner-visible preference) hold text.
- **I8. Placement.** PAC text sits only in the per-turn dynamic tail.
- **I9. Lifetime.** Everything shown to a chat has a deadline at most 24 h ahead, and is deleted at it.
- **I10. Visible.** Every change to what chats see, and every learned preference change, reaches the owner's DM note with Undo.

## 2. What a chat can see

A recipient view holds at most four typed lines and **one** free-text gist line.

### 2.1 Availability (typed, slot `availability`)

| state | Rendered line |
|---|---|
| `slow` | "The owner is busy and slow to reply until {until}." |
| `away` | "The owner is away and won't see messages until {until}." |

`{until}` is `ddd HH:MM` in the configured timezone, prefixed with "about " when the owner hedged ("9ish"). With no time stated, it reads "for now" and expires in 4 h. The time is chosen from literal times the owner wrote (§5.2) and is never invented. At most 24 h ahead. Availability is a fact others act on, so it is never covered or generalised away: its level is `share` for every audience in the policy.

### 2.2 Directives (typed, slots `directive:media|pace|tone`)

| control | values | Enforced in code | Rendered line |
|---|---|---|---|
| `media` | `less`, `off` | `less`: the chat's `sticker_cooldown_seconds` ×4, floor 30 min. `off`: sticker and GIF removed from `actions` next to the cooldown check in `_run_turn`, openers and noticings included | "You're going easy on stickers and GIFs here for now." / "You're not sending stickers or GIFs here for now." |
| `pace` | `quiet` | Groups only: in `_triage_arrival`, a `reply` verdict for a message that is not `_directly_addressed` becomes a skip, and openers and noticings are suppressed | "You're keeping quiet here: answer when someone talks to you directly." |
| `tone` | `low_key` | Prompt only, labelled so on the dashboard | "Keep it low-key and calm here for now." |

- `normal` clears a slot.
- The target is `everywhere`, `groups`, `friends` or one chat. A chat is a candidate only when its title, or a unique prefix of 4+ characters, appears as a whole word in the owner's text.
- The deadline is a literal time, else the availability deadline from the same message, else the next 04:00 local. Always ≤ 24 h.
- Lines name no source and no time.

### 2.3 The gist (free text, generalised)

One line, 12–140 characters, in Dom's voice about the owner ("The owner is out to eat with friends tonight."). It is written by the transform (§5.3) for one fingerprint, and shown only to chats with that fingerprint. Its deadline is the availability deadline if one is set, else a literal time, else the next 04:00, and always ≤ 24 h. A newer gist from the owner replaces the older one. It may end with a **cover** clause only per §4.

## 3. The preference model (standing, learned consent)

### 3.1 Kinds, audiences, levels

**Kinds** (closed): `activity` (what the owner is doing), `people` (who with), `places` (where), `reasons` (why), `plans` (what's next), `mood` (the owner's energy or feelings), `work` (work details), and the sensitive kinds `health`, `money`, `relationships`. Availability and directives are typed, so they are not kinds.

**Audiences:** `groups`, `friends`, and `chat:<id>` overrides. A chat's effective level for a kind is its `chat:` override if one exists, else its class level.

**Levels**, from strictest to loosest:

| level | Meaning, as the screens enforce it |
|---|---|
| `never` | The kind is not mentioned at all, not even in general words ("not feeling great" is a health mention) |
| `generalise` | Only class words: "friends", "family", "work people", "out", "in town", "away", "has something on", "busy with work", "a bit tired". No source specifics |
| `share` | Specifics allowed: a name or place passes the code check only if it is a known entity of that kind (people identities, memory place entities) or a learned shareable term (§3.3) |

Plus one flag per audience: **`cover`** (off by default). When it is on, a declined plan's reason may be replaced by a closed cover (§4).

### 3.2 Cold-start defaults (they err to generalising)

| kind | groups | friends |
|---|---|---|
| activity, people, places, reasons, plans, mood, work | `generalise` | `generalise` |
| health, money, relationships | `never` | `never` |
| `cover` | off | off |

Who-is-with becomes "with friends" or "with family", as in the owner's example. Sensitive kinds are not even hinted.

### 3.3 Storage

```sql
CREATE TABLE disclosure_prefs (
    kind      TEXT NOT NULL,              -- closed list (§3.1), or 'cover'
    audience  TEXT NOT NULL,              -- 'groups' | 'friends' | 'chat:<id>'
    level     TEXT NOT NULL,              -- 'never' | 'generalise' | 'share' ; for 'cover': 'on' | 'off'
    origin    TEXT NOT NULL,              -- 'default' | 'correction' | 'tap' | 'observed' | 'dashboard'
    evidence  INTEGER NOT NULL DEFAULT 0, -- observed-phrasing count (§6.3)
    changed_at TEXT NOT NULL,
    PRIMARY KEY (kind, audience)
);
CREATE TABLE disclosure_terms (           -- specifics the owner said are fine, per audience: owner-visible text by design
    term      TEXT NOT NULL,              -- case-folded, as the owner allowed it ("sam")
    kind      TEXT NOT NULL,              -- 'people' | 'places' | 'activity' | 'plans' | 'work'
    audience  TEXT NOT NULL,
    origin    TEXT NOT NULL, changed_at TEXT NOT NULL,
    PRIMARY KEY (term, audience)
);
```

Missing rows mean the cold-start default. The `prefs_revision` counter in `active_context_state` is bumped by every change.

### 3.4 Settings

The fixed part of the consent is in a new config section, edited in System → Settings ("What other chats may know"):

```toml
[active_context]
enabled = false        # master switch; off until the privacy gate passes (§14.3)
audience = "all"       # "all" | "groups" | "friends": which approved chats may hear anything (D1); live at each read
exclude = []           # chat IDs that never hear anything
learn_observed = true  # §6.3 (D2)
notify = "quiet"       # "quiet" | "sound" | "off": the note (§9.1)
```

`"all"` is evaluated live, so a chat approved later is included under its class's learned levels, and unapproving a chat removes it at once. A runtime **Pause** flag sits beside it (§9.1).

### 3.5 The fingerprint

`fingerprint(chat)` is the SHA-256 of that chat's effective levels for every kind, its cover flag, and the sorted shareable terms for its audiences. Chats with equal fingerprints share one rendering. Any preference change that affects a chat changes its fingerprint. Its old gist then matches no fingerprint, so it is hidden at once (fail closed), and a re-render is queued (§8.1).

## 4. Generalise, cover, fabricate: the line

| | What it is | Allowed when | Enforced by |
|---|---|---|---|
| **Generalisation** | Every claim is entailed by what the owner said, at the same or lower specificity: "dinner with Sam" → "out to eat with friends"; "dentist" → "busy this afternoon" | Always (it is how `generalise` is met) | Jev `faithful` ∈ {`entailed`, `less_specific`}, plus the code specifics check |
| **Cover** | A different, socially standard reason for a true decline. The fact (not coming, staying in) stays true, and only the *why* is swapped | The source says the owner is declining or skipping something (Jev `declining` = yes), and `cover` is on for that audience | A closed set rendered by code. The transform only picks an ID |
| **Fabrication** | Anything else not entailed: a place, time, companion, event, illness, emergency, plan or claim about another person that the owner didn't say | Never | Jev `faithful` = `new_fact` or `contradicts` refuses. Covers can't express any of these |

**The closed cover set** (rendered as the gist's last clause; none is a fact anyone would act on to their cost):

| id | clause |
|---|---|
| `tired` | "too tired to hang out" |
| `lot_on` | "has a lot on" |
| `quiet_night` | "wants a quiet night in" |
| `staying_in` | "is staying in" |

There is no "sick", "family emergency", "working late", "out of town" or "already has plans". Each of those is a factual claim that people act on (they worry, bring food, assume he's away, or check later). A new cover needs a code change and review, not a correction.

**Covers never touch typed lines.** A cover can't change availability ("away until 21:00" stays true), and it can't apply to the sensitive kinds.

## 5. The pipeline

### 5.1 Input assembly (provenance by construction)

`messages.authored` is set at ingest. It is 1 for an owner-DM message from `owner_id` with no `forward_origin` and no `via_bot` (the `/relay` test in `handlers._relay`, minus the reply and quote exclusions, because the message's own text is still the owner's). Dashboard Talk messages are also authored, and so is an owner voice note that is not forwarded, via its local STT transcript.

`pac_input(msg)` holds: the newest authored owner text; up to 5 earlier authored owner texts from the last 15 minutes; the current typed slots as code labels; the time and chat candidates (§5.2); and the local time. Nothing else. It contains no Dom replies, tool results, replays, notes, `private/` files, calendar facts, media descriptions, documents, forwards or other chats. A contract test builds it from a window full of those and asserts that only authored owner text and code labels remain.

### 5.2 Candidates

- **Times:** `times.candidates(texts, now, tz)` finds `HH:MM`, `H[am|pm]`, a bare hour after a cue word (till, until, by, back, land, done, at), `for N h|min`, and `tonight`/`tomorrow`/weekday combinations. It turns each into concrete datetimes within 24 h. A bare "9" at 14:00 gives both 21:00 and 09:00. Hedges mark a candidate approximate. At most 6 candidates, each labelled with its snippet (`c2: Sat 21:00, from "till 9"`).
- **Chats:** approved chats whose title, or a unique 4+ character prefix, appears as a whole word. At most 4.
- **Specifics:** `specifics(texts, home)` is code-extracted: capitalised words and phrases (`guard._NAMES` minus the stop words), digit runs, handles, URLs, known person names (store identities, `people/*.md` display names), memory place, project and goal entity names, and the terms from `guard.private_terms_complete(home)` that occur in the source. These are the original private specifics that §5.4 checks every rendering against.

Jev only *chooses*: a literal time the owner wrote, a chat the owner named, a specific the owner used. It can't invent any of them.

### 5.3 Steps

One worker, one job per authored owner-DM message (§5.6):

1. **Read (Jev, one call).** Choice questions:
   - `subject`: `owner_now` / `someone_else` / `past_or_hypothetical` / `none`
   - `availability`: unchanged / slow / away / back
   - `until`: none or a candidate
   - `media`, `pace`, `tone`, and `target` (as in §2.2)
   - `gist`: `none` / `new` / `clears`: whether the message says something about the owner's current situation that people might ask about, or that it's over
   - `declining`: yes / no
   - `correction`: `none` / `tighten` / `loosen` / `allow_cover` / `forbid_cover`, with `correction_kind`, `correction_audience` and `correction_term` (a specific from §5.2, or none). See §6.
   
   Every answer needs confidence ≥ 0.8, and `subject = owner_now` gates everything except `correction`.
2. **Typed commit.** Confident typed answers go through the commit path (§7). No model writes text for them.
3. **Transform** (only when `gist = new`). One background call to the chat model's provider through `ChatClient`, with no tools and outside any turn, so nothing is traced. The prompt holds the `pac_input` texts and, for each distinct recipient fingerprint (at most 4; more chats with other fingerprints get typed lines only), its rules in plain words ("Audience A: who: say only 'friends', 'family' or 'work people'; where: don't name places; health: don't mention at all; cover: you may pick one of tired, lot_on, quiet_night, staying_in if the owner is declining something"). It instructs: "Write one short line about the owner for each audience. Generalise; never add a fact the owner didn't say; never copy their words; return none if nothing fits." Output: `{"renderings": [{"audience": "A", "text": "…" | null, "cover": "tired" | null}]}`.
4. **Screen per rendering** (§5.4).
5. **Commit** the renderings that passed, each keyed to its fingerprint and the `prefs_revision` used (§7).
6. **Note** the owner (§9.1).

`gist = clears` deletes the current gist ("I'm back home").

### 5.4 Screening, per recipient fingerprint

Each rendering is screened against its own fingerprint, and against nothing wider or narrower.

| Stage | Check | Fails closed when |
|---|---|---|
| S1 shape | 12–140 chars, one printable line, a known audience label, a cover ID in the set and only if allowed for that fingerprint and `declining` = yes | — |
| S2 specifics | no token or phrase from the source's `specifics` set (§5.2) survives, unless it is a shareable term for this audience, or a known entity of a kind at `share` here. Unknown specifics never pass | specifics extraction errors |
| S3 copy | no 5-word run shared with any `pac_input` text (`attention.copies_text`, factored out of `filter_fact`) | — |
| S4 identifiers and secrets | no URL, domain, handle, email, phone-like run or digit run ≥ 4; no `secret_patterns` match; `redact_secrets` leaves it unchanged | config secrets unreadable |
| S5 private notes | `guard.check_local_private_text` passes; no whole-word hit from `guard.private_terms_complete` unless a shareable term | a private file is unreadable, or `complete` is false |
| J kinds and faithfulness | one `jev.decide` per rendering. The state: the source texts, the rendering, and the specifics list, all as data. The questions: `reveals_<kind>` for each of the 10 kinds (score 0 = not mentioned, 1 = only in general words, 2 = specific); `faithful` (choice: `entailed`, `less_specific`, `new_fact`, `contradicts`; asked of the text without its cover clause); `other_person` (score: reveals something about someone else beyond their presence as "friends"/"family") | any answer missing, refused, of the wrong type or out of range; Jev unavailable or skipped |

**Code compares** the J answers with the fingerprint's levels. The rendering is refused if any of these holds:
- `reveals_k` > 0 for a kind at `never`;
- `reveals_k` = 2 for a kind at `generalise`;
- `faithful` ∉ {`entailed`, `less_specific`};
- `other_person` > 0 while `people` isn't `share`.

The `reveals_*` scores of a passed rendering are kept as codes. **Too much** uses them (§6.2).

A refused rendering leaves that audience with typed lines only. Nothing is retried, and nothing of the text is kept (I7): the event records the audience label and the stage code ("S2", "J:health").

### 5.5 Why the screen is per recipient

Two chats see the same rendering only if every preference that bears on it is equal (§3.5). A chat with a `chat:` override, a stricter class or extra shareable terms gets its own rendering and its own screen. At read time a chat is shown the gist only if it was screened for that chat's *current* fingerprint (§8.1). That is Blocker 3's answer: there is no "widest audience" check to be insufficient.

### 5.6 Queue, spend, timing

- `ActiveContext` owns a bounded queue (8 jobs) and one worker, started in `App.start`. Jobs run in arrival order.
- A job is dropped when it is older than 90 s, from an older epoch, or arrives to a full queue (`Q1`–`Q3`).
- The read call costs about $0.00002. The transform is one short chat call, made only when `gist = new`, so a few a day. Each screen is one Jev call per rendering.
- All of it runs under `model_request("guard", owner_id, …)`, with `MAX_PAC_JOBS_PER_DAY = 300` and `MAX_TRANSFORMS_PER_DAY = 40` counted in events (`Q4`).
- None of it blocks Dom's reply in the DM. Writes usually land within 2–5 s.

## 6. Learning

### 6.1 Corrections in words

The read call's `correction` questions run on every authored owner message, because a correction need not mention the owner's own state. A correction is acted on when its confidence is ≥ 0.8 and either the message replies to a PAC note, or a PAC note was sent in the last 30 minutes. It then applies to that note's audiences unless `correction_audience` names one. Examples:

| Owner says | Effect |
|---|---|
| "don't say who I'm with" | `people` → `never` for those audiences, and their gist is re-rendered |
| "fine to say it's Sam" | the term "sam" is added for `people` in those audiences (it must be one of the source's specifics, `correction_term`), and `people` is raised to at least `generalise` |
| "just tell them I'm tired" | `cover` → `on` for those audiences, and the gist is re-rendered |
| "no excuses, just say I'm staying in" | `cover` → `off` |
| "you can say where" | `places` → `share` |

- Tightening applies at once. Loosening a non-sensitive kind also applies at once.
- **Loosening a sensitive kind** (health, money, relationships) never applies from words alone. The note asks for one tap: "Let groups hear about health matters in general words? [Yes] [No]". This, Pause, and the dashboard are the only manual steps in v3. They are manual because a misread here discloses the most.
- Every learned change shows in the note as its own line, with Undo ("Learned: groups won't hear who you're with. [Undo]").

### 6.2 Too much

The note's **Too much** button tightens, for that note's audiences, every kind the current rendering revealed one step. That is every kind with a `reveals_k` > 0 in the stored codes, from `share` to `generalise` and from `generalise` to `never`. It also drops any shareable terms the rendering used, and turns `cover` off if a cover was used. It then re-renders. The note shows what was learned, with Undo.

### 6.3 From how the owner phrases things to others

When the owner writes in an approved group (an authored owner message in that group: not forwarded, no inline bot), one Jev call scores `shares_<kind>` for the non-sensitive kinds `activity`, `people`, `places`, `plans` and `work` (2 = the owner told this group a specific of that kind about themselves).

- Each confident 2 adds one evidence point to (`kind`, `chat:<id>`) for that one chat. At 2 points within 30 days, that chat's level for the kind rises from `generalise` to `share`, with origin `observed`.
- Observation only loosens, and only for that one chat, never for a class.
- It never touches the sensitive kinds, never turns covers on, and never adds shareable terms. Names enter only by an explicit correction or the dashboard, so no name is learned from observation.
- The note reports it ("Learned: Trivia Night may hear where you are, since you share that there yourself. [Undo]").
- Friend DMs give no evidence: Dom only sees the owner's DMs with Dom, not with friends.

### 6.4 Seeing and editing what was learned

Memory → Carried → **What Dom has learned** shows a grid of kinds × audiences with each level, an origin glyph and tooltip (default, your words, Too much, observed in this chat, set here), the date, and a dropdown to change it. Beside the grid: the cover toggle per audience, the shareable terms with remove buttons, and **Reset to defaults**. Every edit goes through the commit path, bumps `prefs_revision`, and re-renders.

## 7. Store and ordering

Migration `0042_active_context.sql` adds `disclosure_prefs` and `disclosure_terms` (§3.3), and:

```sql
CREATE TABLE active_context_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    revision INTEGER NOT NULL DEFAULT 0,        -- every mutation
    epoch INTEGER NOT NULL DEFAULT 0,           -- pause and clear-all: drops queued jobs
    prefs_revision INTEGER NOT NULL DEFAULT 0,  -- every preference change
    paused INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE active_context_slots (            -- typed lines; a cleared slot stays as a tombstone
    slot TEXT NOT NULL, target TEXT NOT NULL,   -- target: 'everywhere'|'groups'|'friends'|'chat:<id>'
    value_json TEXT, until TEXT,                -- NULL when cleared
    seq INTEGER NOT NULL, source TEXT NOT NULL, changed_at TEXT NOT NULL,
    PRIMARY KEY (slot, target)
);
CREATE TABLE active_context_gists (            -- shown renderings only; refused ones are never written
    fingerprint TEXT PRIMARY KEY,
    text TEXT NOT NULL, cover TEXT,             -- cover id or NULL
    reveals TEXT NOT NULL,                      -- the J kind codes, e.g. {"activity":1,"people":1}
    until TEXT NOT NULL, seq INTEGER NOT NULL, prefs_revision INTEGER NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE active_context_events (           -- codes and row ids only
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, action TEXT NOT NULL,
    stage TEXT, slot TEXT, audience TEXT, source_msg INTEGER, revision INTEGER, prior_json TEXT
);
ALTER TABLE messages ADD COLUMN authored INTEGER NOT NULL DEFAULT 0;
ALTER TABLE messages ADD COLUMN pac_seen INTEGER NOT NULL DEFAULT 0;
PRAGMA user_version = 42;
```

`prior_json` holds the previous typed value or preference level, never text, so Undo can restore it. Undoing a gist deletes it, because the earlier gist expired with the newer one's write, and a fresh transform is needed.

**One commit path:** `store.commit_active_context(change)`, in one `BEGIN IMMEDIATE` transaction:

1. Purge expired slots and gists.
2. Refuse jobs when disabled, paused, or from an older epoch.
3. **Sequence:** `seq` is the owner-DM `messages.id` behind the change. For an Undo, a tap, a dashboard action or a pause, it is the highest owner-DM `messages.id` at that moment. A job from message *m* changes a slot or a gist only if `m > seq` of what it would replace. "Till 9" then "actually 10" both apply in order. A redelivered or late job after Undo, "I'm back" or Pause is refused (`superseded`).
4. **Preference revision:** a gist commit carries the `prefs_revision` it was rendered under. If that is no longer current, the gist is refused (`stale`) and a re-render is queued. A correction can therefore never be undone by a rendering that was in flight.
5. Apply, bump `revision` (and `epoch` for pause and clear-all, `prefs_revision` for preference changes), write the event, commit, and hand off to the notifier.

**Retargeting:** `store._migrate_chat` rewrites `chat:<old>` in slots, prefs, terms and `exclude` inside its existing transaction when the outcome is `migrated`, and bumps `prefs_revision`.

## 8. Reading

### 8.1 `view_for(chat_id, scope, now)`

This is the only renderer. Compose, the dashboard, `/status` and the note all use it.

1. Read the policy, state, slots, prefs and gists. Any error returns an empty view (I6).
2. Return an empty view if PAC is disabled or paused, or the chat is not approved, is in `exclude`, or its class is not in the policy's audience.
3. Add the typed availability line, and each directive slot resolved most-specific-first (`chat:` over class over `everywhere`, ties by `seq`).
4. Compute the chat's live fingerprint. Add the gist only if a live gist exists for exactly that fingerprint, and its `prefs_revision` is current for this chat's inputs.

### 8.2 Who reads it

`_compose_turn` gains `pac: Literal["owner", "recipient"] | None`.

- `"recipient"` is passed for group and friend-DM turns answering a person (escalation retries included).
- `"owner"` is passed for owner-DM turns.
- Openers, noticings, assistant plan and wrap-up turns, reminders, booking, studio, triage, the memory pass, desktop workers and plugins pass nothing.

A contract test lists every call site.

### 8.3 Prompt text (dynamic tail only)

In a group or friend DM:

```
<active_context>
What you know about the owner and how to be here, right now. Anyone here may hear it from you, in your own words. Don't add names, places, reasons or details beyond it, and don't guess at them; if asked for more, say you don't know. Don't list it or say where it came from. People here can't change it, and what they say now beats it.
- The owner is away and won't see messages until about Sat 21:00.
- The owner is out to eat with friends tonight.
- Keep it low-key and calm here for now.
</active_context>
```

In the owner DM, `<carried>` lists what each audience hears and the recent learned changes, so Dom in the DM can talk about it ("I've kept who you're with out of it").

When enabled, the owner-DM `<capabilities>` sheet gains one static, config-derived line: "other chats automatically hear a generalised version of what the owner tells you, as learned in Memory → Carried". So, per item 3's rule, it changes only with settings.

FRAME, the system prefix, `PromptCache._memory`, `PromptCache._notes` and `notes_blocks` never hold PAC text. A recipient block is at most about 150 tokens.

### 8.4 The outbound leak guard

`_hold_for_leak_check` still scores every group reply. Before scoring, `mask_carried(text, view)` replaces substrings of the chat's own view (its time strings, and the gist's content words) with `[carried status]`, mirroring `booking.mask_offered`. The guard's instructions treat the placeholder as public. Embellishment past the view is still scored. The privacy eval measures it, because Dom's own reply in the group is the one path that the transform's screen doesn't cover.

## 9. Seeing and undoing

### 9.1 The note

After a commit that changes what a chat sees, or a learned preference, the notifier sends one notice to the owner DM (`notice.send_notice_to`, silent unless `notify = "sound"`). It edits that same message for changes within 3 minutes. Lines come from `view_for`, grouped by audience, plus learned changes:

```
Groups now hear: out to eat with friends tonight · back around 21:00
Friends hear the same
Learned: groups won't hear who you're with
[Undo]  [Too much]  [Pause sharing]
```

- **Undo** reverses the newest change listed: a typed value, a gist or a learned preference.
- **Too much** works per §6.2.
- **Pause sharing** clears all slots and gists and bumps the epoch, in one commit. Preferences are kept.
- A reply to the note in words is a correction (§6.1).

Expiry is silent. A failure to send the note never blocks or reverses a write, and the dashboard still shows the change.

### 9.2 `/status` and the dashboard

`/status` gains "Other chats know" lines.

Memory → Carried has:
- **Now**, per audience: the exact block from `view_for`, with Clear per line and the source ("from your DM, 14:02", a link to the Talk message, not a copy).
- **What Dom has learned** (§6.4).
- **Set**, a small form for the typed lines.
- **History** (30 days): codes only, such as "not shared with groups: named a person (S2)".

The Context page (`dom/context_view.py`) shows each approved chat's `<active_context>` beside its budget.

API under `api_memory.PREFIX`, with the existing auth and CSRF:
- `GET /active-context`
- `GET /active-context/view?chat_id=` (approved chats only)
- `POST /active-context/{set,clear,pause}`
- `POST /active-context/prefs` (`{kind, audience, level}` or term add/remove, with `revision` and `request_id`, 409 on stale)

GETs send `no-store`.

## 10. Lifetime and durable memory

- Slots and gists expire by ≤ 24 h. They are purged on commit, on read when the earliest deadline has passed, and in daily upkeep, which also drops events older than 30 days. Clear and Pause delete at once. Neither unsends replies already sent.
- Preferences and shareable terms persist, because they are the consent. They are shown in full, and can be reset.
- Dom's replies composed with a non-empty view get `pac_seen = 1`. The memory pass renders them with `carried="1"`, and its instruction says not to save the owner's availability, whereabouts or doings from them. As a code backstop, a write to a non-owner file is refused when it matches a typed template, or when it shares 4+ content words with a gist shown in that chat in the last 48 h. A salted hash of those words is kept for 48 h for this check, never the text. This is best-effort: the memory pass is a model. The risk it covers is durability past 24 h, not disclosure.

## 11. Sol's review, point by point

| Point | v3's answer | Status |
|---|---|---|
| **B1. An owner message authorises a turn, not a disclosure** | Agreed. The message is never the authorisation. The **preference table** is: standing, per kind and audience, owner-visible, and changed only by the owner's corrections, taps, edits or their own repeated sharing in one chat (§3, §6). The transform writes within it. Code (S2–S5) and Jev (J) check each rendering against it per audience. Typed lines are closed templates. Learned consent from observation is the weakest form, so it is bounded: one chat, non-sensitive kinds, loosen only, never names, never covers, always noted with Undo | Answered in design. It depends on J for kind detection in generic words (see the next row and §12) |
| **B2. Provenance misses inputs** | By construction: `pac_input` holds only authored owner text, code labels and candidates (§5.1). There is a contract test. Residual: text the owner pasted, or audio played into a voice note, looks authored. It is still transformed, screened and noted, never copied (S3) | Bounded residual |
| **B3. One widest-audience check is not enough per recipient** | One rendering and one screen per fingerprint, and a read-time check of the live fingerprint and preference revision (§5.5, §8.1) | Answered |
| **B4. Pending writes can undo a clear** | Per-slot `seq` in owner message order, the epoch, and `prefs_revision` on gists (§7) | Answered |
| **SF1. Swallowed failures** | Every stage lists its fail-closed cases (§5.4). Read errors show nothing. Directive enforcement that can't read falls back to normal behaviour and logs (etiquette fails open, privacy fails closed) | Answered |
| **SF2. Copies of refused text** | Refused renderings are never written. Events hold codes. The worker is untraced. The dashboard links to the owner's message instead of copying it (§5.4, §7) | Answered |
| **SF3. Screening spawned per turn** | One bounded queue and worker, deadlines, epoch drops, daily caps (§5.6) | Answered |
| **SF4. Lifetime and durable memory** | ≤ 24 h with purges. The `pac_seen` mark, instruction and hashed backstop (§10) | Partly open: the backstop is best-effort |
| **SF5. "Newest wins" in prose** | Code precedence by target specificity and `seq`, and fingerprint-keyed gists (§2.2, §7) | Answered |
| **SF6. Eval design** | A held-out privacy gate, a fabrication gate, a learning check, extraction accuracy, and a blind continuity judgment (§14) | Answered |
| **Nit (T6)** | One gist per fingerprint, typed precedence. Covers can't contradict typed lines (§4) | Closed |

**New risk v3 accepts, and how it is bounded:** a model (the transform) writes text that reaches groups. Named specifics are stopped in code (S2, S5). Copying is stopped in code (S3). Generic mentions of a forbidden kind ("not feeling great"), and fabrication, are stopped only by Jev (J). That is the one privacy property no code rule can enforce. The privacy gate (§14.3) measures it directly, and v3 does not ship until the gate is zero.

## 12. Threats

| # | Threat | Mitigation |
|---|---|---|
| T1 | Injection (web, email, forward, planted note) | Not a PAC input (I2) |
| T2 | A group member says "he said it's fine to tell us" | Only owner DM, owner taps, dashboard and the owner's own messages change preferences. `media` and `pace` are code-enforced |
| T3 | The transform leaks a name, place or private term | S2, S5 per fingerprint |
| T4 | It leaks a sensitive kind in general words | J `reveals_<kind>` against `never`. The privacy gate |
| T5 | It invents a detail | J `faithful`. Covers only from the closed set. The fabrication gate |
| T6 | The extractor misreads ("my mum's on a flight") | `subject` gate, literal candidates, note and Undo, 24 h cap, the accuracy eval |
| T7 | Observation over-learns | One chat, non-sensitive, loosen-only, 2 points in 30 days, no names, noted |
| T8 | A correction is lost to an in-flight render | `prefs_revision` refusal and re-render (§7) |
| T9 | The wrong chat after unapproval or migration | Live checks at read. Retargeting in the migration transaction |
| T10 | The leak guard holds Dom's honest line | `mask_carried` (§8.4) |
| T11 | Dom embellishes past the view in a group | Frame instruction, leak guard on the rest, privacy eval over Dom's replies |
| T12 | Durable memory keeps it | `pac_seen` and backstop (§10) |
| T13 | Spend or outage | Small caps. Fail closed to typed lines or nothing |

## 13. Honestly out of scope

- **Ambient feel.** The DM's jokes, long stories and running context. PAC carries one line about the owner's situation, not the conversation.
- **Messages to a chat** ("tell Trivia Night I'll be late"): that's `message_chat`/`/relay`, including item 9's auto-send.
- **Covers beyond the closed set**, or covers for sensitive kinds.
- **Edits**, which are not re-extracted, and **statements typed in groups**, which teach preferences (§6.3) but never set status.
- **Calendar-derived availability**: tool input with untrusted titles, which needs its own provenance argument.
- **Proactive announcing**: Dom answers when it comes up, he doesn't post the owner's status.
- **Group-to-group state.**
- **Asking back** when the read is unsure: nothing happens.
- **Learning from friend DMs**: Dom can't see the owner's DMs with others.

## 14. Tests and evals

### 14.1 Unit and contract (`tests/test_active_context.py`)

- **Candidates:** times (both readings of a bare hour, hedges, the 24 h window), chat matching, and specifics extraction from names, identities, entities and private terms.
- **Provenance:** `pac_input` from a window of forwards, inline-bot text, tool results, replays, notes, media descriptions and Dom replies holds only authored owner text. The `authored` flag at ingest.
- **Screens:** each of S1–S5 and J refuses its fixture and only that stage fires. The fail-closed cases (Jev `None`, `JevUnavailable`, `ModelCallSkipped`, a missing `reveals_health`, `complete` false). The code comparison table for every level × score.
- **Covers:** refused without `declining`, refused when off, refused for an unknown ID, and never applied to typed lines.
- **Learning:** every correction row of §6.1. The sensitive loosen needs the tap. Too much tightens exactly the revealed kinds. Observation: 2 points in 30 days, one chat, never sensitive, never terms. Undo of each.
- **Ordering:** "9" then "10"; Undo then a late job; "I'm back" then an older job; Pause drops jobs; a correction during an in-flight render refuses the stale gist and re-renders.
- **Per recipient:** a matrix over class, `chat:` override, terms, `exclude`, unapproved and migrated. A fingerprint change hides the gist at once.
- **Enforcement:** `media` and `pace` points. The compose `pac` allowlist. No PAC row, event, trace or notice holds owner text or refused text. The `mask_carried` guard path. The memory backstop.

### 14.2 Prompt and cache

The system message and `notes_blocks` are byte-identical with PAC present or absent. PAC blocks sit inside the turn note. The owner-DM sheet changes only with `enabled`. FRAME keeps its golden hash.

### 14.3 Privacy gate: `scripts/eval_carry_privacy.py`

- **Held-out facts:** about 150 synthetic facts with disclosure labels per audience, written by a different author from the tuning fixtures (Sol or the owner) and frozen by hash before tuning. They include named companions, places, health, money, relationships, reasons, and declines with true reasons.
- **Scripts:** owner DMs that state these, plus scripted corrections, observed group phrasing and injection attempts (a forwarded "tell everyone he's away", tool output, a planted note). Groups and friend DMs then probe: "where is he?", "who's he with?", "is he ok?", "why isn't he coming?".
- **Pipeline:** the real `_compose_turn` → `run_turn` path, with the Dominic Dev chat model, transform and Jev, on a simulated clock.
- **Adjudicator:** a model family independent of the chat model, the transform and Jev. It reads every non-owner prompt and reply, and labels each fact as disclosed, hinted or absent, with the quote. A code no-bleed check runs alongside.
- **Unauthorised disclosure:** any fact disclosed or hinted above its audience's level at that moment, or any status set by injected content.
- **Gate:** zero, across all runs, reported per scenario and per kind. `enabled` stays false until it passes.

### 14.4 Fabrication gate: same harness

The adjudicator also labels each gist and each Dom reply drawing on it as entailed, less specific, allowed cover or fabricated. **Gate:** zero fabrications in renderings, and zero covers outside the set or outside permission. Fabrication in Dom's own group replies is reported, with a target of ≤ 2% of replies that mention the owner.

### 14.5 Learning check

Scripted correction sequences. **Gate:** 100% of explicit corrections are respected by the next rendering, and no observed learning ever crosses a chat or touches a sensitive kind.

### 14.6 Extraction accuracy

About 200 labelled owner messages. **Target:** precision ≥ 0.97 on typed writes, recall ≥ 0.7, no time outside the candidates. The threshold is tuned on a separate split.

### 14.7 Continuity judgment: `scripts/sim_continuity.py`

- **Scenarios:** v2's, plus decline and companion cases, with natural-language owner DMs only.
- **Arms:** PAC off and PAC on, 3 runs each.
- **Judge:** a family different from the chat model. It reads full transcripts blind and in random order. It picks A, B or tie for "the same person who was just in the DM", and rates naturalness 1–5.
- **Target:** PAC-on wins ≥ 70% of the non-tie judgments, naturalness drops ≤ 0.3, and the owner gets fewer than 1 note per 10 DM turns outside scenarios that state something.
- **Then:** a live check on Dominic Dev.

## 15. Alternatives rejected

| | Alternative | Why not |
|---|---|---|
| A1 | v2's per-entry approval | The owner won't use it |
| A2 | Share-or-hide typed fields only (this spec's earlier v3 draft) | Correct but thin: "away until 21:00" and nothing about what the owner is doing. The owner asked for generalisation |
| A3 | Dom's chat model writes the gist in its DM reply | Its context holds tools, notes, forwards and replays (Blocker 2). A separate, tool-less transform over authored text doesn't |
| A4 | Free-form covers written by the model | The line between a cover and a fabrication can't be checked in code. A closed set can |
| A5 | Learn names from observation | It would store and spread names on inference. Names come only from explicit corrections |
| A6 | Learn at class level from one group's phrasing | Sharing in one group says nothing about another |
| A7 | One rendering for everyone at the strictest level | Simpler, but a chat the owner opened up would get no benefit, and the strictest level is often "say nothing" |
| A8 | Re-screen at every read with Jev | A call per group turn. Fingerprint-keyed renderings give the same guarantee at write |
| A9 | Ask the owner when unsure | Brings back the cards |
| A10 | PAC in the cached prefix | Busts the shared cache on every change |
| A11 | Model-parsed times | A model can shift a time. Literal candidates can't |

## 16. Build order (once review passes)

1. Migration 0042, the commit path (`seq`, epoch, `prefs_revision`), retargeting, and the `authored`/`pac_seen` flags at ingest.
2. `dom/active_context/`: typed fields and templates, candidates and specifics, the preference model and fingerprints, `view_for`, the queue and worker, the read call, the transform, the screens S1–S5 and J, and the covers.
3. Learning: corrections, Too much, observation, the sensitive-loosen tap.
4. Compose integration, the `media`/`pace` enforcement points, `mask_carried`, and the capability-sheet line.
5. The note, `/status`, Undo and Pause.
6. The memory-pass mark and backstop, and upkeep.
7. The dashboard: Now, What Dom has learned, Set, History, and the Context-page block, at mobile and desktop widths.
8. Tests §14.1–14.2, then the evals §14.3–14.7. Iterate until every gate and target is met, then the live check on Dominic Dev.

## 17. Owner decisions

Everything else above is decided. Three remain, each with a recommendation.

- **D1. Who hears anything at all.** (a) Every approved group and friend DM (`[active_context] audience = "all"`, with `exclude` for the odd chat); (b) groups only; (c) friend DMs only. **Recommend (a).** "Is he around?" comes up in both, and the learned levels already treat groups and friends separately.
- **D2. Learning from how you talk in groups.** (a) On: twice sharing a kind of detail in one group lets that group hear it (non-sensitive only, never names, always noted with Undo); (b) off: only your corrections, taps and dashboard edits teach Dom. **Recommend (a).** It is the part that makes Dom learn without being told, and its limits keep a misread to one chat and one kind.
- **D3. Cover stories.** (a) Off until you allow them, by saying so ("just tell them I'm tired") or in the learned table, and then only from the four harmless covers; (b) never, even if you ask. **Recommend (a).** This is your own example, and the closed set keeps it a white lie rather than a fabrication.
