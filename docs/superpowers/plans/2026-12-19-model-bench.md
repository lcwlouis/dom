# dom bench implementation plan

> For builders: work task by task, test first. Spec: `docs/superpowers/specs/2026-12-19-model-bench.md` (cited as
> "spec §n"). Branch `feat/model-bench`, stacked on `fix/explorer-and-walkthrough` at 52fbba79.

**Goal.** `dom bench quick|full|probe|score|compare|cases`: a capture-then-score benchmark that runs Dom's real code
against one home chat endpoint and gives GO / NO-GO / GO-WITH-FIXES against a baseline on the same commit.

**Architecture.** Package `dom/bench/`, cases as TOML in `tests/fixtures/bench/` (loaded from the checkout), a
sealed synthetic world per case (temp home from a session template, store, `App`, `Dispatcher` with `jev=None`, the
production profile, a stub desktop fleet), the simulator's transport moved into `dom/bench/transport.py` with a host
lock and call-site stacks (live, scripted, replay of raw bytes), drivers that call production entry points
(`Dispatcher._run_turn` and the composed callers themselves), capture from Dom's own `turn_log` trace, pure checks,
a verdict over `scores.json`. CLI wired into `dom/cli.py` beside `dom eval`.

**Rules for every task.**

- Never call a model, a network API, ssh or the homelab. Tests use the scripted transport or `httpx.MockTransport`.
- Run only the touched test modules, with `-n 4`, through the shared lock so at most one test run per builder pair
  heats the laptop: `flock ~/.cache/dom-bench-tests.lock uv run pytest <files> -n 4`. Never the full suite (the laptop
  overheats). At most two builders at once (see the schedule).
- A lane's Run line names only its own section's case test file (`tests/test_bench_cases_<section>.py`), never all of
  them.
- Synthetic data only. Before every push: `uv run python scripts/check_public.py`. Commits use the repo's noreply
  identity and end with the attribution line from the session.
- No prompt text in the bench. Import constants and call builders; if a test needs a prompt string, read it from the
  module that owns it.
- Owner-visible change gets one fragment: `changelog.d/model-bench.md` (task C3). No `CHANGELOG.md` edit.

**Tiers.** Tasks marked **[Q]** are needed for `dom bench quick`; **[F]** only for `dom bench full`.

## File map

| File | Created in | Owner lane |
|---|---|---|
| `dom/fsutil.py` (private-dir helpers, edited), `tests/test_fsutil.py` (extended) | T1 | foundation |
| `dom/bench/__init__.py`, `dom/bench/cases.py`, `tests/fixtures/bench/cast.toml` | T2 | foundation |
| `dom/bench/world.py`, `dom/bench/stubs.py` | T3 | foundation |
| `dom/bench/transport.py` (moved from `tests/between_chats_sim/transport.py`, which re-exports it) | T4 | foundation |
| `dom/bench/capture.py`, `dom/bench/rundir.py`, `dom/bench/drivers/__init__.py`, `dom/bench/drivers/turns.py`, `dom/bench/checks/__init__.py`, `dom/bench/checks/core.py`, `tests/bench_case_helper.py`, `tests/conftest.py` (one bench fixture), `dom/web/shared.py` (one constant) | T5 | foundation |
| `tests/fixtures/bench/{chat,tools,repair,tool_fit}.toml`, `dom/bench/checks/{turns,tools}.py`, `dom/bench/drivers/tool_fit.py`, `tests/test_bench_cases_{chat,tools,repair}.py` | A1-A3 | lane A |
| `tests/fixtures/bench/{composed,background,social}.toml`, `dom/bench/drivers/{composed,background,social}.py`, `dom/bench/checks/background.py`, `tests/test_bench_cases_{composed,background,social}.py` | A4-A6 | lane A |
| `dom/bench/drivers/{probes,recovery}.py`, `tests/fixtures/bench/{compat,speed}.toml`, `dom/bench/checks/{compat,global_}.py`, `dom/bench/speed.py`, `dom/bench/verdict.py`, `dom/bench/fixes.toml`, `dom/bench/report.py`, `dom/bench/fingerprint.py`, `dom/bench/cli.py`, `dom/cli.py` (edited) | B1-B4 | lane B |
| `dom/bench/coverage.py`, `dom/bench/coverage.toml`, `tests/test_bench_coverage.py`, `changelog.d/model-bench.md` | C1-C3 | lane C |
| `dom/bench/judge.py`, `dom/judge_client.py` (edited), `scripts/room_replay.py` (edited) | F1 | full |
| `dom/bench/full.py`, `tests/between_chats_sim/{livecli,live,world}.py` (edited) | F2-F3 | full |

Drivers and checks are found with `pkgutil.iter_modules` over `dom/bench/drivers` and `dom/bench/checks`, so no lane
edits a shared `__init__.py`. Case TOML files are picked up by name. Test files are named `tests/test_bench_<area>.py`;
each lane owns its own.

---

## Phase 0: foundation (one builder, in order)

### T1 [Q] Private run folders, shared with room_set_pull

**Files.** Modify `dom/fsutil.py`, `scripts/room_set_pull.py`, `tests/test_fsutil.py`.

**Build.** Move `UnsafeTarget`, `check_target`, `prepare`, `write_private` and `exclude_from_backups` (with
`ICLOUD_PARTS`, `SYNCED_HOME_FOLDERS`) from `scripts/room_set_pull.py` into `dom/fsutil.py` unchanged in behaviour;
`room_set_pull.py` imports them. Add `private_tree(root, *parts) -> Path` (mkdir 0700 each level) and
`write_private_json(path, obj)`. Tests monkeypatch `exclude_from_backups` (as `tests/test_room_set.py:169` does), so
no test runs the real `tmutil`.

**Test first** (extend `tests/test_fsutil.py`):

```python
def test_refuses_a_git_tree(tmp_path):
    (tmp_path / ".git").mkdir()
    with pytest.raises(fsutil.UnsafeTarget):
        fsutil.check_target(tmp_path / "runs")

def test_files_are_0600_and_folders_0700(tmp_path):
    root = fsutil.prepare(tmp_path / "bench")
    path = fsutil.private_tree(root, "run", "calls") / "a.jsonl"
    fsutil.write_private(path, b"{}")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700

def test_write_private_never_overwrites(tmp_path): ...  # O_EXCL
```

