# Dom memory redesign: layered, auditable, entity-based memory

Date: 2026-12-08. Status: design proposal for the owner; docs only, no product code. Checked against `main` at
`1c764759` (`dom/home.py`, `dom/notes.py`, `dom/memory_pass.py`, `dom/memory_import.py`, `dom/memory_doctor.py`,
`dom/memory_edit.py`, `dom/memory_checkup.py`, `dom/memory_export.py`, `dom/knowledge.py`, `dom/journal_archive.py`,
`dom/prompt.py`, `dom/dispatch.py`, `dom/tools.py`, `dom/web/api_memory.py`, `web/src/routes/Memory.svelte`).

**Builds on top of:**
- **#249** (memory pass safety fixes: scoped forget vouching, staged all-or-nothing tidy-up, bullet normalisation and
  exact de-duplication).
- **#254** (import retry fixes: failed organizer calls charge an error counter instead of fact attempts, shrinking
  batches with backoff, retries carry the previous failure reason, upgrade frees stuck and held facts).
- **#211** (Dom's inner life: `memory/INTERESTS.md` written only by the nightly journal, shown read-only with
  **Remove** only, and no owner-seeded interests).
- **Cross-chat step 2a** (the optional `mind` key emitted by `dom/memory_pass.py`, which merges before this redesign).
- **The v0.10 ordering rules**: lands last, as its own release after v0.10.0, because it changes how existing memory is
  stored and requires its own migration and recovery check.

**Fixed owner decisions (8 Dec 2026):**
1. **Auditable self-demotion:** Dom may move facts out of *Always in mind* on his own, as long as every move is logged
   with its reason and can be undone. If the owner undoes a move, Dom asks before moving that fact again.
2. **Scoped visibility defaults:** Who can see a fact defaults per person and per group, with a per-fact override.
3. **Dom's feelings kept apart:** Dom's feelings about people live on his own page only, never as facts about that
   person, with a read-only link from the person's page.

---

## Owner summary (one page)

**Why redesign.** Memory today stores everything in small, character-capped Markdown files (`USER.md` at 1,375 chars,
`NOTES.md` at 2,200 chars) that double as the always-loaded prompt. That creates five structural problems:

1. **The store is the prompt.** Remembering something new forces Dom to compress or drop something old.
2. **Facts have no identity.** A fact is a line of prose matched by substring, with no id, speaker, source message,
   subject, kind, or history. Safety relies on regex heuristics that block valid updates and let bad edits slip through.
3. **Four uncoordinated writers.** The memory pass, import organizer, memory doctor, and dashboard each enforce
   different rules with no shared transaction.
4. **Facts cannot be updated where they live.** The owner-DM memory pass only reads and writes `USER.md` and
   `NOTES.md`, so owner updates in DM cannot correct facts stored on people, place, project, or goal notes.
5. **Failure has nowhere to go.** Facts that do not fit get dropped, stuck imports wait indefinitely, and Dom's own
   journal or replies can bleed into facts about the owner because nothing tracks who said what.

**What changes for you.**

| Layer | What lives here | Size / cost | Who writes & when read |
|---|---|---|---|
| **Always in mind** | High-value facts read on every turn in allowed chats | Soft token budget (default 2,000 tokens). Never "full": Dom moves least-used facts down a layer with a logged reason. | Dom after chats, imports, and you. Read on every reply. |
| **Recalled when needed** | One canonical page per person, group, place, project, or goal; each fact lives in one place and links elsewhere | Unbounded | Dom after chats, imports, and you. Loaded for the active chat/participants and searched on demand. |
| **Archive** | The untouched, dated `messages` log every fact points back to, plus facts moved to *Archive only* | Unbounded, append-only | Appended as messages arrive; never rewritten. Searched when looking back. |

**Kept apart: Dom's own life.** Dom's persona (`SOUL.md`), life sheet (`WORLD.md`), interests (`INTERESTS.md`,
read-only with Remove only), own-work projects, journal, and feelings about people live on his own page. They shape
his voice, never appear as facts about you or anyone else, and never surface in person searches.

**What is not memory.** Reminders, scheduled jobs, and desktop tasks live in their own tables and live prompt blocks.
Memory pages link to them instead of copying live state into notes.

**Full auditability and Undo.** Every memory pass, import batch, automatic demotion, or owner edit commits as one
atomic change unit. You can inspect every op, undo an entire pass or a single demotion in one tap, and resolve
disputes or unfiled items in a single **Inbox**. Nothing is deleted unless you explicitly choose **Forget**.

---

## 1. Goals and non-goals

### Goals

- **Eliminate "memory full" and destructive consolidation.** Move from hard character caps on flat files to three
  layers (always-in-mind, entity pages, archive) where overflow demotes rather than deletes.
- **Give every fact first-class identity and provenance.** Every fact has a stable ID, canonical subject entity, voice
  (`said` vs `inferred`), speaker, source message link(s), kind (`fact`, `preference`, `plan`, `event`), status
  (`current`, `replaced`, `past`, `disputed`), layer (`hot`, `warm`, `cold`), visibility, demotion policy, and full
  change history.
- **One transactional write engine.** All writers (`memory_pass`, `memory_import`, `memory_doctor`, `memory_edit`,
  dashboard actions, date aging) go through one commit path with atomic change units and reversibility.
- **Enforce attribution and privacy in code.** Stop journal-to-owner leakage by requiring human message provenance for
  `said` facts, segregating Dom's own life structurally, and enforcing per-entity defaults + per-fact visibility
  overrides with a hard privacy floor.
- **Update facts where they live.** Allow the owner-DM memory pass to read and update existing entity pages directly
  (routing contradictions to the Inbox rather than duplicating facts in `NOTES.md`).
- **Replace stuck imports with per-fact filing and a unified Inbox.** One ambiguous or failing fact never stalls a
  batch; provider outages read as *waiting* with a retry time; duplicates and contradictions share one side-by-side
  dispute flow.
- **Make the dashboard self-explanatory.** Adopt the layered mockup direction with plain language, display-time "About
  this page" banners, voice markers, mobile-friendly navigation, and one-tap Undo.

### Non-goals

- **Rewriting live operational state.** Reminders (`dom/reminders.py`), scheduled jobs, and desktop tasks keep their
  existing tables, tools, and dashboard pages. This spec only ensures they are never stored as memory facts and links
  to them from Memory pages.
- **Changing ownership of Dom's prose identity files.** `SOUL.md`, `WORLD.md`, `INTERESTS.md` (per #211), `HABITS.md`,
  `LOCAL.md`, and the Markdown journals remain Markdown files with their existing writers.
- **Multi-user or guest memory dashboards.** The Memory dashboard remains owner-only behind existing dashboard auth.
- **Replacing Telegram as the chat archive.** The `messages` table stays the source of message history; the redesign
  points facts to `messages.id` and adds only an opt-in search-exclusion flag for Forget.
