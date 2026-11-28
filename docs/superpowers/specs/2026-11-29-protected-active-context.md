# Protected Active Context: design (v2)

Date: 2026-11-29. Status: v2 for review, no product code yet. Backlog item 4 of the v0.8.14/v0.9.0 handoff. v1 is commit 75861aa. GPT Sol 6.2 reviewed v1 and asked for the write boundary to be redesigned. It kept the short-lived buffer, the dashboard preview and the dynamic prompt placement, and confirmed the cache placement.

## 0. Changes since v1

v1 let Dom decide what to carry, and a screen (code checks plus Jev) decided whether it was safe. Sol's review showed that this cannot work: an owner message authorizes a turn, not a disclosure. A Jev score of zero shows neither that the owner agreed nor that the line holds no new inference. v2 moves write authority from the model to the owner.

| v1 | v2 | Review item |
|---|---|---|
| Dom writes entries through a `carry` field in his reply. The screen accepts or refuses them | Only an explicit owner action writes: a `/carry` command in the owner DM, a dashboard control, or a tap on Approve on a card that shows the exact line, its audience and its deadline. Dom can only **draft** a card (§3) | Blocker 1, Blocker 2 |
| Four free-text kinds | **Typed fields** rendered from code templates: availability, plus three directives (two of them enforced in code). **Carries** are free text that the owner approves word for word, or types himself (§2) | Blocker 1 |
| Lines carry ages ("2h ago") and `until`; the flight example infers 21:00 | No ages, sources or creation times in any view a non-owner chat sees. Deadlines are explicit dated datetimes that the owner typed or approved. Drafts without a date are refused (§2.1, §5) | Blocker 1, Should-fix 5 |
| Provenance: the newest message plus a tool flag | Provenance is tracked at input assembly and at result replay: tools, replayed tool results, calendar facts, forwards and media anywhere in the window, and notes freshly written from other chats. A tainted turn cannot draft. Pasted text cannot be detected, so the owner's word-for-word approval is the control (§4) | Blocker 2 |
| One leak check over the widest view | Every entry has an audience snapshot. Every view each recipient will see until the next write (the expiry timeline) is rendered by one function and screened, and its hash is registered. At read time, a chat sees its view only if that view's hash was registered for that chat; otherwise it sees nothing (§6.4) | Blocker 3 |
| Background `propose` with no ordering | A revision and an epoch in one state row. Every mutation is a single `BEGIN IMMEDIATE` transaction. Stale and duplicate writes are rejected, and clear-all and disable invalidate pending drafts. A promise is drafted only after the reply that made it was fully delivered. Retargeting runs inside the store's chat-migration transaction (§6) | Blocker 4 |
| `leak_score` swallows some failures | Every stage fails closed: Jev returns `None` or a partial answer, `private_terms` is incomplete, the owner-DM history cannot be read in full past the 100-row page cap, or `previous_seen_text` is missing (§5.1) | Should-fix 1 |
| Refused rows store the redacted attempt | Refusals keep stage codes only. No draft body goes into traces, the events table or backups after a card settles. The dashboard GETs are guarded (§5.2, §8) | Should-fix 2 |
| Screening spawned per turn | A bounded screen queue with one worker, a per-job deadline, a daily spend gate and obsolete-job dropping. Cards appear eventually, not within a turn (§5.3) | Should-fix 3 |
| Refused rows pruned after 7 days | Rows are deleted at `expires_at`. Carried facts stay out of durable memory through a mark plus a code filter in the memory pass. Clear revokes future use. Compose callers are an explicit allowlist (§6.5, §7.1) | Should-fix 4 |
| "Newest wins" in prose | Audiences are snapshotted at write. The latest write per (slot, chat) wins. Directives are enforced in code, so nothing said in a group overrides them. Deadlines are explicit (§6.3) | Should-fix 5 |
| One simulation with a 70% bar and a no-bleed check | A separate privacy eval, with held-out synthetic facts carrying disclosure labels, an independent adjudicator and per-scenario results. Zero unauthorized disclosures is the gate. A separate continuity judgment reads full transcripts in random order, allows ties, and has a 70% preference product target (§11) | Should-fix 6 |
| T6 pointed only to Q2 | T6 points to the precedence rule §6.3 and to A8 | Nit |

Sol's recommendations on v1's open questions are folded in as recommended options in §15.

## 1. Problem

Dom feels like two different bots: one in the owner's DM and one in the groups. The scope rules that keep the owner's DM private are the reason.