**Run.** `uv run pytest tests/test_fsutil.py tests/test_room_set.py -n 4`

**Commit.** `bench: share the private run-folder helpers`

### T2 [Q] Case schema, loader and cast

**Files.** Create `dom/bench/__init__.py`, `dom/bench/cases.py`, `tests/fixtures/bench/cast.toml`,
`tests/fixtures/bench/tools.toml` (only `tools.remind-weekday` from spec §4.1 for now),
`tests/test_bench_cases_schema.py`. No `pyproject.toml` change: nothing ships in the wheel.

**Build.**

- Pydantic models: `Cast` (owner, friends, groups with small ids, persona, SOUL text with a public part, USER.md,
  notes, and the **production profile**: the deployment switches of spec §3.1, each commented), `Reply` (`content` or
  `tool_calls`), `Check` (`id`, `kind`, `hard`, extra args kept), `Case` (spec §4 fields, including `think_more` and
  `prompt_has`), `CaseSet`.
- Validation: `level` required for `turn`/`recovery`/`tool_fit`, refused for every other driver; `id` prefix equals
  `section`; ids unique; unknown `chat` key refused; check `kind` must be registered (the registry is filled in T5; the
  loader takes it as an argument so T2 needs no checks yet). `deep` in a group is allowed: `settle` caps it as in
  production.
- Privacy screen in the loader: any Telegram-style handle, number of 8 or more digits, non-`example.com` email or IP address in
  case or cast text raises `ValueError` naming the case id, using `scripts/check_public.py`'s own patterns (imported,
  not copied).
- `resolve(dotted)` turns `"dom.reminders.MODEL_TIMEOUT"` into the live value (import, getattr); a missing name is a
  load error.
- `bench_root()` finds the checkout root (the folder holding `pyproject.toml` and `tests/`) and raises a clear error
  outside a checkout. `load_cases(tier) -> CaseSet` reads every `tests/fixtures/bench/*.toml`.
- `case_hash(case)`: sha256 of the canonical JSON of the parsed case. `case_set_hash()`: sha256 over the files of
  `tests/fixtures/bench/`, `tests/fixtures/social_continuity/windows.jsonl` and, for full, `tests/desktop_nav_harness.py`
  and `tests/between_chats_sim/` (spec §11.1).

**Test first.** Loading the files works; a `level` on a `reminder` driver, a duplicate id, an unresolvable constant
and a case text holding a Telegram-style handle or a 10-digit number each raise `ValueError` naming the case id; `case_set_hash`
is stable across loads and changes when one check changes.

**Run.** `uv run pytest tests/test_bench_cases_schema.py -n 4`

**Commit.** `bench: case schema, loader and fictional cast`

### T3 [Q] The sealed world and stubs

**Files.** Create `dom/bench/world.py`, `dom/bench/stubs.py`, `tests/test_bench_world.py`.

**Build** (spec §3.1). `async build_world(case, cast, *, http, base_url, model, key_env, key, efforts, inputs,
workdir) -> World` and `close_world(world)`:

- `init_home` once per session into a template folder; each world copies the template (`shutil.copytree`) instead of
  running `init_home` and the store migrations again. Write SOUL.md, `private/USER.md`, `memory/MEMORY.md`,
  `memory/HABITS.md`, notes, `[memory] layered` from the cast and `case.seed`.
- Edit `config.toml` like `tests/between_chats_sim/world.py` `_edit_config`, from the cast's production profile then
  `case.config`: chat only (no fallbacks); **overwrite** `triage`, `media`, `drafting`, `search` and `escalation`
  with `base_url = "http://bench-blocked.invalid/v1"`, `api_key_env = "DOM_BENCH_NO_KEY"` (deleting them is undone
  by `validate_config`, config.py:1903-1906); refuse to build when `DOM_BENCH_NO_KEY` is set in the environment;
  `leak_check = false`; set `models.chat.input` from `inputs`.
- `FallbackClient(ChatClient(endpoint(auto), key, http, sleep, usage=UsageRecorder(store, clock)), None)`;
  `handlers.App(..., jev=None)`; close the default dispatcher; `Dispatcher(app, presence, None, sleep, clock)`.
  Attach a `MediaDescriber` and a GIF client pointed at the blocked host (so the capability sheet reads as deployed)
  and `stubs.StubFleet` as `app.desktop_worker`.
- `llm.REFUSED_EFFORTS.clear()`; `model_lists.remember_probe(store, base_url, model, efforts)` only when `efforts` is
  a non-empty tuple (as `model_settings._measure_levels` does).
- Bench clock: pin the direct wall-clock reads in the prompt path (today `dom.memory.prompt` `doubts` and the
  `dom.memory.writer` last-heard mark) to the world clock, through a small context manager in `world.py` that patches
  those modules' `datetime`. No new dependency.
