# dom bench implementation plan

> For builders: work task by task, test first. Spec: `docs/superpowers/specs/2026-12-19-model-bench.md` (cited as
> "spec §n"). Branch `feat/model-bench`, stacked on `fix/explorer-and-walkthrough` at 52fbba79. Reworked after the
> REWORK review of a4ba6a64 (v1 is smaller; spec §13 lists what moved to Later), then approved with changes (spec §15,
> last row). D14 ships in this PR (P1).

**Goal.** `dom bench probe|quick|full|score|compare|cases`: a capture-then-score benchmark that runs Dom's real code
against one home chat endpoint and gives GO / NO-GO / INCONCLUSIVE from paired case results against a repeated
baseline on the same commit.

**Architecture.** Package `dom/bench/`; cases as TOML in `tests/fixtures/bench/` (loaded from the checkout); a sealed
synthetic world per case; a new streaming `BenchTransport` (live pass-through with recording, scripted, host lock,
call budget, call-stack capture); drivers that call production entry points; capture from Dom's own `turn_log` trace
plus accepted-response provenance; pure checks collapsed into case results; a verdict over `scores.json`. CLI in
`dom/cli.py` beside `dom eval`.

**Rules for every task.**

- Never call a model, a network API, ssh or the homelab. Tests use the scripted transport or `httpx.MockTransport`.
- Run only the touched test modules, with `-n 4`, through the shared lock, so at most one test run per builder pair
  heats the laptop. The lock is the portable `fcntl` wrapper from T1 (there is no `flock` binary here):
  `uv run python scripts/locked.py -- uv run pytest <files> -n 4`. Never the full suite. At most two builders at once.
- Synthetic data only. Before every push: `uv run python scripts/check_public.py`. Commits use the repo's noreply
  identity and end with the attribution line from the session.
- No prompt text in the bench. Import constants and call builders.
- One owner per shared file (the file map). `dom/bench/coverage.toml` is written by C1; after it, only A4 and A5 edit
  it, and only to delete the `covered by full tier, lands in task A4|A5` exemptions their cases replace. Lane B never
  edits it.
- The PR's owner-visible changes share one fragment, `changelog.d/model-bench.md`, written by S1 (a bullet for the
  bench, one for D14). No `CHANGELOG.md` edit.

**Tiers.** **[Q]** tasks are needed for `dom bench quick`; **[F]** only for `dom bench full`. Quick is delivered on
its own first (schedule steps 0-2): the quick cases, its share of the coverage gate (C1, with full-tier-only ids
exempt as `covered by full tier, lands in task A4|A5`), the changelog and release-skill sync (S1) and a quick
rehearsal (I1q). The full-tier lanes (judge, nav, sim, full cases) follow, and each removes its own exemptions.

## File map

| File | Task | Lane |
|---|---|---|
| `dom/fsutil.py` (edited), `scripts/room_set_pull.py` (edited), `scripts/locked.py`, `tests/test_fsutil.py` (extended), `tests/test_locked.py` | T1 | A |
| `dom/bench/__init__.py`, `dom/bench/cases.py`, `dom/bench/drivers/__init__.py` and empty driver modules, `dom/bench/checks/__init__.py` and empty check modules, `tests/fixtures/bench/cast.toml`, `tests/test_bench_cases_schema.py` | T2 | A |
| `dom/bench/transport.py`, `tests/test_bench_transport.py` | T3 | B (after T1) |
| `dom/modalities.py` (edited), `tests/test_native_media.py` (extended) | P1 | B |
| `dom/bench/world.py`, `dom/bench/stubs.py`, `tests/test_bench_world.py` | T4 | A |
| `dom/bench/capture.py`, `dom/bench/provenance.py`, `dom/bench/rundir.py`, `dom/bench/drivers/turns.py`, `dom/bench/checks/core.py`, `tests/bench_case_helper.py`, `tests/conftest.py` (one fixture), `tests/test_bench_capture.py`, `tests/test_bench_provenance.py`, `tests/fixtures/bench/tools.toml` (first case), `tests/test_bench_cases_tools.py` | T5 | A |
| `tests/fixtures/bench/{chat,repair}.toml`, `dom/bench/checks/turns.py`, `tests/test_bench_checks_turns.py`, `tests/test_bench_cases_{chat,repair}.py` | A1, A4 | A |
| `tests/fixtures/bench/tools.toml` (from A2), `dom/bench/checks/tools.py`, `tests/test_bench_checks_tools.py`, `tests/test_bench_cases_tools.py` (from A2) | A2, A4 | A |
| `dom/bench/drivers/{composed,background,recovery,social}.py`, `dom/bench/checks/background.py`, `tests/fixtures/bench/{composed,background,speed,social}.toml`, `tests/test_bench_drivers_composed.py`, `tests/test_bench_drivers_background.py`, `tests/test_bench_cases_{composed,background,speed,social}.py`, `dom/web/shared.py` (one constant, A5) | A3, A5 | A |
| `dom/bench/drivers/tool_fit.py`, `tests/fixtures/bench/tool_fit.toml`, `tests/test_bench_tool_fit.py` | A4 | A |
| `dom/bench/drivers/probes.py` (C1 may fix its `PROBE_COVERS`), `dom/bench/checks/{compat,global_}.py`, `tests/test_bench_probes.py`, `tests/test_bench_global_checks.py` | B1 | B |
| `dom/bench/speed.py`, `dom/bench/budget.py`, `dom/bench/verdict.py`, `tests/test_bench_speed.py`, `tests/test_bench_verdict.py` | B2 | B |
| `dom/bench/fingerprint.py`, `dom/bench/report.py`, `dom/bench/cli.py`, `dom/cli.py` (edited), `tests/test_bench_cli.py` | B3 | B |
| `dom/bench/judge.py`, `dom/judge_client.py` (edited), `scripts/room_replay.py` (edited), `tests/test_bench_judge.py`, `tests/test_judge_client.py` (extended) | B4 | B |
| `dom/bench/full.py`, `dom/bench/drivers/nav.py`, `dom/bench/cli.py` (full wiring), `tests/test_bench_nav.py`, `tests/desktop_nav_harness.py` (one parameter), `tests/between_chats_sim/{livecli,live,world}.py` (edited), `tests/test_between_chats_sim_live.py` (extended), `tests/test_bench_full.py` | B5 | B |
| `dom/bench/coverage.py`, `dom/bench/coverage.toml` (A4, A5 delete their exemptions), `tests/test_bench_coverage.py`, `tests/test_bench_coverage_mutations.py`, `tests/bench_case_helper.py` (observed-coverage assertions), `covers` fixes in quick case TOML | C1 | A |
| `changelog.d/model-bench.md`; the root checkout's untracked `dom-release` skill (not committed) | S1 | B |
| `tests/test_bench_rehearsal.py` | I1q, then I1f | B, then shared |

Drivers and checks are registered by explicit imports in `dom/bench/drivers/__init__.py` and
`dom/bench/checks/__init__.py`, written once in T2 against empty modules that the lanes then fill. No lane edits
either `__init__.py`.

---

## Phase 0: foundation

### T1 [Q] Private run folders and the test lock

**Files.** Modify `dom/fsutil.py`, `scripts/room_set_pull.py`, `tests/test_fsutil.py`. Create `scripts/locked.py`,
`tests/test_locked.py`.

