# Stage 6: optimisation

Date: 2026-12-08. Status: proposal for the owner; docs only, no product code. Checked against `main` at df9ce715
(`dom/agent.py`, `dom/dispatch.py`, `dom/llm.py`, `dom/prompt.py`, `dom/tools.py`, `dom/triage.py`,
`dom/telegram/executor.py`, `dom/store/store.py`, `tests/conftest.py`, migrations up to 0057). It starts from the
cleanup audit of 8 Dec (private notes; its findings are restated here, not copied) and from
[the prefix-cache note](../notes/v0.8.2-w1-prefix-cache.md).

Scope: cost and latency per turn, the database's hot paths, background work, the Pi, and the time the test suite
takes. Everything here was measured before it was proposed. The measurements came out differently from what the
stage's name suggests, so the summary says that first.

## Owner summary (one page)

**What the numbers say.**

| Question | Answer, on Dominic Dev (4 to 8 Dec) |
|---|---|
| Is a turn expensive? | No. About $0.0015 a turn, all model calls included. Three quarters of chat input is already served from the provider's cache. |
| Is a turn slow? | Yes. The models take a median of 13 s before the first bubble can go, and 25 s one time in ten. In 4 turns of 5 Dom was waiting on the model, not on his typing pause. |
| Why? | A reply takes about two chat calls, one after the other, and the cloud route writes about 34 tokens a second. Four turns in ten also pay for a format fault or a rewording. |
| Is the database slow? | Not yet. One query sorts a whole chat on every turn; it is 0.1 ms today and 54 ms on a 50,000-message chat. |
| Is the test suite slow? | Yes: 10 minutes, and 6 of them are the same database set-up repeated 4,400 times. |

**What is proposed.** Seven small PRs. Four can ship with v0.10, and none of the four changes what Dom says or
does: a report that prints these numbers for any Dom, a test suite that runs in about 4 minutes instead of 10,
steadier tests, and one sentence that stops a paid rewording from being thrown away. The other three wait for the
open PRs: a format setting that should remove most extra calls, the database index, and parallel tests.

**What is not proposed.** Trimming the prompt, cutting Jev calls, or reworking background jobs. Each was measured
and each would save cents a month or milliseconds a turn (§6).

**One caution.** Dev is a test bot: it runs tools in more than half its turns and mixes a local model with a
cloud one. The first thing the report PR is for is the same table from the real Dom.

## 1. Goals and non-goals

**Goals.**
- Know, with one command, what a turn costs and where its time goes, on any Dom.
- Take seconds off the turns that are slow for no good reason: an extra call that fixes a format, or a rewording
  that is discarded.
- Keep the database fast as chats grow, with one additive migration.
- Make the full test run short enough to run before every push.

**Non-goals.**
- Changing how Dom sounds. The typing pause, the debounce and the reply checks are part of the product.
- Choosing a different model or provider. That is the owner's call; this stage gives him the numbers for it.
- The structure work from the audit (splitting `store.py`, `dispatch.py` and `run_turn`). That is the cleanup
  pass, after the open PRs merge.
- Measuring on the Pi or the real Dom from this thread. Neither was touched.

## 2. What was measured

Read-only queries against Dev's `state.db` (`mode=ro`): the `usage` table and the per-call records in
`turns.model_calls` (kind, tokens, cached tokens, duration, prompt hashes). 171 turns and 1,085 usage rows over
five days; 144 owner-DM turns that ended in a reply. No message text was read. Tool sizes were measured from the
code. The scripts are not in the repo; PR O0 replaces them.

### 2.1 Cost

| Kind | Calls | Input tokens | Cost | Share |
|---|---|---|---|---|
| Chat | 344 | 7.05 M | $0.119 | 46% |
| Search (the paid fallback: 9 calls) | 33 | 0.02 M | $0.066 | 26% |
| Jev triage and intent | 372 | 0.68 M | $0.028 | 11% |
| Memory pass and fact checks | 102 | 0.50 M | $0.027 | 10% |
| Media, desktop, reflection, leak check, jobs | 234 | 0.86 M | $0.016 | 6% |
| **Total** | 1,085 | | **$0.257** | |