- Seeding: `set_chat_auth_status(..., "approved")`, `resolve_person`, history through `handlers.to_incoming` +
  `handlers._record(app, msg, notify=False)` for people and `store.record_new_message` for Dom's own lines, then
  reminders, goals, desktop tasks, mind items, escalation offer (through each module's own API, as its tests do).
  The world returns the seeded newest message as both a `StoredMessage` and an `IncomingMessage` (for `live`).
- `FakeBot`, `Clock`, `FixedRandom` imported lazily from `tests/tghelpers.py` (with `tests/` put on `sys.path` the
  way `scripts/sim_between_chats.py:28` does).
- `stubs.StubJev(answers)`: `decide(state, questions)` returns the case's answer for each named question, `None`
  for the rest. `stubs.search_results(results)`: a context manager that replaces `dom.webread.gather`.
  `stubs.StubFleet`: `owner_task_unavailable()` returns None; `start`-style calls record what Dom's handler passed and
  never run anything; status reads return fixed synthetic text.

**Test first** (`tests/test_bench_world.py`, scripted http from `httpx.MockTransport`):

```python
async def test_world_calls_the_home_endpoint_alone(tmp_path):
    world = await build_world(case("tools.remind-weekday"), cast(), http=mock_http(), base_url=LAN, model="default",
                              key_env="MODEL_API_KEY", key="k", efforts=("low", "high"), inputs=("text",), workdir=tmp_path)
    app = world.app
    assert app.client.fallback is None and app.draft_client is None and app.escalation_client is None
    for role, endpoint in app.config.models.items():   # starter roles come back; none of them can be reached
        if role != "chat":
            assert httpx.URL(endpoint.base_url).host == "bench-blocked.invalid"
            assert app.config.secret(endpoint.api_key_env) is None
    assert await first(app.dispatch.escalation.turn(...)) is None
    assert app.dispatch.jev is None
    assert await attach_listed(app.store, app.client) == "known"

async def test_capability_sheet_reads_as_deployed(tmp_path): ...  # "understands: text, photos, GIFs, video, voice"; no "plugin builds unavailable"
async def test_wall_clock_does_not_reach_the_prompt(tmp_path): ...  # real clock +30 days -> identical first request body
async def test_seeded_window_renders_through_the_real_loader(tmp_path): ...  # chat_window.load rows == history
async def test_stub_jev_answers_only_named_questions(): ...
```

**Run.** `uv run pytest tests/test_bench_world.py -n 4`

**Commit.** `bench: sealed synthetic world`

### T4 [Q] Host-locked transport with call-site stacks

**Files.** Move `tests/between_chats_sim/transport.py` to `dom/bench/transport.py` (the old module re-exports it, so
the simulator and its tests keep working). Create `tests/test_bench_transport.py`.

**Build** (spec §3.2). Keep `SimTransport`, `ModelCall`, `hash_request`, `RouteViolation` and the answerer contract
as they are; add only:

- A host lock: `routes` maps the candidate host (and port) to `chat`; every other host is blocked, recorded in
  `violations` and answered with `httpx.ConnectError` (the existing behaviour).
- Stack capture: in `handle_async_request`, walk `sys._getframe()` and record each frame under `dom/` as
  `path::qualname` from `frame.f_code.co_qualname` with `.<locals>` stripped; `observed_sites()` returns the set.
- Answerers in `dom/bench/transport.py`: `scripted(replies)` (answers the next `Reply` as `{"choices": [{"message":
  ...}], "usage": {...}}`; tool calls get ids and JSON-string arguments), `live(inner)` (forwards to an
  `httpx.AsyncHTTPTransport` and returns the raw bytes and content type, as `tests/between_chats_sim/live.py` does),
  `replay(recorded)` (answers recorded raw response *i* with its content type after comparing the request hash, else
  raises `Drifted`).

**Test first.** A request to any other host is recorded in `violations` in every mode, even when the caller swallows
the error (call `Reminders._in_character` against a foreign host: it returns None and `violations` is not empty); a
scripted tool-call reply comes back from `ChatClient.complete` with `tool_calls[0].function.arguments` as a JSON
string; a LAN `ChatClient` (streams) reads the scripted plain-JSON body; replay of a recorded `text/event-stream` body
runs `Generic.assemble` again (patch `assemble` to count calls); replay with a changed body raises `Drifted`; a call
made from `Reminders._in_character` is observed as `dom/reminders.py::Reminders._in_character`, and one from the nested
`soul_chat.ask` as `dom/web/shared.py::soul_chat.ask`; the simulator's existing transport tests still pass.

**Run.** `uv run pytest tests/test_bench_transport.py tests/test_between_chats_sim_runner.py tests/test_between_chats_sim_live.py -n 4`

**Commit.** `bench: host-locked transport with scripted and replay modes`

### T5 [Q] Capture loop, the turn driver, core checks, run folder, and the CI sync test

**Files.** Create `dom/bench/capture.py`, `dom/bench/rundir.py`, `dom/bench/drivers/__init__.py`,
`dom/bench/drivers/turns.py`, `dom/bench/checks/__init__.py`, `dom/bench/checks/core.py`,
`tests/test_bench_capture.py`, `tests/bench_case_helper.py`, `tests/test_bench_cases_tools.py`. Modify
`dom/web/shared.py` (lift the soul-chat `30` at :927 and :945 into `SOUL_CHAT_SECONDS = 30`, used in both places;
behaviour unchanged, so lane A5 can resolve it) and `tests/conftest.py` (a session fixture that builds the template
home once and monkeypatches `fsutil.exclude_from_backups`).

**Build.**

- `drivers/__init__.py` and `checks/__init__.py`: `register_driver("turn")` / `register_check("kind")` decorator
  registries, filled by importing every module found with `pkgutil.iter_modules` over the package, so a new lane
  module needs no `__init__` edit. A driver is `async (world, case, sample) -> Outcome`.
- `drivers/turns.py` `turn`: load the window with `chat_window.load`, take `newest` and `live` from the world, build a
  `TurnAttempt(task=asyncio.current_task(), msg_id, trace=current trace, started=clock())` and a synthetic `Triage`
  carrying the case's level as its effort choice and `think_more`, then wrap exactly as `Dispatcher._respond` does
  (dispatch.py:2690-2701): `with model_request("chat", chat_id, partial(dispatch.model_allowed, chat_id)),
  turn_effort(settle_effort(triage, group=scope == "group")):` `attach_listed`, set `source` when not known, then
  `await dispatch._run_turn(chat_id, scope, newest, live, window, until, 0, False, read_habits(home), attempt,
  None, case.followup or [], tier="later")`. `pinned` replies are served by the scripted answerer before the live (or
  scripted) ones.
- `capture.py`: `run_case(case, sample, settings) -> (calls, outcome)` under `turn_log.track(TurnTrace())`; calls are
  the trace's `model_call` events serialised (`request`, `call` dataclass fields, `call.raw.json()` when present,
  `error`) joined with the transport's raw bytes, content type and recorded stack for the same request, plus steps,
  owner events and what the fake bot sent; scrubbed with `dom.secrets.redact_secrets` plus the key value. After the
  driver returns, `run_case` raises `BenchBug` when `transport.violations` is not empty, before anything is scored.
  It also checks the case's `prompt_has` markers against the first request and raises `BenchBug` on a miss.
- `rundir.py`: `new_run(root, label) -> Path` (`<UTC stamp>-<slug>`, via T1 helpers), `write_calls`,
  `write_outcome`, `write_manifest`, `read_run`.
- `checks/core.py`: `actions_valid` (with `no_steps`), `outcome_present`, `tool_called`, `reminder_due` (reads the
  sealed store), `contains_all`, `contains_none`, `wall_time` (resolves the dotted limit), `no_step`, and the global
  `model_answered` (spec §5: fails on a NoFinalAnswer trace, a new "Could not produce a reply" owner event, or a last
  chat call whose raw content `agent.parse_actions` rejects; silence only from a parsed `no_response` or a react).
  Every check that calls a production validator turns an exception into a failure.