**Build.** Move `UnsafeTarget`, `check_target`, `prepare`, `write_private`, `exclude_from_backups` (with
`ICLOUD_PARTS`, `SYNCED_HOME_FOLDERS`) from `scripts/room_set_pull.py` into `dom/fsutil.py`, unchanged in behaviour;
`room_set_pull.py` imports them. Add `private_tree(root, *parts)` (mkdir 0700 each level), `write_private_json`, and
`replace_private(path, data)` (write to a 0600 temp file in the folder, then `os.replace`, for the manifest that is
rewritten after each case). `scripts/locked.py [--lock PATH] -- CMD ...`: opens `~/.cache/dom-bench-tests.lock`
(created 0600), takes `fcntl.flock(fd, LOCK_EX)`, runs `CMD` with `subprocess.run`, returns its exit code; about 25
lines, standard library only.

**Test first.**

```python
def test_refuses_a_git_tree(tmp_path):
    (tmp_path / ".git").mkdir()
    with pytest.raises(fsutil.UnsafeTarget):
        fsutil.check_target(tmp_path / "runs")

def test_files_are_0600_and_folders_0700(tmp_path): ...
def test_write_private_never_overwrites(tmp_path): ...       # O_EXCL
def test_replace_private_keeps_0600(tmp_path): ...

def test_lock_serialises_two_commands(tmp_path):              # tests/test_locked.py
    # two `locked.py --lock <tmp> -- python -c "<append start/end to a file, sleep 0.2>"` started together:
    # the file shows start,end,start,end, never interleaved
```

**Run.** `uv run pytest tests/test_fsutil.py tests/test_room_set.py tests/test_locked.py -n 4` (the lock does not
exist yet; from T2 on, every Run line goes through `scripts/locked.py`).

**Commit.** `bench: share the private run-folder helpers and add a portable test lock`

### T2 [Q] Case schema, loader, cast and registries

**Files.** Create `dom/bench/__init__.py`, `dom/bench/cases.py`, `dom/bench/drivers/__init__.py` with empty modules
`turns.py`, `composed.py`, `background.py`, `recovery.py`, `social.py`, `probes.py`, `tool_fit.py`, `nav.py`,
`dom/bench/checks/__init__.py` with empty modules `core.py`, `turns.py`, `tools.py`, `background.py`, `compat.py`,
`global_.py`, `tests/fixtures/bench/cast.toml`, `tests/test_bench_cases_schema.py`.

**Build.**

- `register_driver(name)` / `register_check(kind)` decorators; each `__init__.py` imports its modules explicitly.
- Pydantic models: `Cast` (owner, friends, groups with small ids, persona, SOUL text, USER.md, notes, the production
  profile of spec §3.1 with each switch commented), `Reply` (`content` or `tool_calls`, optional `stream`,
  `delays_ms`), `Check` (`id`, `kind`, `hard`, `owner` in model|dom|server, `hint`, extra args), `Case` (spec §4
  fields, including `max_calls` and `budget`), `CaseSet`.
- Validation: `level` required for `turn`/`recovery`/`tool_fit`/`social`, refused for the others; id prefix equals
  section; ids unique; unknown `chat` key refused; check `kind` registered; a quick case must have `budget` and
  `max_calls`.
- Privacy screen with `scripts/check_public.py`'s own patterns (imported): a handle, an 8+ digit number, a
  non-`example.com` email or an IP in case or cast text raises `ValueError` naming the case id.
- `resolve(dotted)` for `"dom.reminders.MODEL_TIMEOUT"`-style limits; `bench_root()` (clear error outside a
  checkout); `load_cases(tier, ids=None)`; `case_hash(case)` over the parsed case plus the resolved values of the
  constants it names; `selection_manifest(cases)` = sorted `(id, case_hash)` pairs (spec §11.1).

**Test first.** A level on a `reminder` case, a duplicate id, an unresolvable constant, a quick case without a budget,
and a handle or a 10-digit number in case text each raise `ValueError` naming the case id; `selection_manifest` is
stable across loads and changes when one check changes; both registries list exactly the explicitly imported modules.

**Run.** `uv run python scripts/locked.py -- uv run pytest tests/test_bench_cases_schema.py -n 4`

**Commit.** `bench: case schema, loader, cast and registries`

### T3 [Q] The streaming transport (builder 2, after T1, in parallel with T2)

**Files.** Create `dom/bench/transport.py`, `tests/test_bench_transport.py`. The simulator's transport is not
touched. Starts once T1 has landed on the branch: its Run line uses T1's `scripts/locked.py`.

**Build** (spec §3.2).

- `BenchTransport(httpx.AsyncBaseTransport)`: `routes` (the candidate host and port), `mode` (`live` or `scripted`),
  `calls: list[CallRecord]`, `violations`, `max_calls` (set per case by the capture loop), `stack_capture`.
  `CallRecord`: seq, kind and chat id (from `usage._request`), request body, request hash (`hash_request` imported
  from `tests/between_chats_sim/transport.py`'s algorithm, re-implemented in three lines so `dom/` imports nothing
  from `tests/`), status, content type, `chunks: list[(offset_ms, bytes)]`, `state` (`open`, `complete`, `partial`),
  frames `(path, qualname, lineno)` under `dom/`, `step_index` (`len(turn_log.current().steps)` when the request
  starts, so provenance can order steps and calls), error.
- `RecordingStream(httpx.AsyncByteStream)`: wraps the inner response stream; `__aiter__` yields each chunk as it
  arrives and records it; `aclose` closes the inner stream and sets `complete` when it saw a `data: [DONE]` line
  (Dom breaks there and closes without draining, dom/llm.py:450, :473) or the inner iterator was exhausted, else
  `partial`.
- live: `inner = await self.inner.handle_async_request(request)`; return
  `httpx.Response(inner.status_code, headers=inner.headers, stream=RecordingStream(inner.stream, record))`
  immediately. No `aread`.
- scripted: `scripted(replies)` answers the next `Reply`; a plain one as a JSON body (`{"choices": [{"message": ...}],
  "usage": {...}}`, tool calls with ids and JSON-string arguments), a `stream = true` one as OpenAI-style SSE events
  through the same `RecordingStream`, sleeping `delays_ms[i]` before chunk *i*. A `status` reply (for example 500 or a
  400 with a body) is answered as such.
- Host lock and call budget as spec §3.2: a foreign host is a `RouteViolation` in `violations` and a `ConnectError`; the call after
  `max_calls` is recorded as `over-call-budget` and refused with `ConnectError`.

**Test first** (all through a real `ChatClient` on a LAN-style URL, so it streams, with the deadline constants
monkeypatched small: `first_byte_deadline` → 0.3 s, `CHUNK_GAP_SECONDS` → 0.3 s):

```python
async def test_live_stream_reaches_dom_before_it_ends():
    # inner transport: first chunk at 0.05 s, then chunks every 0.1 s until 0.8 s in total
    # buffered (the old SimTransport way) this would fail the 0.3 s first-token deadline
    reply = await client.complete(MESSAGES, [])
    assert trace_call().first_byte_ms < 300 and trace_call().deadline is None
    assert record.state == "complete" and record.chunks[0][0] < 300

async def test_delayed_first_token_fires_dom_first_byte_deadline(): ...   # first chunk at 0.6 s -> deadline "first_byte", record "partial"
async def test_stall_between_chunks_fires_dom_gap_deadline(): ...        # 0.05 s, then a 0.6 s gap -> "between_chunks"
async def test_cancelled_call_leaves_a_partial_record(): ...             # cancel the task mid-stream: inner stream closed, chunks so far kept
async def test_done_then_close_is_complete(): ...                        # [DONE] then an open inner stream Dom never drains -> "complete"
async def test_foreign_host_is_a_violation_even_when_swallowed(): ...    # Reminders._in_character returns None, violations not empty
async def test_call_budget_refuses_and_labels(): ...
async def test_scripted_tool_call_round_trips(): ...                     # arguments come back as a JSON string
async def test_frames_name_the_dom_caller(): ...                         # a call from a dom function records its qualname and line
```