- A cloud chat call costs about $0.0004. A paid search costs about $0.007, as much as 18 chat calls.
- 75% of owner-DM chat input was cached. A chat call carries a median of 21,800 input tokens.

### 2.2 Time, for an owner-DM turn that ends in a reply

| Measure | Median | 9 in 10 under |
|---|---|---|
| Whole turn | 17.1 s | 37.0 s |
| Model time before the first bubble | 13.2 s | 25.4 s |
| Debounce and triage before the first chat call | 1.8 s | |
| One chat call, cloud route (141 output tokens) | 4.2 s | 14.2 s |
| One chat call, local model (186 output tokens) | 3.1 s | |
| One Jev call | 0.5 s | 0.7 s |

- **Calls per turn.** 2.24 chat calls and 2.38 Jev calls. One chat call in 27 turns, two in 76, three in 27,
  four or more in 14. The first call of a turn is the slowest: 6.3 s, 196 output tokens.
- **What the wait is.** Dom types at 8 characters a second and counts thinking time against that
  (`dom/telegram/executor.py:59`, `:561`). In 115 of 144 turns the model took longer than the typing would have,
  so the bubble went the moment it was ready. In the other 29 the typing pause added a median of 3 s.
- **Speed is output speed.** The cloud route produced about 34 tokens a second and the local model about 147.
  A cached prompt was no faster than an uncached one (4.2 s against 4.0 s). So caching saves money, not time.

### 2.3 Extra calls

Of the 144 turns:

| What happened | Turns | What it cost |
|---|---|---|
| The model answered in prose and Jev recovered it ("salvaged") | 25 | One Jev call, about 0.5 s |
| The answer was malformed and was asked for again | 18 | One more chat call, about 3.5 s and 21,000 input tokens |
| The reply was too long or reused a bit, and was reworded | 23 | One more chat call, median 2.3 s |
| ... of which the rewording was thrown away | 5 | The call, for nothing |
| A required tool or an unbacked "done" was put back | 23 | One more chat call each; these are the done-means-done checks |

All but one of the malformed and salvaged replies came from the cloud route: 42 in 127 turns, against 1 in 17 on
the local model.

### 2.4 Cache misses

48 of 323 owner-DM chat calls were served under 20% from cache. 15 followed a change to the system block (a
restart, a preset, the hourly notes refresh). 6 followed a gap of over a minute. 25 had the same system block,
the same tool list and the same text before the chat window as the call before them, less than a minute earlier.
19 of those were on the cloud route, 12 of them a later call inside one turn. Those 19 account for a fifth of
all uncached input. The last 2 were a first call and a switch of model.

### 2.5 The rest