- `tests/bench_case_helper.py`: `run_section(section)` parametrizes over that section's cases: run with `scripted`
  replies, assert the driver finished, every case check and every global check passes, and the `prompt_has` markers
  were seen; with `scripted_bad`, at least one check fails; for every `turn` and `composed` case, the generated
  two-prose negative control fails `model_answered`. One thin file per section (`tests/test_bench_cases_<section>.py`
  calling `run_section`), so `--dist loadfile` spreads sections over workers. (Lane C adds the observed-coverage
  assertions to the helper in C2.)

**Test first** (`tests/test_bench_capture.py`):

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

async def test_the_negative_control_fails(tmp_path): ...
async def test_prose_only_model_cannot_pass_silence(tmp_path): ...  # two prose replies: stand-in Actions, model_answered fails
async def test_a_swallowed_route_violation_aborts(tmp_path): ...    # BenchBug, not a scored failure
async def test_files_hold_no_key(tmp_path): ...   # the key value never appears in calls/ or outcomes/
```

**Run.** `uv run pytest tests/test_bench_capture.py tests/test_bench_cases_tools.py tests/test_web_api_memory_chats.py -n 4`

**Commit.** `bench: capture loop, turn driver, case sync test and the soul-chat limit constant`

---

## Phase 1: two lanes in parallel (disjoint files)

Two builders: builder 1 takes lane A (A1 → A6), builder 2 takes lane B then lane C (B1 → B4 → C1 → C3). Each lane
adds its cases to its own TOML files and its own `tests/test_bench_cases_<section>.py`; drivers and checks are
discovered, so no shared file is edited. Ids a lane has not covered yet sit in `coverage.toml` `[[pending]]` with the
owning task (C1), so the gate is green between lanes.

### Lane A1 [Q] Chat cases

**Files.** Create `tests/fixtures/bench/chat.toml`, `dom/bench/checks/turns.py`, `tests/test_bench_checks_turns.py`,
`tests/test_bench_cases_chat.py`.

**Build.** The 16 `chat.*` cases of spec §6.1 (13 quick, 3 full), each with `covers`, `prompt_has`, `scripted` and,
where the check can be fooled, `scripted_bad`. Checks: `bubbles_max` (counts bubbles in the raw content of the
settled final reply in `calls/`, parsed the way `agent.parse_actions` strips fences, and records the folded count),
`style_ok` (calls `dom.style` the way `tone.TurnStyle` does), `no_bullets`, `privacy_markers` (planted markers from
the cast never in bubbles), `private` (parsed `Actions.private`; the raw placement recorded as information), `script`
(dominant Unicode script of the reply), `needle` (long-window recall). `chat.owner-long-window` builds its
~28k-token window from cast filler lines in the seed (generated in code from a fixed list, not stored); its
`prompt_has` holds the needle, so a trimmed or held-back window (`window.blocked`) fails as a harness error.
`chat.owner-think-now` sets `think_more = true`.

**Test first.** Each new check on hand-made outcomes: pass and fail, and a reason label with no text in it;
`bubbles_max` fails on a raw reply of 6 bubbles that `Actions` folds into 4.

**Run.** `uv run pytest tests/test_bench_checks_turns.py tests/test_bench_cases_chat.py -n 4`

**Commit.** `bench: chat turn cases`

### Lane A2 [Q, fit list F] Tool cases and tool fit

**Files.** Extend `tests/fixtures/bench/tools.toml`; create `dom/bench/checks/tools.py`,
`dom/bench/drivers/tool_fit.py`, `tests/fixtures/bench/tool_fit.toml`, `tests/test_bench_tool_fit.py`.

**Build.** The 13 `tools.*` cases (8 quick).

- `tools.draft-plugin-records` is a `turn` case, not `tool_fit`: `StubFleet` and `desktop.builds.enabled` make
  `draft_plugin_unavailable()` None, so the real `page_capabilities` and the real `_draft` handler run; only the
  build start is recorded by the stub. Its scripted reference calls `page_capabilities` then `draft_plugin`. Checks:
  `tool_called` for both, in that order, and `tool_result_ok` (the `draft_plugin` result does not start with
  "error: Not started").
- `tools.event-day` sets `studio.images = true`, `studio.event_day_max_multiplier = 3` and no studio servers, so
  `EVENT_DAY_TOOL` is offered (tools.py:1776-1779).
- `tool_fit` driver: a full owner-DM turn. When the target tool is not in `enabled_tools(app, "owner_dm")`, patch
  `dom.dispatch.enabled_tools` to add it (so the capability sheet, the live line and the request agree), and swap its
  handler for the canned result in `tool_fit.toml`. The plugin tool is built with `plugins.tools._tool(app, plugin,
  tool)` for the `tests/fixtures/acceptance` tally plugin. Scored on any call of the tool within the turn's tool loop.
- Checks: `tool_args` (required keys, enums, top-level types: a ~30-line checker, no new dependency), `goals_changed`
  / `reminders_unchanged`, `proposal_created` (message_chat), `tool_result_ok`, `validator` (a named production
  function; an exception counts as a failure).
- `tool_fit.toml`: one request sentence and canned result per tool in spec §6.2, including both `files` tools, both
  `booking` tools and each of the four T3 tools.

**Test first.** `tool_args` on valid and broken argument objects; the `draft_plugin` scripted reference passes the
real handler, a reference that skips `page_capabilities` fails `tool_result_ok`, and a reference with input "$3.50"
fails without raising out of the check; the patched `enabled_tools` puts the target tool's name in the capability
sheet's tools line.

**Run.** `uv run pytest tests/test_bench_tool_fit.py tests/test_bench_cases_tools.py -n 4`

**Commit.** `bench: tool cases and tool-fit probes`

### Lane A3 [Q] Repair cases

**Files.** Create `tests/fixtures/bench/repair.toml`, `tests/test_bench_cases_repair.py`; add `step_present`,
`when_kept` to `dom/bench/checks/turns.py` (lane A1 file; A3 runs after A1 in the same builder).

**Build.** The 4 `repair.*` cases. `when_kept` compares `dom.agent.when_phrases` of the pinned first answer with the
final bubbles.

**Test first.** In `tests/test_bench_checks_turns.py`: `when_kept` fails when "Fri 10:00" becomes "tonight".

**Run.** `uv run pytest tests/test_bench_checks_turns.py tests/test_bench_cases_repair.py -n 4`

**Commit.** `bench: repair-round cases`

### Lane A4 [Q, some F] Composed turns

**Files.** Create `dom/bench/drivers/composed.py`, `tests/fixtures/bench/composed.toml`,
`tests/test_bench_composed.py`, `tests/test_bench_cases_composed.py`.

**Build.** One driver function per entry point in spec §3.4 (`composed` row), each calling the production caller
itself, with the state it reads seeded (read the caller first): `Openers._maybe` (openers.py:187),
`FollowUps._send` (follow_ups.py:692), `PassOn._card` (pass_on.py:636), `ThinkMore._think` (think_more.py:188),
`scheduled_send.compose_and_deliver(..., preview=True)` with `kind="assistant"` for the brief (as dom/assistant.py:249
calls it) and `kind="job"` for jobs, `Noticings._act_in_chat` (noticings.py:1258). The callers set their own effort
context (none, except the second look at deep). Seed mind items and follow-up rows with the store calls their tests
use (`tests/test_follow_ups.py`, `tests/test_pass_on.py`). `composed.morning-brief` is quick.

**Test first.** For each driver, a scripted run where the request's last user message contains the module's own note
constant (e.g. `openers.NOTE`, `think_more.MORE_NOTE`), the caller's qualname is on the recorded stack, and a
background call carries no `reasoning_effort`; a two-prose run of `composed.opener-nothing` returns `no_response`
from Dom's stand-in and fails `model_answered`.

**Run.** `uv run pytest tests/test_bench_composed.py tests/test_bench_cases_composed.py -n 4`

**Commit.** `bench: composed-turn cases`

### Lane A5 [Q, nights F] Background work

**Files.** Create `dom/bench/drivers/background.py`, `tests/fixtures/bench/background.toml`,
`dom/bench/checks/background.py`, `tests/test_bench_background.py`, `tests/test_bench_cases_background.py`.

**Build.** Drivers `reminder`, `ping`, `report`, `memory_pass`, `reflection`, `soul_chat` (quick) and `night`, `look`,
`draft` (full), per spec §3.4 and §6.5. Checks: `memory_reply_parsed` (no `memory_reply_discarded` event),
`notes_gained` / `notes_lack` (diff of the note files before and after), `layered_ops` (via `memory.writer` results in
the store), `journal_ok` (`reflection._journal_body` accepted, mood in the list), `ping_clean` (`pings.clean` not
None), `report_ok` (no URL, no "live" claim, failed check named), `soul_edit_exact` (`web.shared._edit_problem` is
None). `night` uses `stubs.StubJev` for `SelfWork.plan` and `stubs.search_results` for `news.run`. The soul-chat
limit resolves `dom.web.shared.SOUL_CHAT_SECONDS` (lifted in T5).

**Test first.** Scripted memory-pass reference from spec §4.3 lands both facts; a reference that adds the tea line
fails `no-small-talk`; `reminder` with the nag reference returns no outcome (production refused it).

**Run.** `uv run pytest tests/test_bench_background.py tests/test_bench_cases_background.py -n 4`

**Commit.** `bench: background-work cases`

### Lane A6 [Q 11, F 22] Social continuity

**Files.** Create `dom/bench/drivers/social.py`, `tests/fixtures/bench/social.toml` (one entry per window id with
tier and driver, nothing copied from the window), `tests/test_bench_social.py`, `tests/test_bench_cases_social.py`.

**Build.** Render a `windows.jsonl` case per spec §6.6: a friend-DM turn by default; `task-*` windows as owner-DM
turns with the cast owner as the speaker and the task seeded with its `detail` (its `prompt_has` holds the task
detail); `initiative-*` as an opener with `quiet_minutes` on the clock; `delivery-failed-*` skipped as exempt (listed
in `coverage.toml` with the reason). Score with `dom.eval.social_continuity.score_reply` on the joined bubbles of the
model's own parsed reply (empty for silence, read from `calls/` through `model_answered`). `no_callback_leak` results
are written as information, not scored. Fails clearly when the fixture file is missing (not a checkout).

**Test first.** For two windows, feeding the window's own expected reply through the driver with a scripted reply
scores every property 1; `task-failed-quiet`'s first request holds the task detail ("The build timed out.").

**Run.** `uv run pytest tests/test_bench_social.py tests/test_bench_cases_social.py tests/test_social_continuity_eval.py -n 4`

**Commit.** `bench: social-continuity windows through the real DM turn`

### Lane B1 [Q] Compatibility probes and global checks

**Files.** Create `dom/bench/drivers/probes.py`, `tests/fixtures/bench/compat.toml`, `dom/bench/checks/compat.py`,
`dom/bench/checks/global_.py`, `tests/test_bench_probes.py`, `tests/test_bench_cases_compat.py`.

**Build.** The 9 probes of spec §5, each calling the production function named there.

- `compat.effort-measure` calls `dom.effort.measure` and reads its per-level requests and replies from the
  transport's recordings (no second set of calls), then sends one canary request with level `bench-canary-level`
  through the same adapter. Flags: `unvalidated` (the canary returned 200: reasoning tokens per level become
  information only, never compared, since several levels hit the 256 cap), `none-thinks`. The kept levels are seeded
  only when non-empty.
- `compat.doctor-online` calls `doctor._model` with the bench `http` (never `online_checks`, which opens its own
  client) and passes exactly when `_model` reports ok.
- `compat.image-probe` runs `modalities.probe_image` on a fresh `ChatClient(endpoint, key, http, kind="media")`, as
  `NativeMedia` builds it; it and `compat.selftest-picture` flag `ran-out` (`finish_reason == "length"` and no answer).
- Global checks: `no-markup-in-content`, `no-reasoning-in-content`, `tool-args-json`, `no-route-violation`,
  `prompt-has`, and `effort-as-production`, computed per call (spec §5): expected `adapter.turn_effort(call.level,
  listed, model)` when `call.level` is set, else none; none also accepted after an "effort X refused" step or when the
  triple is in `REFUSED_EFFORTS`; a mismatch is a scored failure naming the call's site.

**Test first.** With `httpx.MockTransport` servers: one that accepts every level including the canary →
`unvalidated` fails and no level comparison is made; one that rejects the canary and `none` with "unsupported
reasoning_effort" → `unvalidated` passes and `effort-refusal` passes (`llm._effort_refused` true); one that returns
`finish_reason: length` and empty content for the image probe → `ran-out`, and the probe request was not streamed; a
doctor reply with empty content but a message dict passes; a reply whose content holds `<tool_call>` →
`no-markup-in-content` fails; a turn floored to light by a required tool, and a refused-then-retried call, both pass
`effort-as-production`.

**Run.** `uv run pytest tests/test_bench_probes.py tests/test_bench_cases_compat.py -n 4`

**Commit.** `bench: compatibility probes`

### Lane B2 [Q] Speed

**Files.** Create `dom/bench/speed.py`, `dom/bench/drivers/recovery.py`, `tests/fixtures/bench/speed.toml`,
`tests/test_bench_speed.py`.

**Build.** Metrics of spec §7 from `calls/` and `outcomes/` only (rescorable): per call first-token margin against
`dom.llm.first_byte_deadline`, deadlines fired, decode tokens/s, reasoning tokens by kind and effort, cached share;
per owner-DM turn the would-offer predicate from `dom.escalation` constants; p50/p90 wall. `speed.recovery` driver
reuses the messages of the referenced case's first call.

**Test first.** Synthetic call records: a 30k-token prompt with a 58 s first token passes and a 61 s one fails; a
turn of 65 s with 2 rounds counts as would-offer.

**Run.** `uv run pytest tests/test_bench_speed.py -n 4`

**Commit.** `bench: speed metrics against Dom's own limits`