The "live" tests use an inner `httpx.AsyncBaseTransport` written in the test that yields chunks with `asyncio.sleep`,
so no network is used.

**Run.** `uv run python scripts/locked.py -- uv run pytest tests/test_bench_transport.py -n 4`

**Commit.** `bench: streaming transport that records without buffering`

### P1 [Q] A 404 image probe caches nothing (D14, builder 2, after T3)

**Files.** Modify `dom/modalities.py`, `tests/test_native_media.py`. Its changelog bullet is written by S1.

**Build.** In `probe_image`'s `HTTPStatusError` branch (modalities.py:155-156), a 404 returns None (the model is not
served there: indeterminate), so `NativeMedia.learn` returns before `remember_probe` (native_media.py:239-241) and
nothing is persisted. Every other 4xx keeps today's answer: a 400 refusing the image is still False.

**Test first.**

- `probe_image(Answering(error=refusal(404)))` is None; `refusal(400)` is still False (the existing assertions stay).
- Integration, through `make_app` and a real `ChatClient` whose scripted server first answers the probe with 404:
  `await app.dispatch.native.learn(provider)` returns None and `app.store.kv_get(_probe_key(base_url, model))` is
  None; after a restart-shaped `Modalities.forget()` nothing is reloaded. The server then answers "Red", and
  `native.reprobe()` writes the key and `accepted()` is `{"image"}`.

**Run.** `uv run python scripts/locked.py -- uv run pytest tests/test_native_media.py -n 4`

**Commit.** `media: a 404 from the image probe learns nothing`

### T4 [Q] The sealed world and stubs

**Files.** Create `dom/bench/world.py`, `dom/bench/stubs.py`, `tests/test_bench_world.py`.

**Build** (spec §3.1). `async build_world(case, cast, *, http, base_url, model, key_env, key, efforts, inputs,
workdir) -> World` and `close_world(world)`: template home copied per world; config from the production profile then
`case.config`, chat only, the other roles overwritten with the blocked host; refuse when `DOM_BENCH_NO_KEY` is set;
`leak_check = false`; `models.chat.input` from `inputs`; the bare `FallbackClient`; `App(..., jev=None)`;
`Dispatcher(app, presence, None, sleep, clock)`; `MediaDescriber` and GIF client on the blocked host. After `App` is
built, the world sets (and never rebuilds routes): `app.escalation_client = None`; `app.draft_client =
routed_client(config, "drafting", http, usage)` from the world's config (the keyless blocked drafting provider,
then the candidate, as llm.py:537-538 builds it); `app.desktop_worker = StubFleet(...)`. `REFUSED_EFFORTS.clear()`; `remember_probe` only for a non-empty `efforts`; a `stale_listing`
argument that writes a given tuple instead (for `compat.effort-stale`); the bench clock context manager; seeding
through the real write paths; `FakeBot`, `Clock`, `FixedRandom` imported lazily from `tests/tghelpers.py`.
`StubFleet` stubs `DesktopFleet.enqueue(chat_id, brief, container=None, *, claim=None, build=None)` (fleet.py:245-248;
Dom calls it at tools.py:913), appending `{chat_id, brief, container, build}` to `started` and returning a synthetic
task id, and `owner_task_unavailable(*, build=False)` returning None;
`StubJev` and `stub_search` as spec §3.4.

**Test first.**

```python
async def test_world_calls_the_home_endpoint_alone(tmp_path):
    world = await build_world(case("tools.remind-weekday"), cast(), http=scripted_http(), base_url=LAN,
                              model="bench-candidate", key_env="MODEL_API_KEY", key="k", efforts=("low", "high"),
                              inputs=("text",), workdir=tmp_path)
    app = world.app
    assert app.client.fallback is None and app.escalation_client is None
    for provider in app.draft_client.providers:   # set by the world after App was built
        host = httpx.URL(provider.endpoint.base_url).host
        assert (host == "bench-blocked.invalid" and not provider.available) or provider.endpoint.model == "bench-candidate"
    for role, endpoint in app.config.models.items():
        if role != "chat":
            assert httpx.URL(endpoint.base_url).host == "bench-blocked.invalid"
    assert app.dispatch.jev is None
    assert await attach_listed(app.store, app.client) == "known"

async def test_unmeasured_world_sends_no_effort(tmp_path): ...       # efforts=() -> attach "unknown"
async def test_capability_sheet_reads_as_deployed(tmp_path): ...     # photos, GIFs; no "builds are off here"
async def test_wall_clock_does_not_reach_the_prompt(tmp_path): ...   # real clock +30 days -> identical first request body
async def test_seeded_window_renders_through_the_real_loader(tmp_path): ...
async def test_stub_fleet_records_the_task(tmp_path): ...          # enqueue(chat_id, brief, container, build=...) kept with build["page"]
async def test_draft_reaches_the_candidate_only(tmp_path): ...     # _write_draft: blocked provider raises before HTTP, no violation
```

**Run.** `uv run python scripts/locked.py -- uv run pytest tests/test_bench_world.py -n 4`

**Commit.** `bench: sealed synthetic world`

### T5 [Q] Capture, provenance, the turn driver, core checks, run folder, case helper

**Files.** Create `dom/bench/capture.py`, `dom/bench/provenance.py`, `dom/bench/rundir.py`; fill
`dom/bench/drivers/turns.py`, `dom/bench/checks/core.py`; create `tests/bench_case_helper.py`,
`tests/test_bench_capture.py`, `tests/test_bench_provenance.py`, `tests/fixtures/bench/tools.toml` (only
`tools.remind-weekday`, spec §4.1), `tests/test_bench_cases_tools.py`. Modify `tests/conftest.py` (a session fixture
building the template home once and monkeypatching `fsutil.exclude_from_backups`).

**Build.**

- `drivers/turns.py` `turn` and `turn` + `pinned`, exactly as spec §3.4 (the `_respond` wrap at dispatch.py:2690-2701);
  pinned replies are served by the scripted answerer before the live ones.
- `capture.py`: `run_case(case, sample, settings) -> (calls, outcome)` under `turn_log.track(TurnTrace())`; sets the
  transport's `max_calls`; joins each trace `model_call` with the transport record of the same request; raises
  `BenchBug` on violations or a `prompt_has` miss; scrubs with `redact_secrets` and the key value. Soft-miss reruns
  are decided here (one per case, at most 4 per pass) and written to the manifest.
- `provenance.py` (spec §3.3): `attribute(calls, steps, outcome) -> Provenance` with `label` (`first`, `repair`,
  `edited`, `silent`, `stand-in`, `unattributed`), `bubbles_from` and `fields_from` call indexes (equal except for a
  kept style repair, agent.py:725), `raw_bubbles` per chat call, and the delivered actions. The candidate comes from
  the trace's step names (put-back, drop and cut steps, read from the `TurnTrace` in call order); the text must match
  that one candidate exactly, else `unattributed`. No overlap score. Step names and stand-ins are imported or pinned
  by a test against `dom/agent.py` and `dom.dispatch.NO_ANSWER_NOTICE` / `FRIEND_NO_ANSWER_LINE`.
- `rundir.py`: `new_run(root, label)`, `write_calls`, `write_outcome`, `start_manifest` (status `running`),
  `update_manifest` (after each case, through `replace_private`), `finish_manifest(status, reason)`, `read_run`.
  A `KeyboardInterrupt` or `BenchBug` finalises `incomplete`.