- **Shipping inside v0.10.0.** Per the v0.10 ordering plan, this redesign ships as its own dedicated release once the
  v0.10.0 stacks, inner life (#211), and cross-chat 2a have landed.

---

## 2. Architecture and data model

### 2.1 Package layout and storage boundary

Following the v0.10 ordering plan's shared-file rules:
- All new memory logic and SQLite access live in a new package `dom/memory/`:
  - `dom/memory/db.py`: free functions over an open `sqlite3.Connection` inside `Store._tx` (matching
    `dom/active_context/db.py`). `dom/store/store.py` gains **only** the single `MIGRATIONS` entry.
  - `dom/memory/engine.py`: the single transactional commit path (`commit_unit`, `undo_unit`, `undo_demotion`,
    `forget_fact`), invariant checks, and event logging.
  - `dom/memory/visibility.py`: effective visibility resolution (`visible_in`), privacy-floor enforcement, and
    widening checks.
  - `dom/memory/demotion.py`: token-budget accounting, date aging (`plan` -> `past`), auto-demotion scoring, and
    `demote_policy='ask'` inbox requests.
  - `dom/memory/prompt.py`: deterministic prompt rendering for `<always_in_mind>`, `<context_pages>`, and
    `<memory_changed>` diffs.
  - `dom/memory/recall.py`: turn-time retrieval over `warm` facts and entity links (called from one hook in
    `dom/dispatch.py`).
  - `dom/memory/migrate.py`: idempotent one-time migration from legacy Markdown notes and `kv` import/doctor state.
- Uses the shared owner-local time helper (`owner_now`, `owner_today`) and `dom/fsutil.py: write_atomic` from commit 1
  (ordering plan §8).

**What lives in SQLite vs Markdown on disk:**

| Artifact | Storage | Reason |
|---|---|---|
| Structured facts, entities, links, change units, audit events, Inbox items, Dom's feelings pointers | SQLite (`state.db`) | Requires stable IDs, cross-entity links, atomic multi-op transactions, indexed visibility filtering, and exact Undo. |
| `SOUL.md`, `memory/WORLD.md`, `memory/HABITS.md`, `memory/LOCAL.md` | Markdown on disk | Curated prose documents with existing workflows (`SoulChat`, `world_change`, read-only habits, local pack). |
| `memory/INTERESTS.md` | Markdown on disk | Owned exclusively by the nightly journal writer (#211); read-only + Remove only in the dashboard. |
| `memory/JOURNAL.md`, `private/JOURNAL.md`, `*/journal/*` | Markdown on disk | Append-only diary prose and rolling summaries (`dom/journal_archive.py`). |
| Human-readable backup / export | Generated on demand | `dom/memory_export.py` renders every entity page and *Always in mind* to clean Markdown plus `facts.json` inside the export zip, avoiding dual-write drift on disk. |

### 2.2 Schema and migration

> **Migration numbering (ordering plan §6):** This migration **does not claim a number here**. It takes the next free
> migration number from the main thread immediately before Slice 1 merges, and sets its filename, `PRAGMA user_version`,
> and `dom/store/store.py` `MIGRATIONS` line at that time.

#### `memory_entities`
One row per canonical page: the owner, each person, each group, and each durable place, project, goal, or topic.

| Column | Type / constraints | Purpose |
|---|---|---|
| `id` | `INTEGER PRIMARY KEY` | Internal numeric ID (exposed via existing `public_id` pattern on the API). |
| `kind` | `TEXT NOT NULL CHECK(kind IN ('owner','person','group','place','project','goal','topic'))` | Entity type. |
| `entity_key` | `TEXT NOT NULL` | Stable key: `'owner'`, Telegram user ID as text (or `'handle_<h>'` / `'named_<slug>'` for people without a Telegram ID yet), group chat ID as text, or kebab-case slug. `UNIQUE(kind, entity_key)`. |
| `label` | `TEXT NOT NULL` | Display name (synced with `people_identities.preferred_name` / `display_name` and `chats` title where applicable). |
| `telegram_user_id` | `INTEGER` | Nullable; links a `person` or `owner` entity to `people_identities`. |
| `telegram_chat_id` | `TEXT` | Nullable; links a `group` (or friend DM) entity to `chats.chat_id`. |
| `default_visibility` | `TEXT NOT NULL` | Default audience for facts on this page: `'owner_dm'`, `'source_chat'`, `'this_group'`, or `'any'` (Owner decision 2; §7.1). |
| `merged_into_id` | `INTEGER REFERENCES memory_entities(id)` | Nullable; supports merging duplicate person/topic pages without breaking historical links. |
| `created_at`, `updated_at` | `TEXT NOT NULL` | UTC ISO-8601 timestamps. |

#### `memory_facts`
One row per canonical fact. Never holds Dom's own feelings, journal entries, or interests.

| Column | Type / constraints | Purpose |
|---|---|---|
| `id` | `INTEGER PRIMARY KEY` | Stable fact ID. |
| `about_entity_id` | `INTEGER NOT NULL REFERENCES memory_entities(id)` | The one canonical page this fact lives on. |
| `text` | `TEXT NOT NULL` | Standalone plain-language statement (no Markdown bullets, no brace tags). |
| `voice` | `TEXT NOT NULL CHECK(voice IN ('said','inferred'))` | `'said'` (stated by a human, imported, or entered by the owner) or `'inferred'` (pattern Dom noticed across messages). |
| `said_by_entity_id` | `INTEGER REFERENCES memory_entities(id)` | Who said it (nullable for legacy migrated lines with unknown speaker or owner imports). |
| `source_chat_id` | `TEXT` | Chat where Dom learned it (`NULL` for dashboard/import/migrated untagged lines). |
| `source_kind` | `TEXT NOT NULL CHECK(source_kind IN ('chat','import','owner','migration'))` | Origin channel. |
| `kind` | `TEXT NOT NULL CHECK(kind IN ('fact','preference','plan','event'))` | Drives timeline rendering and date aging. |
| `status` | `TEXT NOT NULL CHECK(status IN ('current','replaced','past','disputed'))` | Current lifecycle state. |
| `layer` | `TEXT NOT NULL CHECK(layer IN ('hot','warm','cold'))` | `'hot'` = Always in mind, `'warm'` = Recalled when needed, `'cold'` = Archive only. |
| `demote_policy` | `TEXT NOT NULL DEFAULT 'auto' CHECK(demote_policy IN ('auto','ask','locked'))` | `'auto'`: Dom may demote with audit log; `'ask'`: set automatically when owner undoes a demotion (Owner decision 1) or for migrated owner pins; `'locked'`: reserved for explicit owner lock if ever needed. |
| `demote_ask_snoozed_until` | `TEXT` | Optional UTC timestamp; prevents re-asking in the Inbox immediately after the owner chooses *Keep in mind* on a demote request. |
| `visibility_override` | `TEXT` | Nullable per-fact override (`'owner_dm'`, `'chat:<id>'`, `'any'`). When `NULL`, resolved from entity default + privacy floor (§7.1). |
| `confirmed_by_owner` | `INTEGER NOT NULL DEFAULT 0 CHECK(confirmed_by_owner IN (0,1))` | Set when the owner clicks **Confirm** or edits the fact directly; new conflicting messages route to Inbox `disputed` instead of silently overwriting. |
| `valid_from` | `TEXT` | Optional ISO date/month (`YYYY-MM` or `YYYY-MM-DD`) replacing inline `(as of ...)`. |
| `valid_until` | `TEXT` | Optional ISO date (`YYYY-MM-DD`) replacing inline `(until ...)` and driving automatic `plan` -> `past` aging. |
| `event_date` | `TEXT` | Optional ISO date/month for timeline ordering on Plans & events. |
| `superseded_by_fact_id` | `INTEGER REFERENCES memory_facts(id)` | Set when `status = 'replaced'`, linking old wording to the newer fact. |
| `last_used_at` | `TEXT` | Updated when recalled, confirmed, or corroborated; drives auto-demotion ordering. |
| `use_count` | `INTEGER NOT NULL DEFAULT 0` | Corroboration / recall count. |
| `content_hash` | `TEXT NOT NULL` | SHA-256 of normalised `text`, shared with `knowledge_vectors` so edits reuse unchanged vectors. |
| `created_at`, `updated_at` | `TEXT NOT NULL` | UTC ISO-8601 timestamps. |

Indexes: `(layer, status)`, `(about_entity_id, status, layer)`, `(status, valid_until)`, `(source_chat_id)`,
`(content_hash)`.

#### `memory_fact_sources`
Links each fact to one or more backing `messages.id` rows (or import batch metadata).

| Column | Type / constraints | Purpose |
|---|---|---|
| `id` | `INTEGER PRIMARY KEY` | Row ID. |
| `fact_id` | `INTEGER NOT NULL REFERENCES memory_facts(id) ON DELETE CASCADE` | Owning fact. |
| `message_id` | `INTEGER` | Nullable `messages.id` (checked against `messages` at write time; `NULL` for dashboard/import/legacy rows). |
| `import_batch_id` | `TEXT` | Nullable batch identifier for imported facts. |
| `excerpt` | `TEXT NOT NULL DEFAULT ''` | Short display excerpt cached when no `messages` row exists (e.g. an import line label); for chat messages, rendered live from `messages` so deleted/hidden messages are respected. |
| `noted_at` | `TEXT NOT NULL` | When this source corroborated the fact. |

#### `memory_fact_links`
Cross-entity references so a fact lives on one page (`about_entity_id`) and appears under *Linked from other pages* on
other entities (e.g. a climbing-partner fact living on the owner's page and linked on a friend's page, or a farewell
climb living on a friend's page and linked on the climbing group's page).

| Column | Type / constraints | Purpose |
|---|---|---|
| `fact_id` | `INTEGER NOT NULL REFERENCES memory_facts(id) ON DELETE CASCADE` | Canonical fact. |
| `entity_id` | `INTEGER NOT NULL REFERENCES memory_entities(id) ON DELETE CASCADE` | Linked entity. |
| `PRIMARY KEY(fact_id, entity_id)` | | |

#### `memory_change_units` and `memory_events`
The atomic audit log backing **Recent changes**, per-fact **History**, and **Undo** (§6).

`memory_change_units`:
- `id INTEGER PRIMARY KEY`
- `actor TEXT NOT NULL CHECK(actor IN ('memory_pass','import','auto_demote','date_age','owner','doctor','migration','undo'))`
- `chat_id TEXT` (chat that triggered a pass, if any)
- `label TEXT NOT NULL` (plain summary, e.g. `"After your DM"`, `"Import: notes export"`, `"Nightly upkeep"`)
- `reason TEXT NOT NULL DEFAULT ''`
- `undone_by_unit_id INTEGER REFERENCES memory_change_units(id)` (non-null once undone)
- `created_at TEXT NOT NULL`

`memory_events`:
- `id INTEGER PRIMARY KEY`
- `unit_id INTEGER NOT NULL REFERENCES memory_change_units(id) ON DELETE CASCADE`
- `seq INTEGER NOT NULL` (order within the unit; Undo replays in descending `seq`)
- `fact_id INTEGER` (nullable if the fact was later hard-forgotten or the op targeted an entity/inbox row)
- `entity_id INTEGER` (nullable; for entity-level changes such as default visibility)
- `op TEXT NOT NULL CHECK(op IN ('add','correct','replace','merge','demote','promote','move_entity','confirm','set_visibility','set_default_visibility','age_out','dispute','resolve_dispute','forget','inbox_create','inbox_resolve'))`
- `summary TEXT NOT NULL` (human-readable one-liner for History & Recent changes; scrubbed to `"Forgotten fact"` on hard Forget)
- `reason TEXT NOT NULL DEFAULT ''`
- `before_json TEXT` (exact row snapshot before the op; cleared for forgotten facts)
- `after_json TEXT` (exact row snapshot after the op; cleared for forgotten facts)
- `created_at TEXT NOT NULL`

#### `memory_inbox`
One unified queue for everything Dom could not place cleanly on his own.

| Column | Type / constraints | Purpose |
|---|---|---|
| `id` | `INTEGER PRIMARY KEY` | Queue item ID. |
| `kind` | `TEXT NOT NULL CHECK(kind IN ('disputed','unfiled','import_fact','demote_ask','journal_check'))` | Filter tab in Inbox. |
| `state` | `TEXT NOT NULL CHECK(state IN ('needs_owner','waiting','refused','resolved','dismissed'))` | `'waiting'` = retrying automatically after model outage; `'needs_owner'` = actionable now; `'refused'` = blocked by secret/policy check. |
| `import_batch_id` | `TEXT` | Groups per-fact import rows under one progress card. |
| `target_fact_id` | `INTEGER REFERENCES memory_facts(id) ON DELETE SET NULL` | Existing fact for `'disputed'` or `'demote_ask'`. |
| `candidate_entity_id` | `INTEGER REFERENCES memory_entities(id) ON DELETE SET NULL` | Suggested entity page, if any. |
| `proposed_text` | `TEXT NOT NULL` | Candidate statement (redacted preview only for secret-refused import lines). |
| `payload_json` | `TEXT NOT NULL DEFAULT '{}'` | Structured metadata: `voice`, `said_by_entity_id`, `source_chat_id`, `source_msg_id`, `kind`, `event_date`, `valid_until`, candidate choices for ambiguous subjects, `last_reason`. |
| `reason` | `TEXT NOT NULL` | Plain-language explanation shown on the card ("Dom couldn't tell who 'she' is", "The model provider didn't respond", "Looks like a password or PIN"). |
| `attempts` | `INTEGER NOT NULL DEFAULT 0` | Real organizer placement attempts (separate from provider `errors`, building on #254). |
| `errors` | `INTEGER NOT NULL DEFAULT 0` | Consecutive provider/parse errors. |
| `retry_at` | `TEXT` | Next automatic retry timestamp when `state = 'waiting'`. |
| `resolved_unit_id` | `INTEGER REFERENCES memory_change_units(id)` | Links resolution to the audit unit that settled it. |
| `created_at`, `updated_at` | `TEXT NOT NULL` | UTC ISO-8601 timestamps. |

#### `dom_reflections`
Holds Dom's own feelings and impressions about people or groups, strictly owned by Dom's own page (Owner decision 3).

| Column | Type / constraints | Purpose |
|---|---|---|
| `id` | `INTEGER PRIMARY KEY` | Entry ID. |
| `about_entity_id` | `INTEGER REFERENCES memory_entities(id) ON DELETE SET NULL` | Read-only back-pointer so a person or group page can show a read-only link ("From Dom's own page"). |
| `text` | `TEXT NOT NULL` | Short first-person feeling or impression. |
| `journal_file` | `TEXT NOT NULL DEFAULT ''` | Source journal file (e.g. `memory/JOURNAL.md` or `private/JOURNAL.md`). |
| `journal_date` | `TEXT NOT NULL DEFAULT ''` | Entry date (`YYYY-MM-DD`). |
| `removed` | `INTEGER NOT NULL DEFAULT 0 CHECK(removed IN (0,1))` | Soft-removed by the owner from Dom's page. |
| `created_at` | `TEXT NOT NULL` | UTC ISO-8601 timestamp. |

**Invariant:** No query serving person/group facts, `<always_in_mind>`, `<context_pages>`, or `<recalled_memory>` ever
reads `dom_reflections`.

#### Supporting columns on existing tables
- `messages`: add `excluded_from_memory INTEGER NOT NULL DEFAULT 0 CHECK(excluded_from_memory IN (0, 1))` so the opt-in
  "Also remove from archive search" checkbox on **Forget** hides a source message from Dom's search/knowledge index
  without altering Telegram history or breaking message foreign keys.
- `knowledge_facts`: add `memory_fact_id INTEGER` (nullable FK/index to `memory_facts.id`) and `sender_role TEXT NOT
  NULL DEFAULT ''` (for message rows, `'user'` vs `'assistant'`), so structured facts are indexed directly from SQLite
  with zero `.md` re-parsing, and Dom's own replies in `messages` are never returned as user facts.

---

## 3. Migrating existing data (and recovery)

Because this redesign changes how live memory is stored, the upgrade must be **lossless, idempotent, inspectable, and
reversible**.

### 3.1 Pre-migration backup and dry run

1. **CLI dry run (`dom memory migrate --dry-run`):** Reads `DOM_HOME` and `state.db` read-only and prints a full count
   report: legacy notes found, bullets parsed, entities to create, core pins found, former lines found, staged/disputed
   imports to convert, and any unparseable non-bullet prose lines that need review.
2. **Untouched archive copy on real run:** Before writing any migrated rows, `dom/memory/migrate.py` copies every legacy
   note file (`private/USER.md`, `private/NOTES.md`, `memory/MEMORY.md`, `memory/people/*.md`, `memory/chats/*.md`,
   `memory/places/*.md`, `memory/projects/*.md`, `memory/goals/*.md`, and all `*.former.md`) into
   `memory/_pre_redesign_backup/<timestamp>/` using atomic writes (preserving `0600` permissions for private files).
   Those backup files are excluded from live indexing and never modified.
3. **One atomic migration unit:** The entire migration runs inside one SQLite transaction (`BEGIN IMMEDIATE`) and logs
   a single `memory_change_units` row with `actor = 'migration'`, plus sets `kv['memory:migrated_v2'] = <timestamp>` so
   restarts never re-run it.

### 3.2 Exact mapping from legacy data

| Legacy source | Migrated destination | Layer & policy | Visibility |
|---|---|---|---|
| `private/USER.md` bullets | `memory_facts` on `owner` entity | `layer='hot'`; `demote_policy='ask'` if `{core owner ...}` else `'auto'` | `visibility_override='owner_dm'` (matches `owner` default) |
| `private/NOTES.md` bullets | `memory_facts` on `owner` entity (plus `memory_fact_links` for any `{entities ...}` tags) | `layer='hot'` if `{core ...}` or within initial hot budget; overflow placed in `layer='warm'` (never dropped!) | `visibility_override='owner_dm'` |
| `memory/MEMORY.md` bullets | `memory_facts` on `owner` or `topic:general` (lines clearly about Dom's own life go to `dom_reflections` only if explicitly under an "About Dom" heading; otherwise kept as `fact` with `source_kind='migration'` so nothing is silently hidden) | `layer='hot'` if untagged/`{any}` and within shared hot budget, else `'warm'` | `'any'` if untagged/`{any}`, else `chat:<id>` if chat-tagged |
| `memory/people/<id>.md` | `memory_entities(kind='person')` + `memory_facts` | `layer='hot'` if `{core ...}`, else `'warm'` | `{any}` -> `'any'`; `{chat <id>}` -> `chat:<id>`; untagged -> inherits person default (`'source_chat'` / `'any'` for legacy untagged lines, preserving current visibility) |
| `memory/chats/<id>.md` | `memory_entities(kind='group')` (for group IDs) or linked to the person/owner entity (for DM IDs) + `memory_facts` | `layer='hot'` if `{core ...}`, else `'warm'` | `chat:<id>` (never widened) |
| `memory/places\|projects\|goals/<slug>.md` | `memory_entities(kind='place'\|'project'\|'goal')` + `memory_facts` | `layer='warm'` (`'hot'` if `{core ...}`) | `{any}` -> `'any'`; `{chat <id>}` -> `chat:<id>`; untagged -> `'owner_dm'` (preserving `notes.ENTITY_NOTE` owner-only rule!) |
| `*.former.md` lines marked `archived` (made room on place/project/goal notes) | `memory_facts` on the same entity | `layer='warm'`, `status='current'` (they were never outdated, only overflowed!) | Same visibility rules as their parent note |
| `*.former.md` lines marked `replaced` / `removed` / `expired` | `memory_facts` on the same entity | `layer='cold'`, `status='replaced'` or `'past'` | Same visibility rules as their parent note |
| `{core owner YYYY-MM-DD}` | `confirmed_by_owner=1`, `layer='hot'`, `demote_policy='ask'` | Preserves owner pin semantics | Unchanged |
| `{core dom YYYY-MM-DD: why}` | `layer='hot'`, `demote_policy='auto'` (with original `why` preserved in initial migration event) | Auditable auto-demotion | Unchanged |
| `(as of YYYY-MM)` / `(until YYYY-MM-DD)` | Parsed into `valid_from` / `valid_until`; `kind='plan'` when `valid_until` is set; if `valid_until < owner_today`, `status='past'`, `layer='warm'` | Clean date aging | Unchanged |
| Non-bullet prose lines in notes (e.g. from earlier bugs) | Parked in `memory_inbox(kind='unfiled')` with the source file name | Nothing silently lost | `owner_dm` |
| `kv['import:staged']` (waiting, held, stuck, disputed) | `memory_inbox(kind='import_fact')` (or `kind='disputed'` for disputed entries), keeping `reason`, `attempts`, `errors`, `retry_at` from #254 | Resumes cleanly on next downtime | `owner_dm` |
| `kv['memory-doctor']` `seen` dates | Backfills `memory_facts.created_at` / `last_used_at` where a matching `seen_key` exists | Accurate age for demotion | — |
| Pending `memory_edit` proposals & doctor dated-plan questions | Converted into `memory_inbox(kind='disputed'\|'unfiled')` or left settleable during transition | Zero lost pending reviews | `owner_dm` |
| `SOUL.md`, `WORLD.md`, `INTERESTS.md`, `HABITS.md`, `LOCAL.md`, journals | **Untouched on disk** | Keeps existing writers | Existing scopes |

### 3.3 Recovery and rollback

- **Rollback to prior release:** Because the migration is purely additive in SQLite (new tables + nullable/defaulted
  columns) and leaves an untouched backup of every Markdown note file, rolling back with `dom deploy` to the previous
  release tag restores the old code cleanly; copying `memory/_pre_redesign_backup/<timestamp>/*` back restores the exact
  pre-migration notes if needed.
- **Export parity:** `dom/memory_export.py` continues to produce a single zip containing `SOUL.md`, `WORLD.md`,
  `INTERESTS.md`, `HABITS.md`, `LOCAL.md`, journals, skills, and presets, **plus** generated Markdown files under
  `memory/pages/` (`always-in-mind.md`, `people/<slug>.md`, `groups/<slug>.md`, `topics/<slug>.md`) and
  `memory/facts.json` so the owner always has a readable, portable copy of everything Dom remembers.

---

## 4. Dashboard pages

The dashboard follows the approved layered mockup direction: calm typography, clear visual separation between human
facts, Dom's inferences, and Dom's own life, display-time "About this page" banners (explaining what the view is, who
writes it, when Dom reads it, and whether owner edits stick), and responsive desktop + phone navigation.

### 4.1 Navigation and routes

Within the existing **Library** destination (`web/src/lib/nav.ts`), Memory gets a dedicated left rail on desktop (and a
4-tab bottom bar on phone: *Overview*, *People*, *Inbox*, *Dom*):

| Route | View | Notes |
|---|---|---|
| `/app/memory` | **Overview** | The three-layer depth view, live *Always in mind* list, recent auto-demotions with **Keep in mind**, and atomic **Recent changes**. |
| `/app/memory/inbox` | **Inbox** | Unified queue with count badge (replaces `/app/memory/review`, which redirects here). |
| `/app/memory/people` | **People & groups** | Directory of all people, groups, places, projects, and goals, with fact counts and quick links. |
| `/app/memory/entity/:id` | **Entity page** | Canonical page for You, a person, a group, or a place/project/goal/topic. |
| `/app/memory/dom` | **Dom's own life** | Kept-apart purple surface for `SOUL.md`, `WORLD.md` + places, `INTERESTS.md` (read-only + Remove), own work, journal, and feelings about people. Replaces `/app/memory/world` (redirected; see Open Decision 5). |

Old deep links (`/app/memory?file=...`, `/app/memory/review?proposal=...`, `/app/memory/world`) redirect smoothly so
existing Telegram card links and bookmarks keep working.

### 4.2 Visual language and voice markers

Every fact row displays a distinct shape + colour marker (never colour alone, for accessibility):
- **Someone said it (`said`):** solid teal speech-bubble marker. Meta shows speaker, chat, and date.
- **Dom inferred it (`inferred`):** dashed amber circle + dashed card border. Meta shows "Dom inferred" and evidence
  count.
- **Dom's own (`dom_own`):** solid purple rotated diamond + tinted purple card. Appears **only** on *Dom's own life*
  and as read-only linked cards in the separate "What Dom feels about <person>" section on a person's page.

Status chips: *Current* (subtle green dot), *Replaced* (muted strikethrough, links to newer fact), *Past* (muted, aged
out cleanly), *Disputed* (alert tint, links to Inbox), *Not filed* (amber tint).

### 4.3 Page-by-page breakdown

#### 1. Overview (`/app/memory`)
- **Header & voice legend:** Plain one-sentence explanation: memory never fills up; when *Always in mind* gets long,
  Dom moves the least-used facts down a layer and logs it here; nothing is deleted unless you choose Forget.
- **Layer depth stack (left column):**
  1. **Always in mind** (`hot`): count of facts, soft token budget bar (e.g. `1,140 of 2,000 tokens`), written-by / read
     / edits-stick summary.
  2. **Recalled when needed** (`warm`): total facts across N pages, quick-jump pills for top entities, written-by / read
     / edits-stick summary ("Your edits stick; if a new message disagrees, it goes to your Inbox instead of
     overwriting").
  3. **Archive** (`cold` + `messages`): message count since start date, written-by / read / edits-stick summary.
- **Aside cards (right column):**
  1. **Dom's own life** (purple card): counts of journal entries, interests, and active own-work items + link to
     `/app/memory/dom`.
  2. **Waiting for you**: counts by Inbox kind (Disputed, Not filed, Imports, Ask to demote) + link to Inbox.
  3. **Not memory**: links straight to `/app/work/reminders` (upcoming count), `/app/work/jobs` (active count), and
     `/app/work` (running tasks) — reinforcing that live state is not stored as memory notes.
- **In mind right now:** Preview of top `hot` facts (expandable to all) + inline **auto-demotion notices** for recent
  moves out of *Always in mind*, each showing the fact, target page, Dom's reason, and a one-tap **Keep in mind** button
  (which undoes the move and flips `demote_policy = 'ask'`).
- **Recent changes:** Expandable accordion of `memory_change_units` (newest first). Each unit shows who/what triggered
  it, timestamp, op tallies (`2 added`, `1 merged`, `1 moved down`), each individual op, and **Undo all** (or **Undo
  import**).

#### 2. Entity pages (`/app/memory/entity/:id`)
- **Header:** Avatar/initials, name, short summary (e.g. friend/group metadata, member count), **Default visibility**
  control (Owner decision 2: e.g. *Only your DM*, *Where it was said*, *This group*, *Anywhere*), **Add a fact**, and
  **Merge with…** (for merging duplicate people/topics).
- **"About this page" banner:** Explains when Dom reads this page and the privacy guarantee for DM-origin facts.
- **Main column:**
  - *Always in mind* facts belonging to this entity (if any).
  - *About <entity>* (`warm` current + disputed + toggleable replaced facts).
  - *Plans and events*: chronological timeline cards (date badge + fact row) separating upcoming plans from *Past*
    plans/events that aged out automatically.
  - On **Person pages**: a clearly separated, read-only section **What Dom feels about <name>** ("From Dom's own page.
    Not a fact about them.") rendering read-only purple link cards into `/app/memory/dom` (Owner decision 3). No
    confirm/edit-as-fact buttons here.
  - On **Group pages**: *Recent facts about members* (linked from each member's page, editable in one place) and a
    *What stays out of this group* banner showing the count of DM-only facts about group members that Dom holds back,
    with a "See which" filter.
- **Sidebar:** *Seen in* (chats/groups), *Linked from other pages*, *Needs you* (open Inbox items mentioning this
  entity), and *Not memory* (upcoming reminders mentioning this entity).

#### 3. Fact detail drawer
Slides over from the right on desktop (bottom sheet on phone) whenever any fact row is clicked:
- Statement + voice marker + plain attribution line ("Said by <person>" or "Dom inferred this from N messages").
- **Source card:** Chat name, date, excerpt, and link to open the message in Talk/archive (or "See all N messages" for
  inferred facts).
- **Properties grid:** About (link to entity page), Kind, Status (with link to newer fact if *Replaced*, or Inbox if
  *Disputed*), Layer, and **Who can see** dropdown (per-fact visibility override, disabled on `dom_own` items; shows
  "(Default)" vs "(Override)").
- **Actions:**
  - **Confirm:** Sets `confirmed_by_owner = 1`, records an owner change unit; Dom will not overwrite it on conflicting
    messages.
  - **Correct:** Inline editor; saves updated wording as one change unit and keeps the previous wording in History.
  - **Move:** Popover menu to move between *Always in mind*, *<Entity>'s page*, *Another entity's page…* (re-file
    misfiled facts), or *Archive only*.
  - **Forget:** Opens the explicit confirmation dialog (§6.4).
- **History timeline:** Ordered list of every `memory_events` entry for this fact, highlighting owner actions and
  linking each automatic change back to its parent change unit.

#### 4. Inbox (`/app/memory/inbox`)
- **Filter pills:** Everything, Disputed, Not filed, Imports, Ask to demote (plus Journal checks if enabled; Open
  Decision 4).
- **Disputed cards:** Side-by-side comparison (*Dom has* vs *New*, each with speaker, chat, date, and source link) and
  three actions: **Same thing** (link source), **Add as new**, **Replace with new** (keeps old as *Replaced*).
- **Not filed cards:** Shows the candidate statement, plain reason (unknown person, ambiguous pronoun, refused op), and
  one-tap contextual resolutions (e.g. *Create a page for X*, *File on <group>*, *Pick person*, *Forget*).
- **Import cards:** One card per import batch with a segmented progress bar (*filed*, *waiting*, *refused*, *needs
  you*), plus per-fact rows:
  - Provider outages display as **Waiting** with the scheduled retry time (`Retrying at HH:MM`), never "failed".
  - Secret/PIN lines display as **Refused** with plain reason and **Remove**.
  - Potential duplicates open the same side-by-side dispute resolution.
  - Existing import upload/paste sheet and export-prompt copy button stay reachable from Overview and Inbox.
- **Ask to demote cards (Owner decision 1):** Shown only when *Always in mind* exceeds budget and a candidate has
  `demote_policy = 'ask'`. Actions: **Move to <page>** or **Keep in mind** (snoozes asking again).

#### 5. Dom's own life (`/app/memory/dom`)
Visually distinguished with a purple accent and a persistent "Kept apart" banner:
- **Who he is:** `SOUL.md` summary + Edit / existing `SoulChat` conversation.
- **Life sheet & places:** `WORLD.md` (with existing pinned-hand-edit behavior and last-change reason) and place
  reference photos (folded from `/app/memory/world`).
- **Interests and opinions:** Renders `memory/INTERESTS.md` **read-only with Remove as the only action** (strictly
  honoring #211's one-writer rule — no add, edit, or pin).
- **Working on:** Read-only summary of Dom's active own-work projects/tasks linking to `/app/work/own-work`.
- **Feelings about people:** Lists `dom_reflections` entries (with read-only link to the person/group page and a
  **Remove** button). This is the **only** place feelings about people are stored or managed (Owner decision 3).
- **Journal:** Public and private journal entries, newest first, with a clear note on any entry that generated a
  read-only feeling link.

### 4.4 API surface

All new JSON routes live in `dom/web/api_memory.py` (which already exports `GUARDED_GETS` and `JSON_POSTS` into
`dom/web/app.py`, requiring **zero** edits to `dom/web/app.py`). Frontend types and fetch calls live in a new
`web/src/lib/memory-api.ts` importing the shared fetch helper (zero edits to `web/src/lib/api.ts`, per ordering plan
§5).

- `GET /api/memory/overview`: layer stats, token budget usage, top `hot` facts, recent auto-demotions, recent change
  units, inbox counts, and "Not memory" live counts.
- `GET /api/memory/entities` and `GET /api/memory/entities/{id}`: directory and single entity page payload (facts,
  plans, linked facts, read-only feelings links, held-back count for groups, default visibility).
- `GET /api/memory/facts/{id}`: fact detail, source excerpts, effective visibility, history timeline.
- `POST /api/memory/facts/{id}/action`: `confirm`, `correct`, `move` (layer or entity), `visibility`, `forget`.
- `POST /api/memory/facts/create`: manual owner fact creation on an entity page.
- `POST /api/memory/entities/{id}/default-visibility` and `POST /api/memory/entities/merge`.
- `GET /api/memory/inbox` and `POST /api/memory/inbox/{id}/resolve`.
- `POST /api/memory/changes/{unit_id}/undo` and `POST /api/memory/demotions/{event_id}/undo` (single-move *Keep in
  mind*, flipping `demote_policy = 'ask'`).
- `GET /api/memory/dom` and `POST /api/memory/dom/interests/remove` (remove-only endpoint for `INTERESTS.md`, honoring
  #211) and `POST /api/memory/dom/reflections/{id}/remove`.
- Existing `/api/memory/soul`, `/api/memory/import*`, `/api/memory/export`, `/api/memory/index/*`, and
  `/api/memory/save` (restricted to Markdown files `SOUL.md`, `WORLD.md`, `LOCAL.md` only — never `INTERESTS.md` or
  `HABITS.md`) continue working cleanly.

---

## 5. What Dom's prompt sees (and how recall & writers work)

### 5.1 Prompt assembly and prefix caching

The prompt preserves Dom's existing cache architecture (`dom/prompt.py`), replacing raw bounded Markdown notes with
deterministically rendered structured blocks:

1. **System message (shared prefix across every chat):**
   - `FRAME` (updated to explain `said` vs `inferred` attribution, that Dom's journal is strictly separate, and that
     live reminders/jobs/tasks come from live blocks, never memory).
   - `SOUL.md`.
   - `<always_in_mind scope="shared">`: all `layer='hot'`, `status='current'` facts whose effective visibility is
     `'any'`, sorted deterministically by `fact.id`. Replaces `MEMORY.md`.
   - `HABITS.md`, `LOCAL.md`, `Skills`, `Capabilities` (unchanged).
2. **User message 1 — per-chat cached block (before `<chat_window>`):**
   - `<always_in_mind scope="chat">`: `layer='hot'`, `status='current'` facts visible in *this* chat (excluding those
     already in the shared block). For the owner DM this covers owner-DM hot facts; for a group it covers hot facts
     scoped to that group.
   - `<context_pages>`: top `layer='warm'`, `status='current'` facts for this chat's own group/DM page and the active
     participants in the window (filtered strictly by `visible_in`, capped per page — e.g. 25 facts for the chat page
     and 15 per active participant, ordered by owner confirmation then recency). Replaces `chats/<id>.md` and
     `people/<uid>.md`.
   - Every rendered fact is dash-scrubbed (`scrub_dashes`) and carries concise provenance for the model:
     `- [You, 2026-03-12] Vegetarian; strict about it at group dinners` or
     `- [Dom inferred] Prefers short replies before 9am`.
   - **`PromptCache` stability:** Both blocks stay frozen for `MEMORY_REFRESH_INTERVAL` / `NOTES_REFRESH_INTERVAL` (1 h)
     between trims. Newly added visible facts go into `<memory_changed>` in the turn note. Any removal, correction,
     demotion, Forget, or visibility narrowing of a currently loaded fact triggers an immediate snapshot reload so
     withdrawn or restricted facts never linger in the cached prompt.
3. **User message 1 — per-turn tail (after `<chat_window>`, uncached):**
   - `<recalled_memory>` (via **one** function call in `dom/dispatch.py` right after `mind.block_for(...)`, per ordering
     plan §5): lightweight keyword + entity-name match on the incoming unread messages against `layer='warm'` facts
     visible in this chat that are not already loaded above (at most 8 facts, e.g. when a project, place, or absent
     person is mentioned).
   - `<dom_journal>` (owner DM only, replacing `<recent_life>`): rolling journal summaries + latest days, explicitly
     labelled as Dom's own diary and feelings — never facts about the owner or other people.
   - Live persona sliders/preset, active reminders/jobs/tasks blocks (live state, never memory), PAC, and
     `<across_chats>`.

### 5.2 Search and knowledge index

- `dom/knowledge.py` switches its note-indexing path from scanning legacy `.md` files to indexing `memory_facts`
  (`status IN ('current','disputed')` and `layer IN ('hot','warm')`) directly by `memory_fact_id`, reusing
  `content_hash` in `knowledge_vectors` so unchanged facts are never re-embedded.
- `knowledge_facts` rows for `messages` record `sender_role` (`'user'` vs `'assistant'`) and skip rows with
  `messages.excluded_from_memory = 1` (from Forget) or `pac_seen != 0` (PAC §6.5). When `search` returns message hits,
  Dom's own replies are explicitly tagged as Dom's messages, never presented as user facts.
- `dom_reflections`, journals, and `INTERESTS.md` are **never** indexed in `knowledge_facts` as person or owner facts.
- `SEARCH_TOOL` (`dom/tools.py`) keeps its existing `keyword`, `meaning`, and `entity` modes, filtering every hit
  through the same `visible_in` predicate used by prompt assembly.

### 5.3 How the writers change

| Writer | Before | After |
|---|---|---|
| **Memory pass (`dom/memory_pass.py`)** | Read/wrote bounded `.md` files; owner DM only saw `USER.md` + `NOTES.md`; no speaker attribution; consolidation rewrote whole files. | Reads the batch + candidate relevant entity pages (even in the owner DM!) and emits structured ops (`add`, `update`, `merge`, `dispute`, `promote`, `unfiled`) plus **preserves Cross-chat 2a's optional `mind` key** (verified by a contract test). Every `said` op MUST cite a human `source_msg_id` from the batch; ops citing Dom's own message are rejected in code. Contradictions against owner-confirmed facts or dated plans route to `memory_inbox(kind='disputed')`. Commits as one atomic change unit; zero consolidation round needed. PAC §11 status-fencing stays enforced in code. |
| **Import organizer (`dom/memory_import.py`)** | Whole-file `USER.md` rewrite; strict single-line Jev bar; disputed facts in a separate kv parking spot. | Builds on #254 (error counter vs attempts, shrinking batches, retry reason). Screens secrets/PINs first (`state='refused'`). Files each approved fact individually onto its target entity page via the unified commit engine (no character cap!). Potential duplicates/conflicts create `memory_inbox(kind='disputed')` rows; provider outages leave items `state='waiting'` with `retry_at`. Whole import shares one `memory_change_units` row for one-tap Undo. |
| **Memory doctor (`dom/memory_doctor.py`)** | 9 checks compensating for flat-file decay (double bullets, caps, tidy-ups, export stamps, contradictions). | Retires format, cap-warning, and tidy-up checks. Keeps high-value semantic checks (cross-page duplicates, stale relative plans, jokes-as-facts, capability residue, contradictions) and submits findings to `memory_inbox` or owner-approved atomic change units. |
| **Memory self-edit & check-up (`dom/memory_edit.py`, `dom/memory_checkup.py`)** | Unified text diffs against `.md` files. | Operates on structured fact IDs (proposing `add`, `correct`, `move`, or `forget` cards routed through the same engine and audit log). |
| **Nightly reflection (`dom/reflection.py`)** | Writes `JOURNAL.md`, `private/JOURNAL.md`, and (per #211) `INTERESTS.md`. | Unchanged ownership. May optionally record a `dom_reflections` pointer when an entry expresses a feeling about a person or group (always owned by Dom's page, never written to `memory_facts`). |

**Live state rule:** `memory_pass`, `memory_import`, and `memory_doctor` reject reminder promises, scheduled-job
schedules, and running task statuses (extending existing `UNSUPPORTED_NAG` / capability filters) so live state never
enters `memory_facts`.

---

## 6. Audit log, automatic demotion, and Undo

### 6.1 Atomic change units

Every write to `memory_facts`, `memory_entities.default_visibility`, or `memory_inbox` resolution runs inside one
`BEGIN IMMEDIATE` transaction that creates one `memory_change_units` row and one `memory_events` row per operation.

- **All-or-nothing:** A merge (`update A + mark B replaced`) or a memory pass commits every valid op together or rolls
  back completely. Half-applied merges are structurally impossible.
- **Per-fact import independence:** During an import tick, each fact that succeeds appends its op to the import batch's
  `memory_change_units` row inside its own short transaction, while a failing or ambiguous fact stays in `memory_inbox`
  without rolling back the facts that already filed.

### 6.2 Automatic demotion and "Ask before moving again" (Owner decision 1)

1. **Dated-plan aging (daily upkeep):** Any `kind='plan'` fact with `valid_until < owner_today` moves `status ->
   'past'` and (if `hot`) `layer -> 'warm'`, logged as an atomic `actor='date_age'` unit with reason `"Date passed
   (<date>); moved to Past plans"`.
2. **Budget-driven demotion (downtime/nightly upkeep):**
   - Compute token estimate of `layer='hot'`, `status='current'` facts against the soft budget (default 2,000 tokens;
     Open Decision 2).
   - While over budget, rank eligible `hot` facts with `demote_policy = 'auto'` by staleness: oldest `last_used_at`
     first, preferring facts with lower `use_count` and preferring `inferred` over `said` on ties.
   - Move selected facts `hot -> warm` in one `actor='auto_demote'` change unit. Every `memory_events` row records a
     plain-language reason (e.g. `"Not mentioned since 9 November; still recalled when relevant"`).
   - Never delete, shorten, or reword a fact to save tokens.
3. **Owner undoes a demotion:**
   - Clicking **Keep in mind** on an Overview demotion notice (or undoing a `demote` event in History / Recent changes)
     runs `undo_demotion(event_id)` in a new `actor='owner'` change unit:
     - Restores `layer = 'hot'`.
     - Sets **`demote_policy = 'ask'`** on that fact (Owner decision 1).
     - Records `"Owner moved back to Always in mind; Dom will ask before moving down again"` in the fact's History.
4. **Budget pressure on `demote_policy = 'ask'` facts:**
   - Dom never moves an `'ask'` fact out of `hot` on his own.
   - If *Always in mind* remains over budget after demoting all eligible `'auto'` facts, Dom creates at most 3
     `memory_inbox(kind='demote_ask')` cards for the stalest `'ask'` facts whose `demote_ask_snoozed_until` has passed,
     and allows `hot` to exceed the soft budget temporarily until the owner answers.

### 6.3 Whole-unit Undo semantics

- **Undoable units:** Any `memory_change_units` row whose `undone_by_unit_id IS NULL` (except `actor='migration'` and
  hard `forget` ops) can be undone from **Recent changes**.
- **Conflict-safe replay:** `undo_unit(unit_id)` replays the unit's `memory_events` in descending `seq` order inside one
  transaction. Before restoring a row from `before_json`, it checks that the row's current state still matches
  `after_json` (no later unit edited or forgot that fact).
  - If every op is clean, all ops reverse together and the undo itself is recorded as a new `actor='undo'` unit
    (setting `undone_by_unit_id`), so even an accidental Undo is auditable and reversible.
  - If a fact in the unit was modified later, Undo refuses to silently clobber the newer edit and tells the owner which
    fact changed, offering to open it directly (or undo only the untouched ops if the owner confirms).
- **Undoing an import:** Removes every fact added by that import batch that has not been manually edited since, and
  cancels any remaining `waiting` / `needs_owner` inbox rows for that batch.

### 6.4 Explicit Forget

**Forget** is never automatic. Clicking **Forget** in the fact drawer opens a confirmation dialog listing:
1. The exact fact wording.
2. The count of History entries that will be removed.
3. Every page and link it will disappear from (including *Always in mind* if `hot`).
4. An **unchecked** checkbox: *"Also exclude the original message from Dom's archive search, so Dom can't find it again
   by searching old messages."* (The message remains in Telegram.)

On confirmation, `forget_fact` runs atomically:
- Deletes the `memory_facts` row (cascading `memory_fact_sources` and `memory_fact_links`) and removes its
  `knowledge_facts` / FTS5 / orphan vector rows.
- Scrubs `before_json`, `after_json`, and `summary` on prior `memory_events` for that `fact_id` to `"Forgotten fact"`
  so forgotten content is not retained in audit snapshots, while recording a redacted `op='forget'` audit entry.
- If the archive checkbox was ticked, sets `messages.excluded_from_memory = 1` on the linked `message_id`(s) and drops
  their `knowledge_facts` rows immediately.

---

## 7. Privacy rules and enforcement

**Core principle (shared with Cross-chat & PAC): filter what goes in, never rely on the model to withhold what it read.**

### 7.1 Visibility model (Owner decision 2)

Every fact's effective visibility is determined by a single pure function `effective_visibility(fact, entity)` enforced
in code across prompt assembly, `PromptCache`, per-turn recall, `SEARCH_TOOL`, and `memory_pass` inputs:

1. **Per-fact override wins when set by the owner:**
   `fact.visibility_override` in `{'owner_dm', 'chat:<chat_id>', 'any'}`.
2. **Otherwise, apply the entity's default, bounded by the hard privacy floor:**
   - **Hard privacy floor (never crossed automatically):**
     - A fact whose `source_chat_id` is the owner DM (or `source_kind IN ('import', 'owner')` with no explicit shared
       choice) has a ceiling of `'owner_dm'` ("Only your DM"). Even if the subject person's page default is `'any'`, a
       fact told in the owner DM **starts as `'owner_dm'`** and reaches another chat only if the owner sets a per-fact
       override.
     - A fact from a friend's DM has a ceiling of `chat:<friend_dm_id>` (visible in that friend's DM and the owner DM,
       never in a group or another friend's DM without an explicit owner override).
     - A fact from a group has a ceiling of `chat:<group_id>` unless the entity default is `'any'` AND the fact is
       non-sensitive (or the owner explicitly sets `'any'`).
   - **Entity defaults (`memory_entities.default_visibility`):**
     - `owner` page: `'owner_dm'`.
     - `group` page: `'this_group'` (`chat:<group_id>`).
     - `person` page: defaults to `'source_chat'` (Open Decision 1); owner may change per person to `'owner_dm'`
       (clamps even group-learned facts about this person to the owner DM) or `'any'` (allows group-learned facts about
       this person across chats they share, still respecting the DM privacy floor).
     - `place` / `project` / `goal` / `topic` page: `'owner_dm'` when created from the owner DM or import;
       `'source_chat'` when created from a group.

### 7.2 Who may see each visibility level

| Effective visibility | Owner DM | Origin group / friend DM | Other group | Other friend DM |
|---|---|---|---|---|
| `owner_dm` | Yes | No | No | No |
| `chat:<id>` | Yes (owner can see all chats' public facts, matching today) | Yes (when `chat_id == <id>`) | No | No |
| `any` | Yes | Yes (for people present in that chat, or shared entities) | Yes (for people present or shared entities) | Yes (for that friend or shared entities) |
| `dom_only` (`dom_reflections`, journals, `INTERESTS.md`) | On Dom's page & `<dom_journal>` only; never as a person/owner fact | Never as a fact | Never as a fact | Never as a fact |

### 7.3 Guardrails on widening visibility and preventing leakage

- **Widening requires the owner:** Only an authenticated owner dashboard action (or explicit owner confirmation) can set
  `visibility_override` to a broader scope (e.g. `owner_dm` -> `any`).
- **Secret and private-text check on widening:** Moving a fact from `owner_dm` to `chat:<id>` or `any` runs
  `guard.check_local_private_text` (blocking credentials, tokens, and secrets) and logs a `set_visibility` event in
  History.
- **Speaker attribution in `memory_pass`:** Every `said` op must reference a live human message (`role='user'`,
  `is_bot=0`, `is_deleted=0`, `pac_seen=0`) from the current batch. Dom's own replies and journal text can never become
  `said` facts about the owner or anyone else.
- **Dom's feelings isolation (Owner decision 3):** `dom_reflections` is a separate table with no visibility outside
  Dom's own life surface; person pages show only a read-only link card, and prompt/search queries for a person never
  join `dom_reflections`.
- **PAC continuity:**
  - Messages with `pac_seen != 0` are excluded from `memory_pass` `said` provenance and from `knowledge_facts` (PAC
    §6.5).
  - A `memory_pass` batch containing a reply composed under an active owner status remains fenced to that chat's own
    group/DM entity with visibility locked to `chat:<id>` and checked against active PAC predicates/templates (PAC §11).
- **Mandatory property tests:** Randomized property tests assert across arbitrary entities, overrides, and chat scopes
  that: (a) no `owner_dm` fact ever enters a group or friend-DM prompt or search result; (b) no friend-DM fact ever
  reaches another chat; (c) no `dom_reflections` or `INTERESTS.md` item ever appears in person/owner fact recall; and
  (d) narrowing a fact's visibility immediately invalidates `PromptCache` for every affected chat.

---

## 8. Cross-track file ownership and boundaries

Per the v0.10 ordering plan (§5, §6, §8, §9, §11), the memory redesign branches after **step 4** (#249 and #254) and
**merges last** as its own release after v0.10.0. Every touch outside the memory redesign's own files is marked below:

| File / area | Ordering-plan owner | How this redesign touches it |
|---|---|---|
| `dom/memory/*`, `dom/web/api_memory.py`, `web/src/routes/Memory.svelte`, `web/src/lib/components/memory/*`, `web/src/lib/memory-api.ts`, `web/screens/memory.spec.ts` | **Memory redesign (owned)** | Full ownership. New API calls stay in `memory-api.ts` (never `api.ts`); new Playwright tests stay in `memory.spec.ts` (never `app.spec.ts`). |
| `dom/store/store.py` | Shared (Cross-chat 1, Plugins A/B/C, later 0.10.2 split) | **§5 rule:** add **only** the single `MIGRATIONS` line once the main thread assigns a number. Zero query methods added to `Store`. |
| `dom/home.py`, `dom/memory_pass.py`, `dom/memory_import.py` | **Memory fixes (#249, #254)**; also **Cross-chat 2a** (`memory_pass.py` `mind` key) and **Inner life (#211)** (`INTERESTS.md` guard) | Branch after #249/#254 and rebase over Cross-chat 2a and #211 slice 2. Preserve Cross-chat 2a's `mind` key in `memory_pass.py` (with a regression test) and preserve #211's one-writer guard for `INTERESTS.md`. |
| `dom/memory_doctor.py` | Shared with **Inner life (#211)** | Rebase over #211 slice 2; keep `INTERESTS.md` outside doctor writes. |
| `dom/prompt.py` | Shared with **Side threads PR A** (`side_summary`) | Rebase over Side threads PR A; replace note block rendering without disturbing `side_summary` or cache markers. |
| `dom/dispatch.py` | Shared (Cross-chat 1, Plugins A, Side threads A, Room style, 0.10.2 split) | **§5 rule:** add **one** call to `dom.memory.recall.block_for_turn(...)` directly after `mind.block_for(...)`, and pass `app.store` into `PromptCache.snapshot`. No inline block building. |
| `dom/tools.py` | Shared (Cross-chat 1, Plugins A/B/C) | Minimal update inside `_search` to read structured fact hits from `knowledge.search` (same tool schema). |
| `dom/telegram/handlers.py` | Shared (Container runner, Cross-chat 1, Onboarding, Plugins B/C, Side threads B, S2) | **§5 rule:** at most one `if action == "mem":` dispatch line in `handle_callback` if Telegram Undo/dispute tap cards are wired (optional; dashboard covers full UI first). |
| `dom/web/app.py` | Final say: **Onboarding** | **Not touched.** `api_memory.py` already exports `MEMORY_GETS` and `MEMORY_POSTS` to `app.py`. |
| `web/src/lib/api.ts` | Shared (11 open PRs + Reminders) | **Not touched (§5 rule).** New client code lives in `web/src/lib/memory-api.ts`. |
| `web/src/lib/nav.ts`, `web/src/App.svelte` | Shared (Cross-chat 1, Onboarding) | Minimal route/tab registration for `/app/memory/*` and redirects from `/app/memory/review` and `/app/memory/world` in Slice 6–7, after Onboarding and Cross-chat 1 are on `main`. |
| `dom/reflection.py`, `dom/world.py`, `memory/INTERESTS.md` | **Inner life (#211)** | Read-only integration on *Dom's own life* (`INTERESTS.md` read-only with **Remove** only). Any optional `dom_reflections` hook in `reflection.py` lands only after #211 slices 2–3 merge. |
| `dom/reminders.py`, `web/src/routes/Reminders.svelte` | **Reminders** | **Not touched.** Linked only via existing URLs in the "Not memory" card. |
| `dom/fsutil.py`, owner-local time helper | **Helpers PR (§8)** | Imported directly from Slice 1 onward (no new `ZoneInfo(config.timezone)` calls). |
| `dom/config.py`, `scripts/config_reference.py`, `docs/reference/configuration.md`, `tests/test_release_docs.py` | Shared conflict group (§5) | Touched once (Slice 5) if `memory.always_in_mind_tokens` is added as a config setting; reference regenerated via `scripts/config_reference.py`. |
| `dom/web/static/app/` | **Bundle PR (§4)** | **Never committed** on any slice branch. |

---

## 9. Phased PR plan (small slices)

Every slice is a standalone, reviewable PR with automated tests and a concrete check on Dev (`~/dom-dev`, never the live
Pi) before moving to the next slice.

### Slice 1 — Schema, core engine, visibility, and Undo
- **Scope:** New SQLite migration (number assigned by main thread at merge time), `dom/memory/db.py`, `engine.py`,
  `visibility.py`, `audit` + `undo_unit` + `undo_demotion` + `forget_fact`. No live prompt or writer switch yet (shadow
  tables only).
- **Other-track files touched:** `dom/store/store.py` (`MIGRATIONS` line only).
- **Tests:** Unit tests for every op, atomic rollback on partial failure, conflict-safe Undo, `Forget` scrubbing +
  `excluded_from_memory`, and randomized property tests for `effective_visibility` / privacy floor / `dom_reflections`
  isolation.
- **Dev check:** Apply migration to a throwaway copy of Dev's `state.db`, verify `dom doctor` and migration contiguity
  pass, verify existing bot behavior is 100% unchanged.

### Slice 2 — Legacy data migration, dry-run CLI, and export parity
- **Scope:** `dom/memory/migrate.py`, `dom memory migrate --dry-run`, pre-migration backup under
  `memory/_pre_redesign_backup/`, updated `dom/memory_export.py` (rendered Markdown pages + `facts.json`).
- **Other-track files touched:** `dom/cli.py` (one subcommand registration, after Onboarding & Plugins 8–9).
- **Tests:** Migration fixture tests covering `USER.md`, `NOTES.md`, `MEMORY.md`, `people/*.md`, `chats/*.md`,
  `places/projects/goals/*.md`, `.former.md` (`archived` vs `replaced`/`expired`), `{core owner}` vs `{core dom}`,
  `{chat}` vs `{any}`, non-bullet prose parked in Inbox, `import:staged` (waiting/stuck/disputed), idempotency on
  re-run, and zip export contents.
- **Dev check:** Run `dom memory migrate --dry-run` against a read-only copy of Dev's home, inspect the count report
  (zero lost lines, every `{core owner}` mapped to `demote_policy='ask'`, every private note mapped to `owner_dm`),
  and verify export zip builds cleanly.

### Slice 3 — Structured prompt assembly, `PromptCache`, and `knowledge.py` indexing
- **Scope:** `dom/memory/prompt.py`, `dom/memory/recall.py`, feature-flagged switch in `dom/prompt.py` and
  `dom/dispatch.py` (one recall hook), `dom/knowledge.py` indexing `memory_facts` + `sender_role` +
  `excluded_from_memory`, and `dom/tools.py` `_search` integration.
- **Other-track files touched:** `dom/prompt.py` (Side threads PR A), `dom/dispatch.py` (one call per §5),
  `dom/tools.py` (Cross-chat 1 / Plugins).
- **Tests:** Deterministic ordering & prefix-cache stability tests, immediate reload on removal/demotion/visibility
  narrowing, privacy-leak tests across owner DM / group / friend DM prompts and searches, and test proving Dom's
  journal / `dom_reflections` / Dom's assistant messages never appear as facts about the owner or friends.
- **Dev check:** Enable structured read path on Dev, inspect the **Context** page and turn traces in both the owner DM
  and a test group to verify token usage, cache hit rate, clean `<dom_journal>` separation, and zero private leakage.

### Slice 4 — Rewiring writers (`memory_pass`, `memory_import`, `memory_edit`, `memory_checkup`)
- **Scope:** Switch `dom/memory_pass.py` to structured ops against `dom/memory/engine.py` (owner DM can update entity
  pages directly, human `source_msg_id` required for `said` facts, contradictions -> Inbox `disputed`, PAC §11 fence
  preserved, Cross-chat 2a `mind` key preserved). Switch `dom/memory_import.py` to per-fact filing, secret/PIN refusal,
  and unified Inbox disputes. Update `dom/memory_edit.py` and `dom/memory_checkup.py` to operate on fact IDs.
- **Other-track files touched:** `dom/memory_pass.py` (#249, Cross-chat 2a, #211), `dom/memory_import.py` (#254, #211),
  `dom/home.py` (#249, #211).
- **Tests:** Re-run all 8 memory-audit regression scenarios (refused merge, overflow never dropped, reminder delete
  doesn't unlock fact removal, dated plan still updatable, no duplicates, outage doesn't strand batch, retry carries
  reason, journal/Dom reply refused as owner `said` fact), plus a contract test verifying Cross-chat 2a's `mind` key
  still emits and validates, and a contract test verifying `INTERESTS.md` cannot be written by any memory writer.
- **Dev check:** On Dev, (a) state a fact about a friend in owner DM and verify it lands on that friend's entity page
  with `owner_dm` visibility; (b) contradict an owner-confirmed fact and verify it creates a `disputed` Inbox item
  instead of overwriting; (c) run a small test import containing a mock PIN and a duplicate, verifying per-fact
  progress, PIN refusal, and duplicate dispute.

### Slice 5 — Automatic demotion, date aging, and simplified memory doctor
- **Scope:** `dom/memory/demotion.py` (nightly/downtime budget check, staleness scoring, dated-plan `past` aging,
  `demote_policy='ask'` Inbox cards), config setting `memory.always_in_mind_tokens` (if approved), and slimming
  `dom/memory_doctor.py` to semantic hygiene checks routed to the unified Inbox/engine.
- **Other-track files touched:** `dom/memory_doctor.py` (#211), `dom/config.py` + `scripts/config_reference.py` +
  `docs/reference/configuration.md` + `tests/test_release_docs.py` (regenerated together per §5).
- **Tests:** Over-budget demotion selects least-used `'auto'` facts and logs plain reasons; undoing a demotion restores
  `layer='hot'` and sets `demote_policy='ask'`; subsequent over-budget runs never auto-demote that fact and file a
  `demote_ask` Inbox card instead; past-dated plans age to `status='past'`, `layer='warm'`.
- **Dev check:** Lower the token budget temporarily on Dev, trigger upkeep, verify a logged demotion appears, undo it
  (*Keep in mind*), trigger upkeep again, and confirm Dom asks in the Inbox rather than moving it again.

### Slice 6 — Dashboard API + Overview, Entity pages, and Fact drawer
- **Scope:** New endpoints in `dom/web/api_memory.py`, new `web/src/lib/memory-api.ts`, redesigned `Memory.svelte`
  covering **Overview**, **People & groups**, **Entity pages** (Owner, Person, Group, Topic/Place/Project/Goal with
  default visibility controls and group held-back counts), and the **Fact detail drawer** (Confirm, Correct, Move,
  Visibility override, Forget dialog, History timeline). Desktop rail + phone bottom bar.
- **Other-track files touched:** `web/src/lib/nav.ts`, `web/src/App.svelte` (routes only).
- **Tests:** FastAPI endpoint tests in `tests/test_web_memory_v2.py` (auth, CSRF/Origin, privacy-widening guard,
  Undo/Forget); Svelte type check + new Playwright screen tests in `web/screens/memory.spec.ts` (desktop and phone
  viewports).
- **Dev check:** Owner visual check on Dev (desktop and phone): inspect Overview layers and meter, open a person page
  and group page, edit/confirm/move/undo a fact in the drawer, test Forget confirmation dialog.

### Slice 7 — Dashboard Inbox, Dom's own life page, redirects, and docs sweep
- **Scope:** **Inbox** UI (Disputed side-by-side, Not filed, per-fact Import progress, Ask to demote), **Dom's own
  life** page (`SOUL.md` + Soul chat, `WORLD.md` + place photos, read-only `INTERESTS.md` with **Remove** only,
  Working on, Feelings about people, Journal), read-only feelings links on person pages, redirects from
  `/app/memory/review` and `/app/memory/world`, and updated `docs/concepts/memory.md` / `docs/reference/memory-files.md`.
- **Other-track files touched:** `web/src/lib/nav.ts`, `web/src/App.svelte` (redirects), optional small hook in
  `dom/reflection.py` (only if #211 slices 2–3 are already merged).
- **Tests:** API tests for Inbox resolutions, `INTERESTS.md` remove-only contract (verifying edit/add/pin return 403),
  and feelings-link isolation; Playwright coverage in `web/screens/memory.spec.ts`; `scripts/check_docs_links.py` and
  `scripts/check_public.py`.
- **Dev check:** Owner check on Dev: resolve a dispute (Same / Add / Replace), verify `INTERESTS.md` has Remove only,
  verify a feeling on Dom's page links read-only from the person's page and never appears in person search.

### Slice 8 — Legacy write-path retirement and standalone release cut
- **Scope:** Remove the legacy flat-file fallback flag once Dev has run cleanly for several days, run the migration +
  rollback drill on a scratch home, refresh dashboard baselines once if needed, and cut the dedicated memory-redesign
  release.
- **Other-track files touched:** None beyond cleanup inside `dom/home.py` (removing obsolete flat-file note caps and
  `make_room` once no caller remains).
- **Tests:** Full Python suite + Playwright suite + migration-and-rollback integration test.
- **Dev check:** Full sitting on the release candidate (owner DM + group + import + demotion + undo + Forget + export
  zip), then tag and `/update`.

---

## 10. Risks and mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| **Migration mis-parses or drops edge-case lines** (headings, multi-line bullets, malformed tags, unpinned prose). | Silent memory loss on upgrade. | Pre-migration untouched backup in `memory/_pre_redesign_backup/`; dry-run CLI prints exact line counts in vs facts out; any non-bullet prose line parks in Inbox (`unfiled`) rather than being dropped. |
| **Prompt cache hit-rate drops** if structured rendering reorders facts or churns `hot` frequently. | Higher latency and token cost. | Deterministic ordering by `fact.id`; auto-demotion runs only during nightly/downtime upkeep (not mid-day); additions go to `<memory_changed>` in the turn note; `PromptCache` reloads only on removals, corrections, demotions, or visibility narrowings. |
| **Strict speaker attribution rejects valid facts** (e.g. model cites wrong `msg_id` or paraphrases across turns). | Good facts fail to save. | Memory pass receives explicit `id="<msg_id>"` attributes on every message in `<chat_window>` (already present in `format_chat_window_xml`); ops with a missing/invalid `msg_id` that do not match a Dom message park in Inbox (`unfiled`) instead of vanishing silently, while ops citing an `assistant` message are refused. |
| **Visibility default surprises the owner** (e.g. assuming a DM fact would be visible in a group, or vice versa). | Confusion or accidental cross-chat leak. | Hard privacy floor keeps all owner-DM and friend-DM facts private by default regardless of entity defaults; every fact row and drawer shows its exact audience icon/label; group pages display a "What stays out of this group" counter. |
| **Whole-unit Undo conflicts with a later edit.** | Undo could clobber a newer owner correction. | Snapshot check (`current == after_json`) before reverting each op; conflicting units refuse cleanly and name the changed fact instead of silently overwriting. |
| **Dual drift with `dom/reflection.py` / `INTERESTS.md` (#211) or Cross-chat 2a (`mind` key).** | Regressions in inner life or cross-chat follow-ups. | Contract tests assert (1) `INTERESTS.md` is writable only by `reflection.py` (with Remove-only in the dashboard) and (2) `memory_pass.py` continues emitting and validating the `mind` key. |
| **Large `memory_facts` table slows turn-time recall on Raspberry Pi.** | Slower replies. | Composite indexes on `(layer, status)` and `(about_entity_id, status, layer)`; turn-time recall runs over SQLite FTS5 + indexed entity lookup with a strict result cap (8 facts) and no synchronous embedding call on the hot path. |
| **Undo / audit table retains forgotten facts.** | Violates user expectation of **Forget**. | `forget_fact` hard-deletes the fact row and scrubs `before_json`, `after_json`, and `summary` on prior `memory_events` for that `fact_id`. |

---

## 11. Open owner decisions (with recommendations)

The three 8 Dec decisions (auditable auto-demotion with Undo -> ask, per-person/per-group visibility defaults +
per-fact override, and Dom's feelings living only on Dom's page with read-only links) are baked into this spec. Six
remaining choices need your sign-off before Slice 1 begins:

1. **Initial default visibility for newly created person pages:**
   *Options:* (a) **"Where it was said"** (facts learned in a group stay visible in that group; facts learned in your DM
   always start as *Only your DM* under the hard privacy floor), or (b) **"Only your DM"** (nothing about a person is
   recalled in groups unless you widen it).
   *Recommendation:* **(a) "Where it was said"** for person pages and **"This group"** for group pages, always bounded
   by the DM privacy floor. It matches how a friend behaves in a group without ever leaking DM secrets, and you can
   clamp any sensitive person's page to *Only your DM* in one click.

2. **Soft token budget for *Always in mind*:**
   *Options:* 1,500 / 2,000 / 3,000 tokens.
   *Recommendation:* **2,000 tokens** for the owner DM view (targeting ≤ 800 tokens shared across all chats and ≤ 1,200
   tokens owner-DM-specific), configurable in settings. It is ~2–3× roomier than the old `USER.md` + `NOTES.md` caps
   while keeping prompt prefix caching fast and inexpensive.

3. **When automatic demotion runs:**
   *Options:* (a) **During nightly/downtime upkeep** (allowing brief daytime overflow above the soft budget), or
   (b) **Immediately at the end of any memory pass** that pushes *Always in mind* over budget.
   *Recommendation:* **(a) Nightly/downtime upkeep** (with past-dated plans aging out at day boundary). Keeping *Always
   in mind* steady during the day preserves prompt prefix caches and groups demotions into one tidy, reviewable change
   unit.

4. **Automatic "Journal checks" in the Inbox:**
   *Options:* (a) **Off by default** — Dom's journal stays quiet on Dom's page, with an optional manual button on a
   journal entry to copy an observation onto your page as an inferred fact; or (b) **On by default** — whenever Dom's
   journal writes an observation about you, surface a *Journal check* card in the Inbox asking whether to leave it in
   the journal or add it to your page.
   *Recommendation:* **(a) Off by default** in the initial release. Keeping the journal quiet avoids Inbox fatigue and
   keeps the wall between Dom's diary and your facts crystal clear.

5. **Folding the `World` tab into `Dom's own life`:**
   *Options:* (a) **Fold `World` into `/app/memory/dom`** (redirecting `/app/memory/world` there so persona, life sheet,
   place photos, interests, own work, feelings, and journal live in one "Kept apart" home), or (b) **Keep `World` as a
   separate tab** alongside `Dom's own life`.
   *Recommendation:* **(a) Fold `World` into `Dom's own life`** with `/app/memory/world` redirecting cleanly. It removes
   a split between two pages that are both "Dom's own life" and simplifies Library's tab bar.

6. **Whether *Forget* is immediate or held in a 24-hour trash:**
   *Options:* (a) **Immediate hard-delete** behind the explicit confirmation dialog listing everything that goes (and
   scrubbing audit snapshots), or (b) **24-hour hidden trash** so an accidental Forget can be undone.
   *Recommendation:* **(a) Immediate hard-delete.** Everyday mistakes are already reversible via *Archive only*,
   *Correct*, and pass Undo; when you explicitly confirm *Forget*, the text should genuinely be gone right away.