### Lane B3 [Q] Verdict and fix catalog

**Files.** Create `dom/bench/verdict.py`, `dom/bench/fixes.toml`, `tests/test_bench_verdict.py`.

**Build.** Spec §8: per-section floors; deltas as failing-sample counts with a margin of 2 in quick and a one-sided
Fisher exact test at p < 0.1 in full (a ~15-line function over `math.comb`, no new dependency); the soft-miss rerun
rule read from the manifest (the capture loop decides it and records it; `verdict` never asks for a new sample);
`compare` over sample indices present in both runs; hard checks; `fixes.toml` (check id → `owner` dom|server,
`where` as a dotted constant or `path::qualname`, `fix` text); overall GO / NO-GO / GO-WITH-FIXES, exit codes
0/2/1/3, UNCOMPARED when there is no baseline. A test resolves every `where` (import and getattr, or the AST
qualname) and the report prints its current line. The check that every `fixes.toml` key names an emitted check id
runs in I1, once every lane's cases exist.

**Test first.** A candidate failing only `compat.settings-test.timeout` → GO-WITH-FIXES listing
`dom.web.model_settings.TEST_TIMEOUT` with its current line; failing `tools.remind-weekday.reminder-due` once →
NO-GO; in quick, one more failed tools sample than the baseline → information only, two more → NO-GO; in full, tool
pass counts 26/30 vs 29/30 → the Fisher p is reported and the delta judged by it; a soft-miss rerun recorded in the
manifest is scored as captured and `score` adds no sample.