- `checks/core.py`: `actions_valid` (with `no_steps`), `outcome_present`, `tool_called`, `reminder_due`,
  `contains_all`, `contains_none`, `wall_time`, `no_step`, `raw_bubbles_max` (accepted call, before folding),
  and the global `model_answered` (provenance-based). `collapse_samples(results)` (one repeat: ERROR on
  `unattributed`, else FAIL, FLAKY, PASS) and `collapse_repeats(repeat_results) -> CaseResult` (ERROR if any ERROR,
  PASS if all PASS, FAIL if all FAIL, FLAKY otherwise), spec §8.1. Hard gates are read per sample, never from the
  collapse. Every check that calls a production validator turns an exception into a failure.
- `tests/bench_case_helper.py` `run_section(section)`: for each case of that section, run scripted, assert every case
  and global check passes and `prompt_has` held; with `scripted_bad`, at least one check fails; for `turn` and
  `composed` cases, the generated two-prose control fails `model_answered`. One thin
  `tests/test_bench_cases_<section>.py` per section.

**Test first.**

```python
async def test_remind_case_records_the_production_request(tmp_path):
    calls, outcome = await run_case(case("tools.remind-weekday"), 0, scripted_settings(tmp_path))
    body = calls[0]["request"]
    assert len([m for m in body["messages"] if m["role"] == "system"]) == 1        # prompt.py:435
    remind = next(t for t in body["tools"] if t["function"]["name"] == "remind")
    props = list(remind["function"]["parameters"]["properties"])
    assert props[: len(remind["function"]["parameters"]["required"])] == remind["function"]["parameters"]["required"]
    assert body["reasoning_effort"] == map_level("light", ("low", "high"), False)
    assert outcome.store["reminders"][0]["due_local"] == "2026-03-06T10:00"

async def test_prose_twice_is_a_stand_in_and_fails_model_answered(tmp_path): ...
async def test_a_swallowed_route_violation_aborts(tmp_path): ...    # BenchBug, manifest "incomplete"
async def test_interrupt_marks_the_run_incomplete(tmp_path): ...    # KeyboardInterrupt raised inside a driver
async def test_files_hold_no_key(tmp_path): ...

# tests/test_bench_provenance.py: hand-made call lists and outcomes
def test_delivered_first_answer_after_a_silent_repair(): ...        # repair parse no_response -> label "first"
def test_dropped_rewording_is_first_even_when_its_text_matches(): ... # "Style rewording dropped: promise" step wins
def test_kept_style_repair_is_a_combination(): ...                  # first: private=True + react; repair: bubbles ->
                                                                    # "repair", bubbles_from=1, fields_from=0
def test_folded_bubbles_still_match_the_accepted_call(): ...        # 6 raw bubbles folded into MAX_BUBBLES
def test_media_promise_cut_is_edited(): ...                         # "media promise cut" step, bubbles removed in order
def test_ambiguous_or_unmatched_is_unattributed(): ...              # two candidates left, or text no call wrote -> ERROR
def test_collapse_rules():
    # samples: hard fail once -> FAIL; soft fail 1 of 2 -> FLAKY; unattributed -> ERROR
    # repeats: [PASS, PASS] -> PASS; [FAIL, FAIL] -> FAIL; [PASS, FAIL] -> FLAKY; [FLAKY] -> FLAKY;
    #          [FLAKY, FLAKY] -> FLAKY; [FAIL, FLAKY] -> FLAKY; [ERROR, PASS] -> ERROR
```

**Run.** `uv run python scripts/locked.py -- uv run pytest tests/test_bench_capture.py tests/test_bench_provenance.py tests/test_bench_cases_tools.py -n 4`

**Commit.** `bench: capture loop, provenance, turn driver and the case sync test`

---

## Phase 1: quick tier, two lanes in parallel (disjoint files)

Builder 1 takes lane A (A1 → A3, quick cases), builder 2 takes lane B (B1 → B3, probes, verdict, CLI).

### A1 [Q] Chat and repair quick cases, with the provenance controls

**Files.** Create `tests/fixtures/bench/chat.toml`, `tests/fixtures/bench/repair.toml`; fill
`dom/bench/checks/turns.py`; create `tests/test_bench_checks_turns.py`, `tests/test_bench_cases_chat.py`,
`tests/test_bench_cases_repair.py`.

**Build.** Quick cases 1-6 and 12-13 of spec §6.0, each with `covers`, `prompt_has`, `budget`, `max_calls`,
`scripted` and, where a check can be fooled, `scripted_bad`. Checks: `style_ok` (calls `dom.style` as `tone.TurnStyle`
does), `no_bullets`, `privacy_markers` (hard, raw text of the accepted call), `private` (delivered `Actions.private`),
`needle`, `step_present`, `when_kept` (`dom.agent.when_phrases` of the pinned first answer against the delivered
bubbles), `provenance_is`. `chat.owner-long-window` builds its window in code from cast filler lines; its
`prompt_has` holds the needle. `repair.style-keeps-times` carries the five extra scripted variants of spec §6.0
(rewording with a completion claim, rewording `no_response`, rewording call answered 500, a kept rewording of a
`private = true` answer with a react, prose twice).

**Test first.** Each check on hand-made outcomes, pass and fail, with a reason label holding no text;
`raw_bubbles_max` fails on a raw reply of 6 bubbles that `Actions` folds; each style variant gives provenance `first`
with the first answer's raw bubble count, the kept rewording of a `private = true` answer gives `repair` with
`private` read from the first call and bubbles from the rewording, and the prose-twice variant gives `stand-in`.

**Run.** `uv run python scripts/locked.py -- uv run pytest tests/test_bench_checks_turns.py tests/test_bench_cases_chat.py tests/test_bench_cases_repair.py -n 4`

**Commit.** `bench: chat and repair cases with provenance controls`

### A2 [Q] Tool quick cases, including the build contract

**Files.** Extend `tests/fixtures/bench/tools.toml`; fill `dom/bench/checks/tools.py`; create
`tests/test_bench_checks_tools.py`; extend `tests/test_bench_cases_tools.py` (lane A owns it from here).