| Thing | Measured |
|---|---|
| Tool definitions | The 29 owner tools defined in the code are 24,900 characters, roughly 6,200 tokens, before the Google, files, T3 and plugin tools. That is over a quarter of every chat request. The three largest are `remind`, `propose_memory_edit` and `start_desktop_task`, over 2,000 characters each. |
| Chat window query | It plans as an index search plus a temporary sort (`dom/store/store.py:2531`). 0.11 ms on Dev's longest chat (757 messages). The audit measured 54 ms on 50,000 messages and 0.09 ms with a `(chat_id, id)` index. |
| Search index | The `messages_au` trigger deletes and re-inserts a message's search row on every update, including ones that do not change its text. |
| Per message, before any turn | About 10 small store calls, about 1 ms in all (the audit's figure). |
| Background loop | One tick a minute (`dom/dispatch.py:78`). Idle, the Dev process used 0.1% of a core and 342 MB of memory after six hours, on the Mac. |
| Tests | 7,866 items, 10 minutes. About 4,400 of them build a fresh database, which runs all 57 migrations, about 90 ms each. A template database took a 500-test sample from 54 s to 12 s with every test passing (the audit's prototype). |

## 3. The gaps, with evidence

**Gap 1. Nobody can see these numbers without writing a script.** `turns.model_calls` holds everything in §2,
and nothing reads it as a whole. The dashboard shows one turn at a time. Without a baseline, every change below
is a guess, and the real Dom's own numbers are unknown.

**Gap 2. A format fault costs a full call.** The chat request names its format only in the prompt
(`dom/prompt.py:49-50`); nothing in `dom/llm.py` asks the provider for a JSON answer. When the answer is not
JSON, Dom either asks Jev to recover it (`dom/agent.py:750`) or asks again with the tools withheld (`:783`). On
the cloud route that was one turn in three (42 of 127).

**Gap 3. A rewording can be paid for and thrown away.** The rewording request says what was wrong and nothing
about what to keep (`agent.py:241-246`). If the new answer promises an action or claims one, it is dropped and
the first answer goes out (`:584`). That happened in 5 of 23 rewordings.

**Gap 4. The chat window sorts the whole chat.** `ORDER BY id DESC LIMIT n` for one chat has no index that gives
that order (`store.py:2531`), and the Talk page's poll has the same shape (`:2548`). It grows with the chat.

**Gap 5. The search index is rewritten on updates that do not touch text.** Marking a message seen for the
activity note, storing a media description, and settling a command each rewrite its search row
(`dom/active_context/db.py:541`, `store.py:1605`, `:1838`, `:1862`).

**Gap 6. The test suite spends most of its time on set-up.** Migrations are 77% of the run time on the audit's
sample. Four tests depend on wall-clock timing and fail under load. The slowest test re-runs nine build fixtures
that another test already ran.

**Gap 7 (no PR; an experiment). Some calls miss the cache with an unchanged prefix.** §2.4. Dom sent the same
bytes, so the miss is on the provider's side. It costs money only.

## 4. The design

### 4.1 The turn report (gap 1)

`scripts/turn_report.py <home> [--days N]`. It opens `state.db` read-only and prints the tables of §2: cost by
kind, calls per turn, tokens and cached share, time before the first bubble, how often the model set the wait,
call speed by model, the extra calls of §2.3, the cache-miss causes of §2.4, and the size of the largest chat.
It reads only counts, hashes, durations and the fixed step names Dom's code writes into a turn's trace. It never
reads message text, and its output has no chat ids or names.

It is a script, not a dashboard page, on purpose: every web PR collides today, and the first need is a baseline.
A page can come with the dashboard work later.

### 4.2 Ask for JSON where the provider can give it (gap 2)

A per-endpoint setting, `json_mode`, off by default. When it is on, the request asks the provider for a JSON
object as its answer. It is introduced in two steps so each can be judged alone:

1. **Calls with the tools withheld**: the rewording, the retry after a malformed answer, and the final request.
   These can only ever be the reply object, so there is nothing to lose.
2. **The main call**, where tools are on offer. A tool call is not message content, so the setting should
   constrain only the final answer. That is to be confirmed with real calls on Dev for each provider before the
   setting is turned on there.

If a provider refuses the field, Dom turns it off for that endpoint until restart, sends the request again
without it, and says so in `dom doctor`. The prose rescue and the retry stay in place as the fallback.

Expected, if it removes most format faults on the cloud route: one chat call fewer in about 1 turn in 8 (about
3.5 s each), and one Jev call fewer in about 1 turn in 6. The report gives the before and after. Whether a given
provider honours the setting with tools on offer is not known yet. That is why step 2 is an experiment.

### 4.3 A rewording keeps what was said (gap 3)

One sentence added to `style_request`: keep everything the first answer said, change only the length or the
wording, and add nothing about what was done or will be done. The check that drops a rewording which promises
something stays. The aim is that the 1 rewording in 5 that is discarded today becomes rare.

This changes a prompt, so it gets a Dev check with the tone eval the repo already has, not only unit tests.

### 4.4 The index and the trigger (gaps 4 and 5)

One migration, as the audit proposed:
- `CREATE INDEX … ON messages(chat_id, id)`, and drop `idx_messages_chat_msg_id`, which the planner no longer
  needs once the unique `(chat_id, msg_id)` index serves every lookup by message id.
- Recreate `messages_au` as `AFTER UPDATE OF text, chat_id, visibility_scope, sender_handle, sender_name,
  is_deleted`, so an update to any other column leaves the search index alone.

It only adds and replaces; an older build ignores both. The number is the next free one at build time (0058 to
0061 are taken by open PRs).

### 4.5 The test suite (gap 6)

As the audit proposed, in three PRs so a new flake is easy to blame:
- **A template database.** A session fixture migrates once. Each test that would create a database copies the
  template first. A test that starts from an old version, or is marked `real_migrations`, still migrates for
  real. `tests/conftest.py` only.
- **Speed and flakes.** Fold the duplicate build-fixture run into the parametrised test; shorten two five-second
  real-time waits to one second; replace one fixed sleep and one short kill deadline with polling to a deadline.
- **Parallel runs** (`pytest-xdist`, `--dist loadfile`), after the template has been on main for a day, with the
  fixed ports and the one `pkill` in the build fixtures dealt with first.

The two date-dependent memory doctor tests the audit found are already fixed by PR #266.

### 4.6 The cache experiment (gap 7)

No code. On Dev, pin the chat route to one upstream provider in `config.toml` for a day and compare the cached
share and the "same prefix" misses in the report with the day before. If the misses go away, the setting goes
into the provider guide as a recommendation. If they do not, nothing is lost.

## 5. Build plan

Each PR has unit tests and a check on Dominic Dev before it merges. Live tests run only on Dev, never the real
Dom.

| PR | What | Tests | Dev check | Expected gain | Collides with |
|---|---|---|---|---|---|
| **O0. Turn report** | §4.1. `scripts/turn_report.py`, a line in the troubleshooting guide. | A seeded database gives the expected table; the output holds no text, chat id or name from the seed; a missing column or an empty database prints a clear line. | Run it on Dev and compare with §2. Then the owner or the main thread runs it on the real Dom. | A baseline. Every later gain is read from it. | Nothing. |
| **O1. Template database** | §4.5, first bullet. `tests/conftest.py`. | The full suite passes with and without the fixture; the migration and doctor tests still migrate for real. | None (tests only). CI time before and after. | Full run 10 min to about 4. | Nothing. |
| **O2. Test speed and flakes** | §4.5, second bullet. `tests/test_build_fixtures.py`, `tests/test_acp.py`, `tests/test_w4_fewer_calls.py`. | The same assertions hold; twenty runs under load show no failure. | None. | About 25 s, and four known flakes steadied. | Nothing in `dom/`. If an open PR edits one of these test files, rebase. |
| **O3. Rewording keeps what was said** | §4.3. `dom/agent.py` (`style_request`). | The request text; a rewording that adds a promise is still dropped. | Ten long replies on Dev: count rewordings kept and dropped in the report. Tone eval unchanged. | The 1 in 5 discarded rewordings mostly kept. No call saved; a paid call made useful. | Nothing (`agent.py` is free). |
| **O4. JSON mode** | §4.2. The setting, the request field in `dom/adapters.py` and `dom/llm.py`, the refusal fallback, `dom doctor`, the configuration reference. Step 1 first; step 2 behind the same setting after its Dev day. | The field is sent only when on; a refusal falls back once and sticks; tool calls still parse; the rescue path still works. | Real calls on each Dev route with tools on offer. A day of use, then the report: malformed and salvaged per 100 turns. | Up to one chat call fewer in 1 turn in 8 and one Jev call fewer in 1 turn in 6, on a route like Dev's cloud one. | `dom/config.py` (4 open PRs), `dom/models.py` (1), `dom/doctor.py` (4). Wait, or rebase last. |
| **O5. Index and trigger** | §4.4. One migration. | `EXPLAIN QUERY PLAN` shows no temporary sort; a `pac_seen` or media update leaves the search row untouched; a text edit and a delete still update it; migration from the previous version. | Search still finds a new, an edited and a deleted message on Dev. Timing on a copy seeded to 50,000 messages. | 54 ms to 0.09 ms per window read on a very long chat; fewer index writes per message. Nothing visible on today's chats. | Migration numbering (#248, #256, #260, #264). Wait for them. |
| **O6. Parallel tests** | §4.5, third bullet. `pyproject.toml`, CI, the contributing guide. | Ten full runs in parallel with no failure. | None. | About 4 min to 1 or 2 locally; about half on CI. | Nothing, but after O1 has been on main a day. |

## 6. Measured and not worth doing

| Idea | What the numbers say |
|---|---|
| Trim the tool definitions or the system prompt | The tools are over a quarter of each request, and they are cached. At Dev's volume the whole chat bill is under 3 cents a day. Shorter text would not be faster either (§2.2). Worth doing only if a tool is being misused because its description is unclear. |
| Fewer Jev calls per turn | 2.4 a turn at half a second and under a hundredth of a cent each. The first already runs during the debounce, so it adds no wait. |
| Stream the reply to send the first bubble early | The reply is checked whole before any of it is sent (length, claims, promises). Sending part of it early would bypass those checks. |
| Keep the cache warm with idle calls | Only 6 of 48 misses followed a gap, and a miss costs no time. |
| One transaction for the ten store calls per message | About 1 ms in all. The model call is four thousand times that. |
| Rework the background loop | A tick a minute and 0.1% of a core when idle. |
| Cache the `.env` read in `redact_secrets` | It re-reads the file on each call (`dom/secrets.py:244`): a small file, read a few times a turn. Not measurable. |
| Cheaper memory pass | 102 calls for under 3 cents in five days. |
| Cap or cache the paid search fallback | It is the largest unit cost, but it fires only when the owner's own search service returns nothing. Fixing that service is free and is already on the owner's list. The report will show how often it fires. |
| A faster chat model | It is the biggest lever on this page: the local model wrote four times faster than the cloud route. It is a configuration choice, not a PR. The report makes the comparison for any pair of routes. |

## 7. Risks

| Risk | Mitigation |
|---|---|
| Dev is not the real Dom | Stated in the summary. O0's first Dev check ends with a run on the real Dom, and the decisions below wait for it where it matters. |
| JSON mode changes how a model behaves with tools | Off by default, per endpoint, in two steps, with a refusal fallback. Nothing is removed: the rescue and the retry remain. |
| A prompt sentence shifts Dom's tone (O3) | One sentence, only in the rewording request, which already withholds tools. Checked with the tone eval and ten real replies on Dev. |
| The template database hides a migration bug | Tests that start from an old version still run every migration. A `real_migrations` marker covers anything else. The audit ran the 310 migration and doctor tests both ways with the same result. |
| Dropping the old index slows a query nobody measured | The migration test asserts the plans of the lookups by message id. The drop can be left out of the migration at no cost if any plan changes. |
| Parallel tests surface shared state | Its own PR, after the template, so a flake has one suspect. |
| Merge collisions | O0 to O3 touch only free files. O4 and O5 are ordered behind the open PRs in §5. |

## 8. What ships when

- **By tomorrow night (9 Dec), with v0.10:** O0, O1, O2 and O3. All four are small and collision-free. O1 is the
  one that helps v0.10 itself: every PR still to merge tomorrow runs the suite, and it comes back in 4 minutes
  instead of 10.
- **After the open PRs merge (v0.10.1):** O5, then O4 step 1. O4 step 2 after its Dev day.
- **After O1 has been on main a day:** O6.
- **Any time, no release:** the cache experiment (§4.6) and a run of the report on the real Dom.

O5 could ship tomorrow if the cross-chat and plugin migrations have merged by midday; it is one file. It should
not be numbered ahead of them.

## 9. Owner decisions

1. **Accept that this stage is about time and tests, not cost?** Recommended: yes. A turn costs about a seventh
   of a cent on Dev. The waits are the models writing, twice a turn.
2. **Run the report on the real Dom before anything else is decided?** Recommended: yes, as soon as O0 merges. It
   is read-only and prints no message text. Decisions 3 and 5 are better made on those numbers.
3. **Try JSON mode (O4)?** Recommended: yes, step 1 at once and step 2 after a Dev day. It is the only change
   here that can take whole calls off a turn, and it can be turned off per endpoint.
4. **Keep the length and repeat rewording as it is?** Recommended: yes, with O3's one sentence. It fired in 1
   turn in 6 and adds about 2 s. The alternative is to reword only when a reply is far over, which is faster and
   lets more long replies through.
5. **Look at a faster chat route?** Recommended: decide after the real Dom's report. If its cloud route also
   writes about 34 tokens a second, a faster one would cut more time than everything else in this spec together.
6. **Land the test work (O1, O2) before the rest of v0.10's PRs?** Recommended: yes, first thing tomorrow. It
   costs nothing in behaviour and saves minutes on every push after it.