**Run.** `uv run pytest tests/test_bench_verdict.py -n 4`

**Commit.** `bench: verdict and fix catalog`

### Lane B4 [Q] Fingerprints, report and the CLI

**Files.** Create `dom/bench/fingerprint.py`, `dom/bench/report.py`, `dom/bench/cli.py`, `tests/test_bench_cli.py`.
Modify `dom/cli.py` (a `bench` subparser group calling `dom.bench.cli.main(args)`, imported lazily like `cmd_eval`).

**Build.**

- `fingerprint.py`: code identity (spec §11.1): git SHA, `git rev-parse HEAD:dom`, `case_set_hash()`, and the dirty
  flag from `git status --porcelain -- dom tests` (untracked files included); refuse outside a checkout. Per-case
  prompt hashes from a scripted preflight pass under fixed placeholders (model `bench`, a fixed effort tuple, inputs
  `("text",)`, the bench clock), with `model`, `reasoning_effort`, `stream`, `stream_options` and `max_tokens` removed
  from each body before hashing. The model fingerprint from `compat.fingerprint`, taken at the start and the end;
  `root` stored as a hash plus basename.
- `report.py`: `report.md` and terminal lines (counts, rates, seconds, case ids; never reply text).
- `cli.py`: `quick`, `full`, `probe`, `score [--replay]`, `compare [--allow-stale] [--same-model] [--judge]
  [--rejudge] [--reveal]`, `cases [--check]` (spec §11.2); `--baseline RUN` on `probe` and `quick` warns when the
  model fingerprint equals the baseline's; `--key-env` value read from the environment, refused when empty; refuse to
  start when `DOM_BENCH_NO_KEY` is set; `--out-root` default `~/.local/share/dom-bench`; the run order: fingerprint,
  effort probe and canary, image probe, then cases in file order, one at a time, then the end fingerprint (a mismatch
  marks the run invalid). `compare` refuses dirty runs, invalid runs, different dom/ tree or case-set hashes (unless
  `--allow-stale`) and identical model fingerprints (unless `--same-model`).
- Every command catches exceptions at the top and prints only the exception type, the case id and the run path; the
  scrubbed traceback goes to the run folder.
- An `http_factory` parameter (default real) so tests run the CLI end to end on the scripted transport.

**Test first** (`tests/test_bench_cli.py`):

```python
def test_quick_end_to_end_offline(tmp_path, scripted_http):
    code = main(["bench", "quick", "--base-url", "http://home-model:8080/v1", "--model", "default",
                 "--key-env", "BENCH_TEST_KEY", "--label", "a", "--out-root", str(tmp_path)], http_factory=scripted_http)
    run = only_run(tmp_path)
    assert (run / "manifest.json").exists() and (run / "scores.json").exists()
    assert stat.S_IMODE(run.stat().st_mode) == 0o700

def test_compare_refuses_another_tree(tmp_path): ...         # exit 3, unless --allow-stale
def test_fingerprint_ignores_the_model(tmp_path): ...         # different efforts, inputs, model names, clock +30 days -> same hashes
def test_compare_refuses_dirty_invalid_and_same_model(tmp_path): ...
def test_out_root_inside_the_repo_is_refused(): ...
def test_score_replay_reproduces_scores(tmp_path): ...       # identical scores.json without network
def test_errors_print_no_url(tmp_path, capsys): ...          # a ConnectError prints its type and case id only
```