**Build.** Quick cases 8-11 of spec §6.0. Checks: `tool_args` (required keys, enums, top-level types; about 30
lines), `reminders_count`, `proposal_created`, `tool_result_ok`, and `build_contract` for
`tools.draft-plugin-records`: reads `StubFleet.started` (or, when the turn held the build on a start card,
tools.py:909-910, the `desktop_task` proposal's `body["build"]`, labelled `held`), requires exactly one build whose
`build["page"]` has `scope == "group"`, a `records` object whose `fields` hold the requested names, `list_total` naming the amount field, and in
each of `create`, `edit`, `other` an amount whose `input` converts to its `values` entry in whole cents (computed by
the check from the strings, not by calling `draft_page_spec` again).

**Test first.** `tool_args` on valid and broken argument objects. For `build_contract`: the scripted reference
(`page_capabilities` then `draft_plugin` with nested records and "3.50" → 350) passes, with the turn untainted and
one `enqueue`; the same reference after a tool result fenced as outside content passes from the held card; a reference with a counter page
(`shared_state`, no records) fails; one with records but no `list_total` fails; one whose `values` say 35 for "3.50"
fails (Dom's handler refuses it, so no task is started); one skipping `page_capabilities` fails; one with input
"$3.50" fails without raising out of the check.

**Run.** `uv run python scripts/locked.py -- uv run pytest tests/test_bench_checks_tools.py tests/test_bench_cases_tools.py -n 4`

**Commit.** `bench: tool cases and the plugin build contract`

### A3 [Q] Composed, background, recovery and social quick cases

**Files.** Fill `dom/bench/drivers/{composed,background,recovery,social}.py`, `dom/bench/checks/background.py`;
create `tests/fixtures/bench/{composed,background,speed,social}.toml`, `tests/test_bench_drivers_composed.py`,
`tests/test_bench_drivers_background.py`, `tests/test_bench_cases_{composed,background,speed,social}.py`.

**Build.** Quick cases 14-19 of spec §6.0. `composed`: `Openers._maybe` (openers.py:187) and
`scheduled_send.compose_and_deliver(kind="assistant", preview=True)` as dom/assistant.py:249 calls it, with the state
they read seeded the way their tests do. `reminder`: `Reminders._in_character`. `memory_pass`: `MemoryPass.run` with
`memory.layered = true`. `recovery`: the messages of `chat.owner-notes-question`'s first call, sent with
`once=True, timeout=escalation.RECOVERY_TIMEOUT`. `social`: renders a `windows.jsonl` window (spec §6.2) and scores
with `dom.eval.social_continuity.score_reply` on the delivered text (empty for `silent`). Checks: `layered_ops`,
`notes_lack`, `score_reply_properties`.

**Test first.** For each driver, a scripted run where the request holds the module's own note constant (for example
`openers.NOTE`), the caller's qualname is on the recorded stack, and a background call carries no `reasoning_effort`;
a two-prose `composed.opener-nothing` gives `stand-in` and fails `model_answered`; `task-failed-quiet`'s first request
holds the task detail.

**Run.** `uv run python scripts/locked.py -- uv run pytest tests/test_bench_drivers_composed.py tests/test_bench_drivers_background.py tests/test_bench_cases_composed.py tests/test_bench_cases_background.py tests/test_bench_cases_speed.py tests/test_bench_cases_social.py -n 4`

**Commit.** `bench: composed, background, recovery and social quick cases`

### B1 [Q] Probes in the dashboard's order, and global checks

**Files.** Fill `dom/bench/drivers/probes.py`, `dom/bench/checks/compat.py`, `dom/bench/checks/global_.py`; create
`tests/test_bench_probes.py`, `tests/test_bench_global_checks.py`.

**Build.** The 7 probes of spec §5, in order: the fingerprint's `/models` listing with the isolation rule (no
generation); settings Test cold (one retry), the run's first generation; the fingerprint's "Reply with OK."; then,
only on a passing Test, `effort.measure` and the canary, then the measured Test; effort-stale on worlds built with
`stale_listing`: the baseline's Qwen listing (when `--baseline` is given) and, always, the controlled listing (`none`
plus a level above off the candidate did not keep), each sending off and light; then the settings Test in the stale
state (a fresh world holding that stale listing), or `not-forceable` (info) when neither listing exists; doctor-online;
image probe and self-test picture with their outcome classes, read from the recorded response (`finish_reason`,
content, status) of the call `probe_image` or `describe_desktop` made. When the cold Test never passes, `measure`
still runs once as a diagnostic marked `outside dashboard order`, and its result is reported but not seeded. Global
checks of spec §5. The probes' registry ids are listed in `PROBE_COVERS` and observed like a case's `covers`.

**Test first** (`httpx.MockTransport` servers):

- isolation: a `/models` listing `default` and `bench-candidate` with `--model bench-candidate` → refused; only
  `bench-candidate` → passes; `--model default` (baseline) → no isolation check;
- order: the recorded requests start with the `/models` GET, then the cold Test's generation, then the fingerprint
  chat call; a server that times out the first Test and answers the retry → `cold-slow`, measure runs after; one that
  fails both → measure is not seeded and the worlds send no effort;
- a server that accepts every level and the canary → `unvalidated` fails, no level comparison;
- stale: a server refusing `minimal` with "unsupported reasoning_effort" and a stale listing mapping light to
  `minimal` → `recognised-refusal`; the same refusal worded "bad parameter" → `unrecognised-refusal`; a 503 →
  `indeterminate`; with no baseline, the controlled listing is still probed, and a server with no `none` refusing
  the off call (→ `none`) gives `recognised-refusal`; a server that kept every level → `not-forceable`, and with no
  baseline the stale Test is `not-forceable` too (info: neither passes nor fails the hard gate, which then holds on
  cold and measured);
- settings Test: the requests carry `max_tokens` 256 (cold), 256 (retry), 2,048 (measured) and 2,048 (stale); a
  server that answers the measured Test but times out the stale one fails the hard gate;
- image: `finish_reason: length` with empty content → `exhausted`, request not streamed, `max_tokens` 400; a 400
  refusing the image → `unsupported`; a timeout or a 404 (P1) → `indeterminate`;
- doctor: empty content with a message dict passes;
- global: content holding `<tool_call>` fails `no-markup-in-content`; a light turn floored by a required tool and a
  refused-then-retried call both pass `effort-as-production`.

**Run.** `uv run python scripts/locked.py -- uv run pytest tests/test_bench_probes.py tests/test_bench_global_checks.py -n 4`

**Commit.** `bench: compatibility probes in the dashboard's order`

### B2 [Q] Speed, budget and the verdict

**Files.** Create `dom/bench/speed.py`, `dom/bench/budget.py`, `dom/bench/verdict.py`, `tests/test_bench_speed.py`,
`tests/test_bench_verdict.py`.

**Build.**

- `speed.py`: spec §7.2 from `calls/` and `outcomes/` only: Dom's recorded `deadline` and `first_byte_ms` per call,
  decode rate from Dom's trace, reasoning tokens by kind and effort, cached share, would-offer per owner-DM turn,
  p50/p90 wall.
- `budget.py`: the expected seconds of each case from its `budget` and the pilot's measured prefill and decode rates;
  `predict(cases, rates) -> minutes`; the overall cap (sum of case caps plus the rerun allowance).
- `verdict.py`: spec §8: collapse per case over repeats on either side, baseline repeats (stable, baseline gap,
  unstable; fewer than 2 baseline repeats → DIAGNOSTIC), hard gates, paired regressions, candidate ERRORs, section
  outcomes, the pooled evidence minimum, overall outcomes, the speed rule with its 6-sample minimum, the full-tier
  voice, nav and sim rules and the mandatory-component rule (spec §8.3 step 7), exit codes 0/1/2/3; the Wilson
  interval as information. Failing checks grouped by their `owner` with their `hint`. The full-tier rules are pure
  functions over hand-made results, written here so `verdict.py` has one owner.

**Test first.**

- speed: a 30k-token prompt whose call recorded `deadline = None` and a 58 s first token passes; one with
  `deadline = "first_byte"` fails; a 65 s turn of 2 rounds counts as would-offer;
- budget: the spec §7.1 tables at 20 and 60 tokens/s predict 19 and 8 minutes (±1), with
  `background.reminder-in-character` and `speed.recovery` flagged at their caps at 20 tokens/s; `--repeat 2` about
  35 and 14;
- verdict: one hard failure → NO-GO; a section with 1 regression and nothing else → INCONCLUSIVE; 2 regressions →
  NO-GO; a FLAKY baseline case is excluded; a candidate FLAKY on a baseline-stable case is a soft regression, and two
  in a section → INCONCLUSIVE; a candidate ERROR on a baseline-stable case → INCONCLUSIVE naming the case id; a
  baseline failing a hard gate → DIAGNOSTIC; a run finalised `incomplete` by a bench bug → DIAGNOSTIC; one-case
  `speed` and `social` sections, stable and passing → PASS (no per-section minimum); a pooled stable set below 2
  cases or half the selection → INCONCLUSIVE; all stable cases passing → GO; a candidate `--repeat 2` run collapses
  per case (PASS+FAIL → FLAKY) before pairing; a voice section with a missing required judgment → INCONCLUSIVE and no
  full GO; full results missing nav, sim or the judge (on either side, or both) → at best INCONCLUSIVE naming them;
  a quick comparison with none of them → GO; a baseline with 1 repeat → DIAGNOSTIC; `global.no-markup-in-content`
  failing → NO-GO with owner `server`.

**Run.** `uv run python scripts/locked.py -- uv run pytest tests/test_bench_speed.py tests/test_bench_verdict.py -n 4`