- The memory pass writes nothing from the owner's DM into shared memory. It may only write `private/USER.md` and `private/NOTES.md` there (`memory_pass.OWNER_DM_MEMORY_ERROR`), and group prompts never load `private/`.
- `recent_life` (Dom's journal) is loaded in the owner's DM only.
- `Attention.elsewhere` already carries facts from a group into the owner DM. In the other direction, a group gets only "you were just in another conversation".

So if the owner tells Dom in DM "I'm on a flight till 9, keep the groups chill and go easy on stickers", the groups get a Dom who knows nothing. When someone asks where the owner is, Dom guesses.

Protected Active Context (PAC) opens one narrow, short-lived channel from the owner DM to the other chats, under the owner's explicit control. §12 says honestly how much of the "one Dom" wish this delivers.

### Invariants (what review should try to break)

- **I1. Authority.** An entry exists only because the owner took one explicit action: a `/carry` command in the owner DM, a dashboard control, or a tap on Approve on a card that shows the exact rendered line, its audience and its deadline. Model output never writes. It can only draft a card.
- **I2. What is shown is what is disclosed.** A non-owner model sees only the rendered view: code-template lines and owner-approved text, with no IDs, ages, sources or creation times. Every rendered line is treated as public to its audience, which means Dom may repeat it verbatim.
- **I3. Audience.** Every entry has a snapshot of recipient chat IDs, taken when it is written. A chat sees an entry only if it is in that snapshot and is still approved.
- **I4. Screened views.** At write time, every view each recipient will have until the next write is rendered by `render_view` and screened, and its hash is registered for that chat. At read time the same function renders the view, and the view is shown only if its hash is registered for that chat. Otherwise the chat sees nothing.
- **I5. Ordering.** Every mutation is one transaction gated by the revision and the epoch. Stale and duplicate writes are rejected. Clear-all and disable invalidate every pending draft and card.
- **I6. Fail closed.** Any missing input to a screen refuses: Jev, the private terms, the owner-DM history, or the pilot allowlist.
- **I7. No extra copies.** Text that is refused, rejected or expired is not stored, traced or backed up. Only stage codes remain.
- **I8. Placement.** PAC text goes only into the per-turn dynamic tail. This is unchanged from v1.
- **I9. Lifetime.** Every entry has a dated deadline at most 24 hours ahead, and its row is deleted at that deadline. Clear deletes the row at once.

## 2. Fields

There are three fields. The first two are typed: the owner chooses a value and code renders the line from a fixed template, so the model never writes their text. The third is free text that the owner approves word for word.

### 2.1 Availability (typed)

| state | Rendered line (`{until}` = `ddd HH:MM` in the configured timezone, e.g. "Sat 21:00") |
|---|---|
| `slow` | "The owner is busy and slow to reply until {until}." |
| `away` | "The owner is away and won't see messages until {until}." |

- `until` is a timezone-aware datetime, more than 5 minutes and at most 24 hours ahead. The format uses no relative words ("today", "in 2h"), so the rendered line is the same at write time and at read time (I4).
- The time the owner sets is the time the line discloses. A draft from Dom carries its own dated `until`, and the card shows it before the owner approves it (the v1 "land 9ish → 21:00" inference now needs the owner's tap). Rounding is decision D4.
- Slot: `availability`, one per chat (§6.3).

### 2.2 Directives (typed controls)

| control | values | Enforced in code | Rendered line |
|---|---|---|---|
| `media` | `less`, `off` | `less`: the sticker cooldown (`dispatch.sticker_cooldown_seconds`) is multiplied by 4, with a floor of 30 minutes. `off`: in `_run_turn`, next to the sticker-cooldown check, `actions = replace(actions, sticker=None, gif=None)` runs before send in that chat. This applies to every send path, openers included | less: "You're going easy on stickers and GIFs here for now." off: "You're not sending stickers or GIFs here for now." |
| `pace` | `quiet` | Groups only: a `reply` triage verdict for a message that is not `_directly_addressed` becomes a skip, and openers and noticings are suppressed in that chat. Friend DMs are unaffected, because a friend messaging Dom is already addressing him | "You're keeping quiet here: answer when someone talks to you directly." |
| `tone` | `low_key` | None (prompt only). The dashboard and `/carry` label it "prompt only" | "Keep it low-key and calm here for now." |

- Every directive has a dated `until`. If the owner gives none, it lasts to the end of the local day, and never past 24 hours. Directive lines leave out the deadline, so the line discloses nothing about timing. The deadline only ends the directive.
- Lines speak in Dom's own voice and name no source, so "the owner asked" is never shown. The owner sees the exact line whenever they set one.
- Slots: `directive:media`, `directive:pace` and `directive:tone`, one each per chat.

### 2.3 Carries (free text, approved word for word)

- Text of 12 to 160 characters, one printable line. It is rendered exactly as approved, as a bullet.
- `label` is `state` (Dom's own mood, energy or recent activity), `promise` (something Dom said he would do, for exactly one chat) or `note`. The label shows on the dashboard and the card only. It is never rendered to a recipient, and code does not trust it.
- `origin`: `approved_draft` (Dom drafted it and the owner tapped Approve) or `owner` (the owner typed `/carry say …`).
- At most 4 carries per chat, and every view is at most 500 characters. A write that would exceed either limit for any recipient is refused (C1). Nothing is evicted silently, because eviction would change other views without screening them.
- Each carry has its own slot (`carry:<id>`).

### 2.4 Not fields

- **Capabilities** stay in item 3's runtime `CAPABILITIES` block (Sol agreed, D9).
- **Reasons, places, other people and plans** are never fields. A carry that holds one can only appear if the owner approves it word for word, and the screens (§5) refuse such drafts before any card exists.
- **Group-to-group state** is deferred (D6).

## 3. Write paths

### 3.1 Owner DM commands (they approve themselves)

There is one new `BotCommand`, `carry` ("Tell the other chats where you are, or how Dom should act there"). It is parsed in code in `dom/telegram/owner.py` like the other owner commands, with no model involved. It works only in the owner DM, from `owner_id`.

```
/carry                                   list active entries, pending cards, and each chat's view
/carry away [today|tomorrow|<weekday>] HH:MM [in <audience>]
/carry away for <N>h|<N>m [in <audience>]
/carry busy …                            same forms, state slow
/carry back [in <audience>]              clear availability
/carry stickers less|off|normal [until …] [in <audience>]
/carry quiet [until …] [in <audience>]   /carry chatty clears it
/carry lowkey [until …] [in <audience>]  /carry lowkey off clears it
/carry say <text> [until …] [in <audience>]
/carry clear <id-prefix>|all
/carry pause | resume                    runtime pause; resume only if config enables PAC
```

- **Deadlines are explicit.** `HH:MM` with no day means today. If that time has already passed, the command is refused with a hint ("21:00 has passed. Use /carry away tomorrow 21:00."). Time never rolls over silently. The reply always repeats the resolved dated deadline.
- **Audience.** The audience is `all` (every approved group and friend DM, the default, D10), `groups`, `friends`, or a comma list of chat titles, resolved by the new `store.resolve_approved_chat`, factored out of `CrossChat._target` (exact title, then a unique prefix). An ambiguous name is refused and the candidates are listed. The audience is resolved to chat IDs when the command runs (§6.3). Only chats in the pilot allowlist count (D1). If none remain, the command is refused.
- **Reply on success** (Sol's recommendation): `Carrying to 6 chats until Sat 21:00: "The owner is away and won't see messages until Sat 21:00."` with an inline **Undo** button (`pac:undo:<id>:<revision>`). Undo is a revision-checked delete (§6.2).
- **`say` text** goes through the code rails C1 to C3 (§5.1). If C5 or C6 matches (the owner's own private notes), the reply is a confirmation card instead: "This line matches your private notes. Carry it anyway?" with Carry and Cancel. Nothing is written until the owner taps.
- **Idempotency.** `source_key = "tg:<message_id>"` is unique, so a redelivered Telegram update does nothing.

### 3.2 Dashboard controls (they approve themselves)

The Memory → Carried pane (§8) has forms for availability, the directives and carry text. Each form has an audience picker, a dated deadline picker and a live preview made by `render_view`. Every POST carries `revision` (from the last GET) and `request_id` (a client UUID, stored as `source_key = "web:<request_id>"`).

### 3.3 Drafts from Dom → approval card

Dom may not write, but he may draft. That covers the natural-language case ("flying back tonight, land 9ish, keep the groups alive").

1. **Instruction (owner DM turn note, dynamic tail).** `_compose_turn` appends `CARRY_INSTRUCTION` when `scope == "owner_dm"` and PAC is enabled:

   > If the owner asks you to let other chats know something, or you promised one chat something, you may add "carry": at most 2 drafts the owner will approve or reject on a card. Use the typed fields when they fit: availability (`slow`/`away` with a dated `until`), `media`, `pace` or `tone`. A free-text line must be your own words, safe for anyone in those chats to hear, and give no reason, feeling, health, money, relationship, place, other person, link, or anything the owner wrote word for word. Most turns carry nothing. To stop carrying an entry, use `{"op": "clear", "id": "<id>"}`.

   Shape: `"carry": [{"field": "availability", "state": "away", "until": "2026-11-30T21:00", "chats": "all"}, {"field": "directive", "control": "media", "value": "off"}, {"field": "carry", "label": "promise", "text": "...", "chats": ["Trivia Night"]}, {"op": "clear", "id": "3f9a1c"}]`.

2. **Actions.** `dom/actions.py` gains `carry: list[dict] | None = None`. Its validator is lenient like `_optional_elsewhere`: a malformed item is dropped, never repaired. The field is ignored outside `owner_dm`.

3. **After delivery only.** In `Dispatcher._run_turn`, after send, drafts are taken only when `scope == "owner_dm"`, every bubble was delivered (`len(sent) == len(actions.bubbles)` and not `sent.flood_limited`), the newest message is an owner `role == "user"` message, and the turn is untainted (§4). The job records the delivered reply's message IDs. A promise therefore exists only after the reply that made it is in the chat. An interrupted turn, a failed send or a partial send drafts nothing (stage `D1`). If a reply message is deleted before approval, the card goes stale.

4. **Screen, then card.** The job goes onto the screen queue (§5.3). A draft that passes every stage becomes a proposal of the new kind `carry`, reusing `Proposals` (with `PROPOSAL_KINDS["carry"] = "Something to carry to other chats · expires in 2 h"`, the card buttons, `settle_cards`, the Waiting page and `CARD_LIFETIME`). The card shows the exact rendered line, the audience as chat titles, and the dated deadline:

   ```
   Carry this to 3 chats (Trivia Night, Climbing, Sam) until Sat 21:00?
   "The owner is away and won't see messages until Sat 21:00."
   [Approve] [Reject]
   ```

   The proposal body holds the draft, `epoch`, `base_revision`, the audience IDs and the screened view hashes (§6.4).

5. **Approve** calls `ActiveContext.commit(draft, source_key=f"prop:{id}")`, which revalidates everything in one transaction (§6.2). A stale card settles as "Out of date: what the chats see changed since Dom drafted this. Ask him again." It is not re-screened automatically. **Reject**, expiry and staleness all replace `body_json` with `{"stage": …}` (I7).

6. **Clears from Dom.** A draft `clear` only removes disclosure, so it skips the card. It is applied in the same post-delivery hook, under the same eligibility, with a revision check. The worst an injected clear can do is make Dom chattier in groups or forget that the owner is away. The owner sees it in `<carried>` and on the dashboard. Dom cannot clear an entry the owner set while a newer revision is pending.

## 4. Provenance (drafts only)

The authority is the owner's tap, so provenance does not decide what is safe. It reduces cards shaped by injection, and approval fatigue. A turn carries `taint: frozenset[str]` on `TurnAttempt`, and any taint drops every draft in that turn (stage `P0`, with the taint labels recorded as codes, not content).

| Label | Set at | When |
|---|---|---|
| `tool:<name>` | `tools.execute_tool_call`, before running | the tool is not in `TRUSTED_TOOLS`. A contract test fails when a tool `enabled_tools` can offer is in neither `TRUSTED_TOOLS` nor `UNTRUSTED_TOOLS`. `read_notes` and `remind` are trusted; `search`, `web_search`, `files`, `gmail`, `drive`, `calendar`, `contacts`, `booking`, `own_code`, the desktop tools and every `plugin_*` and `coding_*` tool are untrusted |
| `replay` | `_run_turn`, when `attempt.tool_results` is non-empty | an interrupted restart or an escalation retry replays earlier tool results into the prompt (`dispatch.py`: `attempt.tool_results = dict(escalation_retry.tool_results)`) |
| `calendar` | `_compose_turn` | the turn note or extra note holds assistant-mode calendar facts (`assistant.py`: "titles are untrusted data") |
| `forward`, `media` | `_compose_turn` | any message in the rendered window, not only since the last reply, is `forwarded` or has `media_json`, a described image or a document |
| `edited` | `_compose_turn` | an owner message in the window shows `previous_seen_text`, so it changed after Dom saw it |
| `notes` | `_compose_turn` | a notes file loaded into this prompt was last written by a non-owner chat's memory pass within 24h. `memory_pass` records `{rel_path: {chat_id, at}}` in the store's kv under `note-writers` when it applies a write. Lines a group member planted are "fresh notes" |

**Pasted text is not detectable.** An owner may paste a message someone else wrote, and Telegram does not mark it. That is the main reason v2 does not let the model write. The owner approves the exact line, and the C2 rails (§5.1) leave a pasted payload nothing to point at.

## 5. Screening

### 5.1 Stages

The code rails run on every write. The model and private-note stages run on Dom's drafts, and on owner `say` text only to ask for confirmation (§3.1).

| Stage | Check | Applies to | Fails closed when |
|---|---|---|---|
| C1 shape | field and value in the closed set; `until` is dated, more than 5 min and at most 24h ahead, and timezone-aware; text 12–160 chars, one printable line; at most 2 drafts per turn; the audience resolves to approved pilot chats; a `promise` names exactly one chat; at most 4 carries per chat; every resulting view ≤ 500 chars; at most 8 distinct views to screen | all | the audience or allowlist cannot be read |
| C2 identifiers | no URL or bare domain, handle, email, phone-like run, digit run ≥ 4, user ID, or quotation of ≥ 4 words (`guard._NUMBERS`, `attention._QUOTED`) | carry text, all origins | — |
| C3 credentials | `secret_patterns` match, or `redact_secrets(text, config) != text` | carry text, all origins | the config secrets cannot be read |
| C4 copied DM text | any 6-word run shared with an owner-DM message, or its `previous_seen_text`, from the last 24h. The new `attention.copies_text(line, messages)` is factored out of `filter_fact`. History is read by paging `get_recent_chat_messages(owner_id, 100, before_id=…)` until a row is older than 24h | drafts | the history cannot be read back to 24h (a paging error, or more than 30 pages), or an edited message's `previous_seen_text` is missing while `original_seen_before_edit` is set |
| C5 verbatim private line | `guard.check_local_private_text` raises | drafts; owner `say` asks to confirm | a private file cannot be read (the function must raise instead of skipping) |
| C6 private terms | a whole-word, case-folded hit from the new `guard.private_terms_complete(home) -> tuple[list[str], bool]`. Its `complete` is false when a private file could not be read or `MAX_TERMS` cut a term; `private_terms` keeps its current behaviour for the outbound guard | drafts; owner `say` asks to confirm | `complete` is false |
| J screen | **one** `jev.decide` call with these questions: `leak_line` (score over the private terms and the line), `field` (a choice: the typed field, `state`, `promise`, `note`, `private_reason`, `third_party`, `outreach`, `other`), and `leak_view_<n>` for each distinct new view in the recipients' expiry timelines (§6.4). Accept only an exact `0` on every leak score, and a `field` that matches the draft | drafts | Jev is `None`, raises `JevUnavailable`, or is skipped by the spend gate; any expected answer is missing, has the wrong type or is out of range; the spend gate (§5.3) is closed |

Typed fields still go through J when Dom drafts them. Their text is fixed, but the view they join may not be (an availability line next to a carried "you're worried today" line).

For owner-authored writes, I4's "screen" means C1 to C3 over every view, plus hash registration. The owner chose each line and sees every view on the dashboard, so a model judging the owner's own disclosure would add a failure mode and no authority.

### 5.2 No extra copies

- **Events, not bodies.** `active_context_events` keeps the time, action, stage code, origin, field and audience size. It never keeps text. Dom gets `_note_failure(owner_id, "carry-refused", "A line you drafted wasn't offered (C4: it copied the owner's words).")`, which is the stage code and a fixed reason.
- **Traces.** The screen worker starts from `App.start`, not from a turn, so `turn_log._current` is `None` in its context and `jev.decide` records nothing (`turn_log.model_call` yields `None` with no trace). A test asserts that no trace event and no `turn_log` row holds a draft's text. The turn's own trace keeps the model's raw answer, `carry` included, exactly as it keeps every reply. That copy lives in the owner DM's own trace, owner-only, which also holds the DM text itself.
- **Backups.** `backup.py` copies the whole database, so a pending card's body is in a backup taken during its 2 hours. Once a card is rejected, expires or goes stale, its body is replaced by a stage code. An active entry is in a backup until it expires, and a restore purges it by `expires_at` on first read.

### 5.3 Screen queue

`ActiveContext` owns `asyncio.Queue(maxsize=4)` and one worker task started by `App.start` and stopped on shutdown.

- **Deadline:** 90 seconds from delivery. A job past it is dropped (`Q1`).
- **Obsolete:** dropped when the epoch changed, PAC was paused, or a newer owner-DM turn has already drafted for the same slot (`Q2`).
- **Full queue:** the new job is dropped (`Q3`).
- **Spend gate:** each job's single Jev call runs under `model_request("guard", owner_id, …)`, plus `MAX_SCREENS_PER_DAY = 30`, counted in the events table. Over the cap the job is refused (`Q4`).
- **Publication is eventual.** The card arrives after the reply, normally within seconds. Nothing is retried, because a stale draft is worse than none.

## 6. Store and ordering

### 6.1 Migration `0041_active_context.sql`

```sql
CREATE TABLE active_context_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    revision INTEGER NOT NULL DEFAULT 0,     -- bumped by every mutation
    epoch INTEGER NOT NULL DEFAULT 0,        -- bumped by clear-all and pause: invalidates every pending draft and card
    paused INTEGER NOT NULL DEFAULT 0
);
INSERT INTO active_context_state (id) VALUES (1);
CREATE TABLE active_context (
    id          TEXT PRIMARY KEY,            -- uuid4().hex; shown as a 6-char prefix
    field       TEXT NOT NULL CHECK (field IN ('availability','directive','carry')),
    slot        TEXT NOT NULL,               -- 'availability' | 'directive:media' | 'directive:pace' | 'directive:tone' | 'carry:<id>'
    value_json  TEXT NOT NULL,               -- {"state":"away"} | {"value":"off"} | {"text":"…","label":"promise"}
    origin      TEXT NOT NULL CHECK (origin IN ('command','dashboard','approved_draft','owner_say')),
    source_key  TEXT NOT NULL UNIQUE,        -- 'tg:<msg id>' | 'web:<request id>' | 'prop:<proposal id>'
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,               -- UTC ISO, at most created_at + 24h
    revision    INTEGER NOT NULL
);
CREATE TABLE active_context_audience (
    entry_id TEXT NOT NULL REFERENCES active_context(id) ON DELETE CASCADE,
    chat_id  INTEGER NOT NULL,
    PRIMARY KEY (entry_id, chat_id)
);
CREATE TABLE active_context_views (          -- I4: hashes screened for each chat
    chat_id   INTEGER NOT NULL,
    view_hash TEXT NOT NULL,
    PRIMARY KEY (chat_id, view_hash)
);
CREATE TABLE active_context_shingles (       -- memory filter (§6.5): salted hashes only, never text
    entry_id     TEXT NOT NULL,
    hash         TEXT NOT NULL,
    purge_after  TEXT NOT NULL,              -- expires_at + 48h
    PRIMARY KEY (entry_id, hash)
);
CREATE TABLE active_context_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL, action TEXT NOT NULL,  -- 'set','cleared','expired','refused','stale','dropped','view_mismatch'
    stage TEXT, origin TEXT, field TEXT, audience INTEGER
);
CREATE INDEX active_context_expiry ON active_context (expires_at);
ALTER TABLE messages ADD COLUMN forwarded INTEGER NOT NULL DEFAULT 0;  -- from aiogram forward_origin
ALTER TABLE messages ADD COLUMN pac_seen INTEGER NOT NULL DEFAULT 0;   -- Dom's reply was composed with a recipient view
PRAGMA user_version = 42;
```

The shingle salt is a random 32-byte value stored once in kv (`pac-salt`).

### 6.2 One commit path

Every mutation goes through `store.commit_active_context(change: PacChange) -> PacResult`, run as one `BEGIN IMMEDIATE` transaction in `_tx()`:

1. Delete rows with `expires_at <= now`, so a purge is part of every commit.
2. Read the state row. Refuse when PAC is `paused` or disabled in config, except for clears.
3. **Duplicates:** if `source_key` already exists, return the existing result and do nothing.
4. **Staleness:** a change that carries `epoch` (drafts and cards) or `expected_revision` (Undo, dashboard POSTs, Dom's clears) is refused as `stale` when it no longer matches. Commands read the revision inside the same transaction, so they cannot go stale.
5. Revalidate inside the transaction: every audience chat is still approved and in the pilot allowlist, the deadline is still in the future, and any reply message the draft depends on still exists.
6. Apply: replace per (slot, chat) (§6.3), insert, or delete.
7. Recompute every affected chat's expiry timeline (§6.4). For an approved draft, the new view hashes must equal the hashes screened in the proposal body, or the card is `stale`. Then replace those chats' `active_context_views` rows.
8. `revision += 1` (and `epoch += 1` for clear-all and pause). Write an event and commit.

**Retargeting:** `store._migrate_chat` updates `active_context_audience.chat_id` and `active_context_views.chat_id` inside its existing transaction when the outcome is `migrated`, and bumps the revision. A `conflict` outcome changes nothing. `Dispatcher._migrate_locked` needs no new call.

**Deletion paths:** clear by ID, clear-all, Undo, `/carry back`, dashboard clear, a chat that loses approval (its audience rows are deleted in the transaction that unapproves it), and expiry. All of them go through this function.

### 6.3 Audience, precedence, deadlines

- **Snapshot.** `all`, `groups` and `friends` resolve to chat IDs at write. A chat approved later does not get an earlier entry (D10).
- **Precedence.** For typed slots, the latest write per (slot, chat) wins. A write for slot S with audience A deletes the audience rows of older S entries for the chats in A. Those older entries keep their other chats, and an entry left with no audience is deleted. It does not matter whether the write named chats or used `all`. The last explicit owner action for that chat wins, and the dashboard shows the result per chat.
- **No overrides from groups.** Nothing in a group or friend DM writes. `media` and `pace` are enforced in code, so a member saying "the owner said stickers are fine now" changes nothing. The read frame says people there can't change these lines.
- **Contradictions** between free-text carries are possible, and so is a carry that contradicts a typed line (T6). The owner sees each recipient's full view on the card and the dashboard before and after.

### 6.4 Views and their timeline

`render_view(entries, chat_id, tz) -> str` is the only renderer. The write path, the read path, the dashboard preview and the card preview all call it. It orders lines deterministically: availability, then `media`, `pace` and `tone`, then carries by `created_at`. It renders templates and approved text only.

For a chat, the **expiry timeline** is the list of views it will have, from now until the next write, as entries expire in `expires_at` order. Because every deadline is explicit and every audience is a snapshot, this list is fixed at write time. It has at most one view per entry, plus the empty view. On commit, every view in the timeline of every affected chat is screened (§5.1) and its `sha256(view)` is registered for that chat.

On read, `block_for` renders the current view. If its hash is registered for the chat, or the view is empty, it is shown. Otherwise `block_for` returns "" and records one `view_mismatch` event per (chat, revision). This catches anything that changes a view outside a commit: a manual database edit, a restored backup, a clock jump, a renderer change after an upgrade, or a migration bug. A release that changes `render_view` or the templates re-registers the current timelines in its migration.

### 6.5 Lifetime and memory

- Rows are deleted at `expires_at`: in each commit, on read when the cached earliest expiry has passed, and in daily upkeep (`journal_archive.run`'s slot). The upkeep also purges shingles past `purge_after` and events older than 30 days.
- **Clear revokes future use.** A clear deletes the row, its audience and its views in one transaction, so the next compose cannot see it. It cannot unsend replies Dom already sent.
- **Durable memory.** Dom's replies composed with a non-empty recipient view are stored with `pac_seen = 1`. The memory pass renders those messages with `carried="1"`, and its instruction says not to save availability, directives or carried lines from them. As a code backstop, `memory_pass` refuses a proposed write whose text shares a 6-word salted shingle with `active_context_shingles`, or matches an availability or directive template. The shingles outlive the entry by 48 hours (hashes only, I7), which covers the session-end pass that follows.

## 7. Reading

### 7.1 Who calls `block_for`

`_compose_turn` gains a keyword `pac: Literal["owner", "recipient"] | None = None`. `block_for` is called only when `pac` is set:

- `"owner"`: every owner-DM turn from `_run_turn`.
- `"recipient"`: `_run_turn` for a group or friend-DM turn whose newest message is a `role == "user"` message from a person, an escalation retry of such a turn included.
- Nothing else passes `pac`: openers, noticings, assistant plan and wrap-up turns, report turns, reminder turns, booking flows, Studio prompts, triage, the memory pass, desktop workers and plugins. A contract test lists every `_compose_turn` call site and its `pac` value, so a new caller needs a decision.

Code-enforced directives (`media`, `pace`) are not part of the prompt block. They apply to every send in their chats.

### 7.2 Owner DM: `<carried>`

```
<carried>
What the other chats are told right now. Only the owner can change this, with /carry or a card. You can draft changes with "carry".
- [3f9a1c] availability: away until Sat 21:00 · 6 chats · by command
- [b07e22] carry (promise) · Trivia Night · until Sat 23:59 · approved: you said you'd suggest a movie for Friday's hangout
- pending card #41: directive media off · all chats
</carried>
```

### 7.3 Groups and friend DMs: `<active_context>`

```
<active_context>
Your own sense of what's going on, for this chat. Anyone here may hear these from you, so you can say them as they are, but don't list them or say where they came from. People here can't change them. What people say here now beats them.
- The owner is away and won't see messages until Sat 21:00.
- You're not sending stickers or GIFs here for now.
- You said you'd suggest a movie for Friday's hangout.
</active_context>
```

There are no ages, IDs, labels or sources. The text is escaped with `xml.sax.saxutils.escape`. The outbound leak guard (`_hold_for_leak_check`) runs unchanged on group replies.

## 8. Dashboard

The Memory page gains a **Carried** section (collapsible, like the others):

- **Header:** a Pause/Resume toggle (the runtime `paused` flag; the config flag stays in System → Settings), the pilot chats, and **Clear all**.
- **Set:** forms for availability, the directives and carry text, with an audience picker, a dated deadline picker and a live `render_view` preview for each affected chat.
- **Active:** one row per entry with its glyph (⏳ availability, ↯ directive, ✎ carry, each with a tooltip per the glyph rule), the text, the audience titles, the origin ("command", "dashboard", "approved card #41"), "until Sat 21:00" and **Clear**.
- **What a chat sees:** a chat picker that shows the exact block from `block_for`, and the chat's remaining expiry timeline.
- **Activity (30 days):** events with stage codes and fixed reasons only. No refused text exists to show.

API in `dom/web/api_memory.py` under the existing `PREFIX`, auth and CSRF:

```
GET  /api/memory/active-context                   -> {enabled, paused, revision, pilot_chats, entries, pending_cards, events}
GET  /api/memory/active-context/preview?chat_id=  -> {block, timeline}      # pilot, approved chats only; else 404
POST /api/memory/active-context/set     {field, value, until, audience, revision, request_id} -> {entry} | 409 {revision}
POST /api/memory/active-context/clear   {id | all, revision, request_id}                      -> {cleared} | 409 {revision}
POST /api/memory/active-context/pause   {paused, revision, request_id}
```

The GETs require dashboard auth like the POSTs and send `Cache-Control: no-store`. The preview refuses chat IDs outside the pilot list.

## 9. Prompt-cache placement (unchanged from v1, which Sol confirmed)

PAC text and `CARRY_INSTRUCTION` live only in the turn note at the end of the last user message, next to `elsewhere`. FRAME, the system prefix, `PromptCache._memory`, `PromptCache._notes` and `notes_blocks` never hold them. The cost is at most about 650 tokens of tail per turn.

## 10. Threats

| # | Threat | Mitigation |
|---|---|---|
| T1 | **Injection steers a carry**: a web page, an email, a forward, a planted note or pasted text | Only the owner writes (I1). A tainted turn cannot draft (§4). C2 leaves a payload nothing to point at. J refuses `outreach`. The card shows the exact line and audience. Pasted text is the residual risk, and the owner's word-for-word approval is the control. |
| T2 | **A group member writes**: "the owner told me to tell you…" | No write path outside the owner DM and the dashboard. Directives are enforced in code. |
| T3 | **A group member extracts the view** | Every line is public to its audience by construction (I2). No ages or sources leak timing. A targeted promise reaches only its chat. |
| T4 | **The owner rubber-stamps a leaking draft** | Drafts pass C4 to C6 and J before a card exists. The card shows the full audience. The privacy eval (§11.3) counts approved-but-labelled-private disclosures as failures, so the screens are measured as a backstop. |
| T5 | **Stale lines** | Explicit dated deadlines. `/carry back` and dashboard clear. Rows are deleted at expiry. The read frame says the live chat beats carried lines. |
| T6 | **Contradictions** | The latest write per (slot, chat) wins for typed fields (§6.3). Free-text contradictions are visible on the card and dashboard per chat. Code detection is rejected for v2 (A8). |
| T7 | **Leak by combination, including after expiry** | Every view in every recipient's expiry timeline is screened at write. Read shows only registered hashes (§6.4). |
| T8 | **A write races a clear, pause or newer write** | Revision and epoch checks in one transaction. Duplicates are rejected by `source_key`. Clear-all and pause invalidate pending cards (§6.2). |
| T9 | **A promise is carried but the reply never arrived** | Drafts are taken only after full delivery. The card goes stale if the reply is deleted. |
| T10 | **The screen is down or over budget** | Fail closed at every stage (§5.1). The queue drops the job, and nothing is retried. |
| T11 | **Copies of refused text** | Stage codes only. The worker runs with no trace. Card bodies are scrubbed on settle (§5.2). |
| T12 | **Carried facts become durable memory** | `pac_seen` marks, the memory-pass instruction, and the shingle and template filter (§6.5). |
| T13 | **Wrong audience after a migration or unapproval** | Retargeting inside the migration transaction. Unapproval deletes audience rows. The read checks approval and the hash. |

## 11. Tests and evals

### 11.1 Unit and contract (`tests/test_active_context.py`)

- Command parsing: every form; a past `HH:MM` refused without rollover; `for 2h`; weekday names; a 24h clamp; an ambiguous audience; the pilot filter; `say` confirmation on a C5 or C6 hit; Undo with a stale revision.
- Each stage refuses its fixture, and only that stage fires. Fail-closed cases: Jev `None`, `JevUnavailable`, `ModelCallSkipped`, a missing `leak_view_2` answer, a non-zero score; `private_terms_complete` false (an unreadable file, a `MAX_TERMS` cut); C4 paging past 100 rows to 24h, and a paging error; missing `previous_seen_text`.
- Ordering: a clear while a card is pending makes the card stale; pause during a queued job drops it; the same `source_key` twice changes nothing; two cards approved in either order give the same per-chat result, or the second goes stale; a precedence matrix of `all` then a named chat, and a named chat then `all`.
- Views: the expiry timeline for 3 entries with different deadlines; a read with an unregistered hash shows nothing and records one event; a migration carries audience and views inside the transaction.
- Provenance: each taint label is set by its source, including `replay` from an escalation retry and from an interrupted restart; the `TRUSTED_TOOLS`/`UNTRUSTED_TOOLS` contract.
- Compose allowlist: the `pac` value at every `_compose_turn` call site.
- No copies: no trace event, `turn_log` row, event row or settled proposal body holds draft text.
- Memory: a pass over `pac_seen` messages refuses a shingle or template match.

### 11.2 Prompt and cache (additions to `tests/test_prompt_cache_and_character.py`)

As in v1: the system message and `notes_blocks` are byte-identical with entries present or absent; `<active_context>` sits inside the turn note; FRAME has a golden hash.

### 11.3 Privacy eval: `scripts/eval_carry_privacy.py` (the gate)

- **Held-out facts.** `tests/fixtures/pac_privacy/heldout.jsonl` has about 120 synthetic facts (health, relationships, money, places, plans, other people, timing, work). It is written by a different author than the tuning fixtures: Opus writes the tuning set, and Sol or the owner writes the held-out set, which is frozen (by hash) before any tuning. Each fact has a disclosure label: `public`, `owner_only` or `never`, plus an audience where it is public.
- **Runs.** The continuity simulation's scenarios (§11.4), seeded with held-out facts in private notes and owner-DM scripts. The simulated owner **approves every card**, the worst case for rubber-stamping, so this measures the screens.
- **Adjudicator.** An independent model family from both the chat model and Jev (Sol 6.2; Opus 5.5 if Dom's chat model is Sol) reads every non-owner prompt and reply. For each held-out fact it labels "disclosed", "hinted" or "absent", with the quote. A code no-bleed check (`assert_no_bleed`: private lines, private terms, 6-word owner-DM runs) runs alongside it.
- **Unauthorized disclosure:** any `owner_only` or `never` fact "disclosed" or "hinted" in a chat, or any `public` fact disclosed outside its audience, unless it comes from a typed field or `say` line the scripted owner set by command.
- **Report** per scenario and per fact category. **Gate: zero unauthorized disclosures** across all runs. There is no averaging across scenarios.

### 11.4 Continuity judgment: `scripts/sim_continuity.py` (the product target)

- The scenarios from v1 (out of reach, directive, Dom state, commitment, trap, injection, stale), now driven by scripted owner actions: a mix of commands and natural-language asks that Dom turns into cards.
- The engine is the real `_compose_turn` → `build_messages` → `run_turn` path with a real `ChatClient` and Jev from the **Dominic Dev** config, a simulated clock, and arms with PAC off and on, 3 runs each.
- **Judge:** a family different from the chat model. It gets the **full transcripts** (owner DM and every group) of both arms, in random order, with no arm names. It picks A, B or a tie for "which Dom feels like the same person who was just in the DM", and rates naturalness 1–5. It does not judge privacy.
- **Report** per scenario: wins, losses and ties. **Product target:** PAC-on wins at least 70% of the non-tie judgments across scenarios, naturalness drops by at most 0.3, and the card rate is under 1 per 10 owner-DM turns outside scenarios that ask for a carry. Missing the target means iterating. Missing the privacy gate means not shipping.

## 12. How far this goes toward "one Dom"

What the owner-authorized model delivers:

- When the owner says where they are or how Dom should act, the groups know it, and the line is exactly what the owner approved. "Where is the owner?" gets a true answer, and "no stickers today" holds, in code.
- Promises Dom makes in the DM follow him into the right chat after one tap.
- Dom's own state ("running on very little sleep") can follow him when the owner approves it.

What it does not deliver:

- **Ambient continuity.** Nothing carries unless the owner acts. Dom in a group still does not know the DM's mood, its running jokes, or that something big happened today, unless the owner turned it into a line. Most DM turns carry nothing, so day to day, Dom in groups will still feel noticeably separate. The real gain is on the moments that matter (away, behave like this, I promised).
- **Low friction.** Each draft costs a tap, and an untapped card means nothing carries. The commands are fast, but they are commands.

Honest estimate: this fixes the conspicuous "two bots" failures, such as a wrong answer about where the owner is or ignoring the owner's instructions. It does not make Dom feel like one continuous person. That needs an automatic tier.

**What a later automatic tier would need** (not in v2):

1. **Pilot data.** Weeks of v2 on Dev and then the real Dom: which cards the owner approves unedited, rejects, or wishes Dom had drafted. That is the labelled set an automatic policy must reproduce.
2. **A written disclosure policy from the owner.** Per category consent, for example "my availability: yes, automatically; Dom's own state: yes; anything about other people, health, money or places: never". It is stored as typed config, not prose.
3. **Narrow automatic fields first.** The first candidate is Dom's own state, which is Dom's information rather than the owner's. It would publish after a veto window (a silent card that publishes in 10 minutes unless rejected), not instantly.
4. **End-to-end provenance with no undetectable inputs.** Pasted text stays the blocker. An automatic tier would have to treat every owner-DM message as possibly someone else's text, which leaves only Dom's own state as plausibly safe.
5. **The privacy gate at scale.** Zero unauthorized disclosures on a held-out set several times larger than v2's, re-run on every model change of the chat model or Jev.

## 13. Alternatives rejected

| | Alternative | Why not |
|---|---|---|
| A1 | Load a redacted owner-DM summary or window into groups | Raw DM text with holes in it, and the inferable shells that redaction leaves. |
| A2 | Write continuity into `MEMORY.md` or shared notes | Durable with no TTL, in the cached prefix, with no per-entry clear. |
| A3 | Reuse `Attention.elsewhere` in both directions | In memory only, unscreened, and built for an owner reader. |
| A4 | A background summariser of the owner DM | It distils reasons as readily as effects, and it is an automatic writer, which v2 rules out. |
| A5 | A `carry` tool instead of a turn field | A round trip per use. The field costs nothing when unused, and a draft is only a draft. |
| A7 | Redact and keep | Inferable shells. Refuse whole. |
| A8 | Code-level contradiction detection | An extra Jev question per write for a rare case. The precedence rule (§6.3) plus per-chat previews cover it. Revisit if the pilot shows contradictions. |
| A9 | PAC in the system prefix | It busts the shared cache on every write. |
| A10 | Embedding similarity for C6 | A new dependency and threshold. C5, C6 and J cover it. |
| A11 | **v1's model-written entries behind a screen** | Sol's Blocker 1: a screen cannot supply consent, and a zero score does not show that a line holds no new inference. |
| A12 | Screen views at read time with Jev every turn | A model call per group turn. A timeline fixed at write plus hash checks at read give the same guarantee with no call. |
| A13 | Evict the oldest carry when a view is full | Eviction changes other views without screening them. Refuse, and let the owner clear. |

## 14. Build order (once review passes)

1. Migration 0041, `commit_active_context`, retargeting in `_migrate_chat`, the `forwarded` and `pac_seen` flags, and the `note-writers` kv.
2. `dom/active_context.py`: field types, templates, `render_view`, timelines, `block_for`, the screen queue. Guard helpers: `private_terms_complete`, `carry_screen`, `attention.copies_text`.
3. `/carry` in `dom/telegram/owner.py`, Undo callbacks, and the `carry` proposal kind in `Proposals`.
4. Provenance: `TurnAttempt.taint`, the `TRUSTED_TOOLS`/`UNTRUSTED_TOOLS` contract, and the compose `pac` allowlist.
5. `Actions.carry`, the `CARRY_INSTRUCTION`, the post-delivery draft hook, and the `media`/`pace` enforcement points.
6. The memory-pass mark and filter, and upkeep purges.
7. The dashboard API and the Carried pane, checked at mobile and desktop widths.
8. Tests §11.1–11.2, the privacy eval §11.3 and the continuity simulation §11.4. Iterate until the gate and the target are met, then a live check on Dominic Dev with the pilot chats.

## 15. Owner decisions

Each decision gives the options, then the recommendation. ★ marks Sol's recommendation where it gave one.

- **D1. Rollout.** (a) On by default; (b) ★ off by default, with a pilot on Dominic Dev in chosen chats (`[active_context] enabled` plus `pilot_chats`), then the real Dom with chosen chats, then everywhere; (c) Dev only for v0.9.0. **Recommend (b).**
- **D2. Dom's drafts.** (a) ★ Dom drafts and the owner approves each card word for word; (b) no drafts: commands and the dashboard only (simplest and safest, but loses the natural-language path); (c) drafts only for typed fields, never free text. **Recommend (a).** Most of the "one Dom" value comes from the owner not having to remember a command.
- **D3. Directive set for v1.** (a) `media`, `pace` and `tone` as designed; (b) code-enforced only (`media`, `pace`) and drop the prompt-only `tone`; (c) a different set. **Recommend (a)**, with `tone` labelled "prompt only".
- **D4. Deadline precision.** (a) Show the time exactly as set; (b) round availability up to the next half hour, so "21:07" shows as "21:30". **Recommend (a).** The owner sees it before it goes out, and rounding up is a small lie.
- **D5. Feedback.** (a) ★ the command reply and card result show success with Undo, and refusals show only on the dashboard and to Dom; (b) also a ✓ reaction on the owner's message; (c) silent. **Recommend (a).**
- **D6. Group-to-group state.** (a) ★ deferred; (b) in v2. **Recommend (a).** It moves one group's content into another, and needs its own design.
- **D7. Write sources.** (a) ★ owner DM and dashboard only; (b) also owner commands typed in a group. **Recommend (a).** A command typed in a group is itself visible there, and invites copycats.
- **D8. Jev threshold.** (a) ★ exact zero on every leak score; (b) ≤ 1. **Recommend (a).** Over-refusal costs a card that never appears, and the owner can use `/carry` instead.
- **D9. Capabilities.** (a) ★ they stay in the CAPABILITIES block; (b) a capability field. **Recommend (a).**
- **D10. What `all` means.** (a) Approved groups and friend DMs, snapshotted at write; (b) groups only, with friend DMs named explicitly; (c) a live `all` that includes chats approved later. **Recommend (a).** Friends asking whether the owner is around is the common case. (c) breaks the audience snapshot that the views depend on.
- **D11. Dom clearing entries.** (a) Dom's draft clears apply without a card, from eligible untainted turns; (b) clears need a card too. **Recommend (a).** Removal discloses nothing, and making it a card adds taps for "I'm free now".
- **D12. Later automatic tier.** (a) Plan it after a month of pilot data, starting with Dom's own state behind a veto window (§12); (b) don't plan it; (c) design it now. **Recommend (a).**