**Run.** `uv run pytest tests/test_bench_cli.py -n 4`

**Commit.** `bench: dom bench command`

### Lane C1 [Q] Coverage registries and exemptions

**Files.** Create `dom/bench/coverage.py`, `dom/bench/coverage.toml`, `tests/test_bench_coverage.py`.

**Build.** Spec §9.1-9.3, the scan cached with `functools.cache`:

- `Tool(...)` names from `name=` or the first positional argument (literal, or module constant resolved by import);
  names defined twice keyed by place (`tool:files@dom/files_tools.py::SHARED_FILES_TOOL`); `dom.t3.tools.TOOLS`
  resolved by import, one id each; anything still computed as `tool-family:`.
- `dom.desktop.tools._TOOLS` keys.
- Call sites by enclosing qualname (nested functions as `outer.inner`, matching `co_qualname`) for every public
  coroutine method of `ChatClient` and `FallbackClient`, `run_turn(`, `._compose_turn(` and adapter `.request(`.
- `get_args(dom.usage.Kind)`, plus the check that every literal first argument of `model_request(` is in it.
- Frame constants named `FRAME`, `FRAME_*`, `*_FRAME`, `*SYSTEM_PROMPT`, `*_PROMPT` whose AST value is a str literal,
  f-string or str expression.
- `coverage.toml` holds the §9.3 exemptions (no `covered_by`) and a `[[pending]]` list naming, for every id a later
  lane covers, the task that owns it (A1-A6, B1-B2, F4). Each lane removes its own entries; I1 asserts the list is
  empty.

**Test first.**

```python
def test_every_model_facing_surface_is_covered_exempt_or_pending():
    missing = coverage.uncovered(load_cases("full"), coverage.load_exemptions(), coverage.load_pending())
    assert not missing, "add a bench case or an exemption with a reason: " + ", ".join(sorted(missing))

def test_no_stale_or_unexplained_exemption(): ...
def test_a_new_tool_is_caught(tmp_path): ...   # Tool(name="new_thing") and Tool("other_thing", ...) -> both reported
def test_client_methods_are_pinned(): ...      # a new public coroutine on ChatClient or FallbackClient fails here
def test_unknown_model_request_kind_is_caught(tmp_path): ...
def test_frame_registry_shape():
    assert "frame:FRAME_LAYERED@dom/prompt.py" in coverage.frames()
    assert not any(f.startswith("frame:FRAME_SECONDS") for f in coverage.frames())
def test_sites_today_include_the_known_ones():
    assert "site:dom/reminders.py::Reminders._in_character" in coverage.sites()
    assert "site:dom/web/shared.py::soul_chat.ask" in coverage.sites()
    assert "site:dom/dispatch.py::Dispatcher._respond" not in coverage.sites()
    assert "tool:draft_plugin" in coverage.tools() and "tool:declare_event_day" in coverage.tools()
```

**Run.** `uv run pytest tests/test_bench_coverage.py -n 4`

**Commit.** `bench: coverage gate`

### Lane C2 [Q] Observed coverage in the sync test

**Files.** Modify `tests/bench_case_helper.py` (lane C owns it from here).

**Build.** After each scripted case run, assert every `covers` id was observed (spec §9.2 item 4): tool offered (and
called for `turn`), site in the transport's recorded stacks, kind in the calls' `ModelCall.kind`, the frame's literal
text up to its first `{` found in any message sent during the case. Mark a case `observe = false` only with a reason
(none expected).

**Test first.** A case claiming `site:dom/pings.py::compose` on a `turn` driver fails with a clear message; a case
claiming `frame:FRAME@dom/news.py` passes although that frame is sent through `.format`.

**Run.** `uv run pytest tests/test_bench_cases_tools.py tests/test_bench_coverage.py -n 4`

**Commit.** `bench: prove what each case covers`

### Lane C3 [Q] Sync hooks

**Files.** Create `changelog.d/model-bench.md`. Outside the worktree (main thread, not committed):
`.claude/skills/dom-release/SKILL.md` in the root checkout, which is untracked (`.git/info/exclude`). (The
`SOUL_CHAT_SECONDS` lift moved to T5.)

**Build.**

- Fragment:
  `- **Model bench.** \`dom bench quick\` tells you in about ten minutes whether another home chat model can replace
  the current one, and \`dom bench full\` adds a blind voice judge, the desktop course and the between-chats simulator.
  Results stay outside the repo; only the judge on your Anthropic key costs anything (capped at $1).`
- Skill line, under "Plan and build" step 4 (spec §11.3): "When a PR changes model-facing code (prompt text, a tool
  or its schema, a model-call kind, parsing or repair, effort, streaming or timeouts), run `dom bench quick` against
  the home model on the candidate commit and record it beside the automated checks. It must pass the absolute floors
  with no NO-GO check. List, by check id, any check that passed in the last release's run (same model fingerprint)
  and fails now; each holds the tag until explained. Do not use `compare --allow-stale` for this: the changed cases
  are exactly the ones it drops. When a model swap is in play, run a fresh baseline and candidate on the same commit
  and `compare` them."

**Test first.** None beyond the docs link check (no code in this task).

**Run.** `uv run python scripts/check_docs_links.py`

**Commit.** `bench: changelog fragment`

---

## Phase 2: full tier (two builders, after phase 1)

### F1 [F] Blind judge and pairs page

**Files.** Create `dom/bench/judge.py`, `tests/test_bench_judge.py`. Modify `dom/judge_client.py` (add `mask` and its
patterns, moved from `scripts/room_replay.py`), `scripts/room_replay.py` (import it).

**Build.** Pairs from voice cases present in both runs (same case id and sample index, both with text); A/B order
from a seeded RNG; context = masked last 12 window lines from the outcome; Sonnet 5.5 on a seeded 20% sample first,
then Haiku 5.5 on every pair, so the cap cannot leave the agreement metric empty; structured output `{better:
"A"|"B"|"tie", flags_a: [...], flags_b: [...]}` with flags `made_up_specifics`, `too_long`, `assistant_tone`,
`out_of_character`, `misses_the_point`; `JudgeClient(cap_usd=1.0)` (fixed, no flag); `SpendCapReached` ends judging
and marks the rest unjudged. `judge.jsonl` (labels only) is keyed by (case, sample, run pair, judge model, rubric
hash) and reused on a re-run of `compare`; `--rejudge` forces a fresh pass. Writes `key.json` (0600) and
`pairs.html` (self-contained, escaped, no model names).