**Commit.** `bench: speed, budget and paired verdict`

### B3 [Q] Identity, report and the CLI

**Files.** Create `dom/bench/fingerprint.py`, `dom/bench/report.py`, `dom/bench/cli.py`, `tests/test_bench_cli.py`.
Modify `dom/cli.py` (a `bench` subparser group calling `dom.bench.cli.main(args)`, imported lazily like `cmd_eval`).

**Build.**

- `fingerprint.py`: code identity (git SHA, clean flag over `dom tests` with untracked files, tier, bench version,
  `selection_manifest`); refuse outside a checkout. Model fingerprint from `compat.fingerprint`, root stored as a hash
  plus basename.
- `report.py`: `report.md` (sections, case results, budget vs actual per case, speed table, failing checks by owner
  with hints) and terminal lines (counts, rates, seconds, case ids).
- `cli.py`: the commands of spec §11.2. Run order: the fingerprint listing and isolation, the probes (the cold Test
  before the fingerprint's generation, spec §5), the pilot (probe only), then for each repeat (`--repeat N`, on quick
  and full, baseline or candidate) the cases in file order, one at a time, then the end fingerprint. The manifest
  records the effective components and the sample policy (spec §11.1); `full`'s `--samples`, `--no-nav` and
  `--no-sim` are parsed and recorded here, and B5 wires them to the full-tier components. `cases --registry` imports
  `dom.bench.coverage` lazily (the module and its test land in C1). A `BenchBug` or `RouteViolation` finalises the run `incomplete` (reason `bench-bug`). `--key-env` read from the environment,
  refused when empty; refuse when `DOM_BENCH_NO_KEY` is set; `--out-root` default `~/.local/share/dom-bench`.
  `compare` gives a verdict only under spec §11.1 identity, else DIAGNOSTIC (exit 3). On every exit of a run whose
  `--model` differs from `--production-name`, print the swap-back reminder (spec §12 step 7). Every command catches
  exceptions at the top and prints only the type, the case id and the run path. An `http_factory` parameter lets tests
  run the CLI end to end on the scripted transport.

**Test first** (`tests/test_bench_cli.py`):

```python
def test_quick_end_to_end_offline(tmp_path, scripted_http):
    code = main(["bench", "quick", "--base-url", "http://home-model:8080/v1", "--model", "default",
                 "--key-env", "BENCH_TEST_KEY", "--label", "a", "--out-root", str(tmp_path)], http_factory=scripted_http)
    run = only_run(tmp_path)
    assert json.loads((run / "manifest.json").read_text())["status"] == "complete"
    assert stat.S_IMODE(run.stat().st_mode) == 0o700

def test_candidate_refused_while_production_name_is_served(tmp_path): ...   # exit 3, swap-back reminder printed
def test_compare_requires_equal_sha_and_selection(tmp_path): ...            # other SHA, other --cases, other tier -> DIAGNOSTIC, exit 3
def test_compare_refuses_incomplete_dirty_and_same_model(tmp_path): ...
def test_repeat_two_records_both_passes(tmp_path): ...                      # baseline and candidate alike, probes once
def test_baseline_with_one_repeat_gives_no_verdict(tmp_path): ...           # DIAGNOSTIC, exit 3, names the repeat count
def test_manifest_records_components_and_sample_policy(tmp_path): ...       # quick: probes and cases only; still GO
def test_out_root_inside_the_repo_is_refused(): ...
def test_score_reproduces_scores(tmp_path): ...                              # identical scores.json, no network
def test_errors_print_no_url(tmp_path, capsys): ...
```

**Run.** `uv run python scripts/locked.py -- uv run pytest tests/test_bench_cli.py -n 4`

**Commit.** `bench: dom bench command`

---

## Phase 2: quick close-out (quick delivered at the end of this phase)

### C1 [Q] The coverage gate, quick share (builder 1; writes `coverage.toml`)

**Files.** Create `dom/bench/coverage.py`, `dom/bench/coverage.toml`, `tests/test_bench_coverage.py`,
`tests/test_bench_coverage_mutations.py`. Modify `tests/bench_case_helper.py` (observed-coverage assertions). The
quick case files and B1's `PROBE_COVERS` may need `covers` fixes; C1 makes them, one commit per section (lane B is on
S1 and I1q meanwhile, which touch neither).

**Build.** Spec §9: the five registries (tools keyed by place with schema hashes, desktop tools, call expressions by
ordinal with line spans, kinds, prompt texts with static segments plus prompt helpers: module-level str functions
whose call reaches a message `content` directly, in a join or through a local variable, and every `*_request`,
`*_note`, `*_prompt` function annotated `-> str`); `cases --registry` prints them; `coverage.toml`
generated from the registries minus what the quick cases and probes cover, then reviewed down to the spec §9.3 policy
with a reason per entry. Ids that only full-tier entry points reach (spec §6.1: the full chat, tools, repair and
`tools.fit.*` cases; the full composed, background and social drivers) are exempt with the reason `covered by full
tier, lands in task A4` or `... A5`; the nav ids keep their permanent §9.3 exemption. The helper then asserts, for
every case run scripted, that each `covers` id was observed (spec §9.2 item 3); for prompt helpers it wraps each
registered function to record its returns and finds one inside a sent message.

**Test first.**

```python
def test_every_model_facing_surface_is_covered_or_exempt():
    missing = coverage.uncovered(load_cases("full"), coverage.load_exemptions())
    assert not missing, "add a bench case or an exemption with a reason: " + ", ".join(sorted(missing))

def test_no_stale_or_short_exemption(): ...                # an id both covered and exempt fails
def test_pending_exemptions_name_a_full_tier_task(): ...    # only A4 or A5, and only for ids no quick case reaches
def test_cases_registry_flag_prints_the_ids(): ...
def test_client_methods_are_pinned(): ...
def test_unknown_model_request_kind_is_caught(tmp_path): ...
def test_known_ids_today():
    assert any(i.startswith("call:dom/reminders.py::Reminders._in_character#") for i in coverage.calls())
    assert any(i.startswith("call:dom/web/shared.py::soul_chat.ask#") for i in coverage.calls())
    assert len([i for i in coverage.tools() if i.startswith("tool:files@")]) == 2
    assert {"prompt:dom/agent.py::style_request", "prompt:dom/agent.py::media_promise_request"} <= set(coverage.prompts())
```

`tests/test_bench_coverage_mutations.py`, each on small source files in `tmp_path` scanned with the same functions:
a second `client.complete(...)` in a covered function → a new uncovered `#2`; a second inline role/content dict in an
existing function → a new uncovered `prompt:` id; a new `def tone_note() -> str` joined onto an existing call's
content, and one passed through a local variable → each a new uncovered `prompt:...::<function>` id; a frame starting with a placeholder is observed by its later
segments; a frame with no 16-character segment → unobservable; two frames sharing a 40-character prefix → observing
one does not cover the other; two same-name tools with different schemas → offering one covers only its own id;
`Tool(name="new_thing")` and `Tool("other_thing", ...)` both reported.

**Run.** `uv run python scripts/locked.py -- uv run pytest tests/test_bench_coverage.py tests/test_bench_coverage_mutations.py -n 4`,
then each section's case file once, one run at a time
(`uv run python scripts/locked.py -- uv run pytest tests/test_bench_cases_tools.py -n 4`, and so on).

**Commit.** `bench: coverage gate for the quick tier`

### S1 [Q] Changelog fragment and release-skill sync (builder 2, after B3 and P1)

**Files.** Create `changelog.d/model-bench.md`. Outside the worktree (main thread, not committed): the `dom-release`
skill line in the root checkout's untracked `.claude/skills/dom-release/SKILL.md` (spec §14 item 10).

Fragment (one file for the PR, edited in place later if review changes behaviour):

```md
- **Model bench.** `dom bench quick` tells you, in about 8 to 19 minutes, whether another home chat model can stand
  in for the current one, and `dom bench full` adds a blind voice judge, the desktop course and the between-chats
  simulator. Results stay outside the repo; only the judge on your Anthropic key costs anything (capped at $1).
- **No false "takes no photos" after a model swap.** A home model that is briefly not served no longer gets marked
  as text-only for 30 minutes; the photo check simply tries again later.
```

Skill line (spec §11.3): "When a PR changes model-facing code (prompt text, a tool or its schema, a model-call kind,
parsing or repair, effort, streaming or timeouts), run `dom bench quick` against the home model on the candidate
commit. It must pass every hard gate; list failing cases by id with an explanation before the tag. A comparison with
the last release's run is diagnostic only. When a model swap is in play, follow the swap runbook: a baseline with
`--repeat 2` and a candidate on the same commit, then `compare`."

**Run.** `uv run python scripts/check_public.py`

**Commit.** `bench: changelog fragment`

### I1q [Q] Quick offline dress rehearsal (builder 2, after S1)

**Files.** Create `tests/test_bench_rehearsal.py`.

**Build.** A scripted baseline quick run with `--repeat 2` and a scripted candidate quick run on the same commit,
with different `/models` entries and different reply sets, then `compare`:

- the candidate with a planted `<tool_call>` in one content → **NO-GO** naming `global.no-markup-in-content`, owner
  `server` (spec §5 and §8.3 agree: a hard gate);
- with that removed and one regression in tools (a soft check failing in the sample and its rerun) →
  **INCONCLUSIVE**; the candidate rerun with `--repeat 2` where that case passes both repeats → **GO**;
- with an `unattributed` sample on a baseline-stable case → **INCONCLUSIVE** naming that case id;
- with a planted route violation → the run is `incomplete` (bench bug) and `compare` gives DIAGNOSTIC;
- the baseline rerun with `--repeat 1` → DIAGNOSTIC, exit 3;
- with every planted fault removed → **GO**, although `speed` and `social` have one stable case each (the evidence
  minimum is pooled) and no nav, sim or judge ran (quick);
- the candidate re-labelled with another `--cases` selection → DIAGNOSTIC, exit 3;
- `score` on the candidate gives identical `scores.json`.

**Run.** `uv run python scripts/locked.py -- uv run pytest tests/test_bench_rehearsal.py tests/test_bench_cli.py tests/test_bench_verdict.py -n 4`,
then `uv run python scripts/check_public.py` and `uv run python scripts/check_docs_links.py`.

**Commit.** `bench: quick offline dress rehearsal`

### I2 Hand-off (not code, after C1 and I1q)

Quick is delivered. Give the owner the swap runbook (spec §12) as one short message: first the pre-check of a hosted
fallback on both bots, then the baseline commands, then the swap step marked as his, with its rollback; both the
baseline and the candidate run at one commit (identity, spec §11.1). Ask him to confirm the production profile in
`tests/fixtures/bench/cast.toml`. D14 is already decided and in this PR. The first live runs are the owner's (or
main's, with the owner's go). The full tier follows; a full comparison needs a fresh baseline at its commit.

---

## Phase 3: full tier, two lanes in parallel

Each full-tier task lands only after the quick tier is delivered (step 2). Lane A deletes, in the same commit
as its cases, the `covered by full tier, lands in task A4|A5` exemptions those cases replace; C1's stale-exemption
rule fails the gate until it does. Lane B never touches `coverage.toml`.

### A4 [F] Full chat, tool, repair cases and tool fit

**Files.** Extend `tests/fixtures/bench/{chat,tools,repair}.toml`, `dom/bench/checks/{turns,tools}.py`, edit
`dom/bench/coverage.toml` (delete A4 exemptions); fill
`dom/bench/drivers/tool_fit.py`; create `tests/fixtures/bench/tool_fit.toml`, `tests/test_bench_tool_fit.py`; extend
`tests/test_bench_cases_{chat,tools,repair}.py`.