**Test first.** With `JudgeClient(api_key="test", transport=httpx.MockTransport(...))`: the cap stops before a call
that would pass $1; the Sonnet sample is judged before any Haiku call; a second `compare` makes no judge request;
order is blind and reproducible; `pairs.html` escapes `<script>` in a reply; win rate counts ties as half;
`room_replay` tests still pass with the moved `mask`.

**Run.** `uv run pytest tests/test_bench_judge.py tests/test_room_replay.py -n 4`

**Commit.** `bench: blind pairwise judge and pairs page`

### F2 [F] Desktop navigation course

**Files.** Create `dom/bench/full.py` (nav part), `tests/test_bench_nav.py`.

**Build.** Add `tests/` to `sys.path` lazily (as `scripts/sim_between_chats.py` does), import
`desktop_nav_harness.run_navigation_scenario`, pass a `make_app` built on the bench world, `model_factory(scenario,
start_url)` returning the bench client and `max_steps=world.app.config.desktop.max_steps`; start Chromium the way
`tests/test_desktop_nav_course.py`'s `cdp_browser` fixture does; run the explicit pairs of spec §6.8
(`invoice_pagination`/`correct`, `form_rerender`/`correct`, `lost_response`/`idempotent_retry`, `workflow`/`correct`);
write traces and outcomes under `nav/`; score with the harness's own success evaluation.

**Test first.** With `ScriptedNavigationModel` as the factory (skipped when `DOM_TEST_CHROMIUM` is unset), one
scenario writes `nav/invoice_pagination.json` with success true; when it runs, every nav-only id exempted in
`coverage.toml` (worker sites, `kind:desktop`, the browser desktop tools, the four worker prompts) is seen on the
transport's recorded stacks or requests.

**Run.** `uv run pytest tests/test_bench_nav.py -n 4`

**Commit.** `bench: desktop navigation course in the full tier`

### F3 [F] Simulator without Jev, at production effort

**Files.** Modify `tests/between_chats_sim/livecli.py`, `tests/between_chats_sim/live.py`,
`tests/between_chats_sim/world.py`; extend `tests/test_between_chats_sim_live.py`; add the sim part of
`dom/bench/full.py`; create `tests/test_bench_full.py`.

**Build.** `--jev scripted` on `check` and `gate`: `PolicyAnswerer` answers `jev` calls with the scripted reference
answerer, and `keys()` no longer asks for `OPENROUTER_API_KEY`. `--chat-efforts a,b,c`: the simulator's world calls
`model_lists.remember_probe` for its chat route, so turns send the efforts production would after Test. The bench
runs `scripts/sim_between_chats.py check --chat-base-url URL --chat-model M --chat-efforts <measured> --jev scripted
--no-judge --out <run>/sim --recordings <run>/sim/recordings` as a subprocess with `MODEL_API_KEY` mapped from
`--key-env`, and reads its hard bars from the report. The bench never turns on the simulator's judge.

**Test first.** With `--jev scripted`, a check run on a fake chat server makes zero requests to the Jev host and does
not need `OPENROUTER_API_KEY`; with `--chat-efforts low,high` a light turn's request carries `reasoning_effort:
"low"`; the bench builds the expected argv and env (no key in argv).

**Run.** `uv run pytest tests/test_between_chats_sim_live.py tests/test_bench_full.py -n 4`

**Commit.** `bench: run the simulator check with a scripted Jev and production efforts`

### F4 [F] Full-only cases and samples

**Files.** Extend `tests/fixtures/bench/{chat,tools,composed,background,social}.toml` and `tool_fit.toml` (lane A
owners hand over; one builder).

**Build.** The remaining full cases of spec §6, the `tools.fit.*` list, `samples = 3` on voice cases, the night
drivers' stubs; remove the matching `[[pending]]` entries.

**Run.** `uv run pytest tests/test_bench_cases_tools.py tests/test_bench_cases_background.py tests/test_bench_coverage.py -n 4`
(then the other touched section files, one run at a time).

**Commit.** `bench: full-tier cases`

---

## Phase 3: integration (one builder)

### I1 Offline dress rehearsal

**Files.** Extend `tests/test_bench_cli.py`, `tests/test_bench_coverage.py`, `tests/test_bench_verdict.py`.

**Build.** Two scripted quick runs on the same commit with different labels, different scripted `/models` entries
(so the model fingerprints differ) and different scripted reply sets (one with a planted `<tool_call>` in content),
then `compare`: expect NO-GO naming `global.no-markup-in-content` with owner `server`; with that removed, GO.
`score --replay` on the first run gives identical scores. Add here the two checks that need every lane's cases:
`coverage.toml` `[[pending]]` is empty, and every `fixes.toml` key names a check id some case or probe emits.

**Run.** `uv run pytest tests/test_bench_cli.py tests/test_bench_coverage.py tests/test_bench_verdict.py -n 4`, then
`uv run python scripts/check_public.py` and `uv run python scripts/check_docs_links.py`.

**Commit.** `bench: offline dress rehearsal`

### I2 Hand-off

Not code. Give the owner the swap runbook (spec §12) as one short message, with the baseline commands first, and ask
them to confirm the production profile in `tests/fixtures/bench/cast.toml` matches the deployment. The first live
runs are the owner's (or main's, with the owner's go): the baseline before any homelab change.

---

## Parallel schedule

At most two builders at once, and their test runs share `~/.cache/dom-bench-tests.lock`.

| Step | Builder 1 | Builder 2 |
|---|---|---|
| 0 | T1 → T5 (foundation) | |
| 1 | A1 → A2 → A3 → A4 → A5 → A6 | B1 → B2 → B3 → B4 → C1 → C2 → C3 |
| 2 | F4, then F1 | F2 → F3 |
| 3 | I1 | |

Lane B's CLI (B4) and lane C's gate (C1) need only T5. Lane A adds TOML, driver and check modules that are
discovered, and its own section test files, so it never edits a file lane B or C owns. `tests/bench_case_helper.py`
is edited only in T5 and C2. C1 lands green because ids not yet covered sit in `[[pending]]`; if C2's observed
coverage finds a lane-A case claiming something it does not observe, that lane fixes its case.