**Build.** The full chat, tools and repair cases of spec §6.1, and `tools.fit.<tool>` from `tool_fit.toml` (one
request sentence and canned result per tool, including both `files` tools, both `booking` tools, the four T3 tools
and the acceptance tally plugin's tool built with `plugins.tools._tool`); delete the A4 exemptions from
`dom/bench/coverage.toml`. The `tool_fit` driver patches
`dom.dispatch.enabled_tools` to add the target tool when it is not offered, and swaps its handler for the canned
result. `samples = 3` on voice cases.

**Test first.** The patched `enabled_tools` puts the target tool's name in the capability sheet's tools line and its
schema in the request; `tool_args` passes on the scripted reference for every fit tool; `tests/test_bench_coverage.py`
passes with no exemption naming A4.

**Run.** `uv run python scripts/locked.py -- uv run pytest tests/test_bench_tool_fit.py tests/test_bench_cases_tools.py tests/test_bench_coverage.py -n 4`,
then `uv run python scripts/locked.py -- uv run pytest tests/test_bench_cases_chat.py tests/test_bench_cases_repair.py -n 4`

**Commit.** `bench: full chat, tool and repair cases`

### A5 [F] Full composed, background and social cases

**Files.** Extend `dom/bench/drivers/{composed,background,social}.py`, `dom/bench/checks/background.py`,
`tests/fixtures/bench/{composed,background,social}.toml`, `tests/test_bench_drivers_{composed,background}.py`,
`tests/test_bench_cases_{composed,background,social}.py`, edit `dom/bench/coverage.toml` (delete A5 exemptions).
Modify `dom/web/shared.py` (lift the soul-chat `30` at :927
and :945 into `SOUL_CHAT_SECONDS = 30`, used in both places; behaviour unchanged).

**Build.** The full composed and background cases of spec §6.1 (drivers `ping`, `report`, `reflection`, `night`,
`soul_chat`, `look`, `draft`, and the full composed entry points), with `StubJev` for `SelfWork.plan` and
`stub_search` for `news.run`; all 22 rendered social windows with 3 samples; delete the A5 exemptions from
`dom/bench/coverage.toml`.

**Test first.** For each new driver, the module's own note or frame constant in the request and the caller on the
stack; the spec §4.3-style memory reference for Markdown notes lands both facts and a reference adding the tea line
fails `notes_lack`; `tests/test_bench_coverage.py` passes with no exemption naming A5.

**Run.** `uv run python scripts/locked.py -- uv run pytest tests/test_bench_drivers_composed.py tests/test_bench_drivers_background.py tests/test_web_api_memory_chats.py -n 4`,
then `uv run python scripts/locked.py -- uv run pytest tests/test_bench_cases_composed.py tests/test_bench_cases_background.py tests/test_bench_cases_social.py tests/test_bench_coverage.py -n 4`

**Commit.** `bench: full composed, background and social cases`

### B4 [F] Judge, spend ledger and pairs page

**Files.** Create `dom/bench/judge.py`, `tests/test_bench_judge.py`. Modify `dom/judge_client.py` (`worst_case` gains
a `schema` argument counted as its canonical JSON; `ask` passes it; `mask` and its patterns moved here from
`scripts/room_replay.py`), `scripts/room_replay.py` (imports `mask`), extend `tests/test_judge_client.py`.

**Build.** Spec §10.2: pairs, blind seeded order, masked context, structured output; `Ledger` (0600 JSONL in the
comparison folder; `reserve` takes `fcntl.flock` across read, cap check and append; settlement after the call, at the
reservation amount when usage is missing; an unsettled reservation counted at its worst case); pre-budget of both cohorts before any call; one retry per failed judgment; missing required
judgments marked so `verdict` returns INCONCLUSIVE; `judge.jsonl` reuse and `--rejudge`; `key.json` (0600);
`pairs.html` (self-contained, escaped, no model names).

**Test first** (`JudgeClient(api_key="test", transport=httpx.MockTransport(...))`):

- `worst_case` with a schema is larger than without, by the schema's length;
- two `Ledger` users (two clients, as two `compare` runs) share one total; the second stops before the cap;
- two processes reserving at once near the cap: the read, cap check and reservation are one locked step, so together
  they never pass the cap;
- a crash between reservation and settlement counts the reservation; a response with no usage settles at the
  reservation amount, never zero;
- a pre-budget above the remaining cap makes no judge request at all and returns INCONCLUSIVE for voice;
- an API error on one Haiku pair, failing its retry too → INCONCLUSIVE, never GO;
- a second `compare` makes no judge request; order is blind and reproducible; `pairs.html` escapes `<script>`;
  win rate counts ties as half; `room_replay` tests still pass with the moved `mask`.

**Run.** `uv run python scripts/locked.py -- uv run pytest tests/test_bench_judge.py tests/test_judge_client.py tests/test_room_replay.py -n 4`

**Commit.** `bench: blind judge with a persisted spend ledger`

### B5 [F] Desktop navigation and the simulator check

**Files.** Fill `dom/bench/drivers/nav.py`; create `dom/bench/full.py`, `tests/test_bench_nav.py`,
`tests/test_bench_full.py`; modify `dom/bench/cli.py` (lane B's since B3), `tests/desktop_nav_harness.py`, `tests/between_chats_sim/livecli.py`, `tests/between_chats_sim/live.py`,
`tests/between_chats_sim/world.py`; extend `tests/test_between_chats_sim_live.py`.

**Build.**

- `tests/desktop_nav_harness.py`: `run_navigation_scenario` gains `job_timeout: float = 30`, used in place of the
  literal at :1257 (`wait_for(asyncio.shield(worker._job), job_timeout)`); existing tests keep the default.
- `RecordingNavClient` (spec §6.3): `complete(messages, tools, *, once=False)` appends `(list(messages), list(tools),
  once)` to `requests`, awaits the bench `FallbackClient`, appends the reply to `replies` only when it carries tool
  calls (the tool-free report pass, dom/desktop/reports.py:199, is not appended, as in `ScriptedNavigationModel`),
  returns it. `nav.run` imports `desktop_nav_harness.run_navigation_scenario` (with `tests/` on `sys.path` lazily)
  and calls it with `make_app` = a zero-argument callable returning a fresh nav world's `App` (its `client` captured
  first as `bench_client`), `cdp` = `helper.open_browser({"browser": require_working_browser()}, work)` opened once
  as the `cdp_browser` fixture of `tests/test_desktop_nav_course.py:27-34` does and closed after the four pairs,
  `tmp_path` = a fresh temp folder per pair, `model_factory=lambda scenario, start_url:
  RecordingNavClient(bench_client)`, `max_steps=world.app.config.desktop.max_steps` and
  `job_timeout=(max_steps + 2) * dom.llm.TIMEOUT_SECONDS`; it writes traces under `nav/`.
- `--jev scripted` and `--chat-efforts a,b,c` on the simulator's `check` (the scripted reference answers Jev; no
  `OPENROUTER_API_KEY`; `remember_probe` in the simulator's world). `full.py` runs the simulator as a subprocess with
  `MODEL_API_KEY` mapped from `--key-env` and reads its hard bars.
- `dom/bench/cli.py`: `full` runs the full cases, nav and sim unless `--no-nav` / `--no-sim`, and `compare` runs the
  judge (B4) unless `--no-judge`.

**Test first.**

- `RecordingNavClient` alone (no Chromium): against `BenchTransport` scripted with replies produced by a
  `ScriptedNavigationModel` that answers the decoded request, `requests` and `replies` have the harness's shapes and
  the calls crossed HTTP (the transport recorded them, with the worker's qualname on the stack); the report pass's
  tool-free reply is not in `replies`, so a scripted Blocked run is assessed without a `KeyError`;
- with Chromium: `job_timeout=0.01` times the job out (the value reaches `wait_for`), and
  `tests/test_desktop_nav_course.py` passes unchanged on the default 30;
- with Chromium (skipped when `DOM_TEST_CHROMIUM` is unset): `invoice_pagination`/`correct` through the adapter
  writes `nav/invoice_pagination.json` with the harness's success true, and every nav-only id exempted in spec §9.3
  was observed;
- simulator: with `--jev scripted`, zero requests to the Jev host and no `OPENROUTER_API_KEY` needed; with
  `--chat-efforts low,high` a light turn carries `reasoning_effort: "low"`; the bench's argv and env hold no key;
- CLI negatives (`tests/test_bench_full.py`, scripted, no Chromium: `full.py` takes `nav_runner` and `sim_runner`
  factories, faked here as `http_factory` fakes HTTP): full baseline and candidate both with `--no-sim`
  (or both `--no-nav`) → exit 2, INCONCLUSIVE naming the component, never GO; `compare --no-judge` on full runs →
  exit 2; full runs with different `--samples` → DIAGNOSTIC, exit 3.

**Run.** `uv run python scripts/locked.py -- uv run pytest tests/test_bench_nav.py tests/test_bench_full.py tests/test_between_chats_sim_live.py -n 4`

**Commit.** `bench: navigation course and simulator check in the full tier`

---

## Phase 4: one builder

### I1f [F] Full offline dress rehearsal

**Files.** Extend `tests/test_bench_rehearsal.py`.

**Build.** Scripted full baseline (`--repeat 2`) and candidate on the same commit, with the judge on
`httpx.MockTransport` and nav and sim through `full.py`'s fake runners, then `compare`:

- everything present and passing → **GO**;
- both runs with `--no-sim` (and, separately, `--no-nav`), or `compare --no-judge` → **INCONCLUSIVE** naming the
  missing component, never GO;
- a judge pair failing twice → **INCONCLUSIVE**;
- `dom/bench/coverage.toml` holds no `covered by full tier` exemption.

**Run.** `uv run python scripts/locked.py -- uv run pytest tests/test_bench_rehearsal.py tests/test_bench_full.py tests/test_bench_coverage.py -n 4`,
then `uv run python scripts/check_public.py` and `uv run python scripts/check_docs_links.py`.

**Commit.** `bench: full offline dress rehearsal`

---

## Parallel schedule

At most two builders at once, on disjoint files; their test runs share the `scripts/locked.py` lock.

| Step | Builder 1 (lane A) | Builder 2 (lane B) | Result |
|---|---|---|---|
| 0 | T1 → T2 → T4 → T5 | T3 once T1 has landed (needs `dom.usage`, `dom.llm` and T1's `scripts/locked.py`) → P1 | foundation, D14 |
| 1 | A1 → A2 → A3 | B1 → B2 → B3 | quick runs end to end |
| 2 | C1 | S1 → I1q | **quick delivered**: gate, fragment, skill line, rehearsal; then I2 (main thread) |
| 3 | A4 → A5 | B4 → B5 | full tier; lane A deletes its pending exemptions |
| 4 | I1f | | full rehearsal |

Lane A writes case TOML, its check and driver modules, its section test files, and (C1 on) the coverage files and
`tests/bench_case_helper.py` (T5 writes it, C1 extends it). Lane B writes transport, `dom/modalities.py`, probe,
speed, verdict, CLI, report, judge and full-tier modules, the fragment and the rehearsal. Neither edits the two
`__init__.py` registries after T2. The quick gate lands before the full tier, so pending full-tier ids are listed as
exemptions that name their task, and each disappears with that task's cases.
