# Adaptive reasoning effort: design

Date: 2026-12-08. Status: proposal for the owner; docs only, no product code. Checked against `main` at 1c764759
(`dom/llm.py`, `dom/adapters.py`, `dom/anthropic_api.py`, `dom/model_lists.py`, `dom/triage.py`,
`dom/dispatch.py`, `dom/turn_log.py`, `dom/web/model_settings.py`, `dom/config.py`). Provider behaviour was checked
in OpenRouter's and vLLM's current docs on 2026-12-08. The timings come from the Stage 6 measurements in the Stage 6 spec
(`2026-12-08-stage6-optimisation.md`, PR #268, not merged yet).

## In short

Today a chat route either names one fixed `reasoning_effort` in `config.toml` or names none. With none, the server
picks its own default. On Dev the home route then thinks at full effort on every reply, small talk included. The
median model time before the first bubble is 13 s on Dev, and output speed is the limit (§2.2 of the Stage 6 spec),
so thinking tokens are waiting time.

**Proposal.** Jev picks the effort for each turn: **off**, **low** or **high**. It is one more question in the triage
decision Dom already asks while the debounce runs, so it adds no call and no wait. Off for chat, low when the turn
needs a tool or a few steps, high only when Jev is sure the turn needs it. When Jev fails or isn't asked, the turn
runs at low. Each route maps the three levels to what its provider takes.

**Phase 2** (a separate PR, after a week of phase 1 on Dev): Dom answers quickly, then thinks the question through
and sends a follow-up only if it adds something.

## 1. Goals and non-goals

**Goals.**
- Cut the wait on chat turns by sending no thinking where it adds nothing.
- Keep the quality of tool turns and hard questions.
- Make the effort of every call visible in the turn log, so the turn report (O0) can compare levels.
- Fail safe: an unknown, failed or malformed choice means low, never high and never an error.

**Non-goals.**
- Choosing a different model per turn. The route and its fallbacks stay as configured; only the effort changes.
- Changing the effort of background work (memory pass, journal, drafting, search, media). Those roles keep their
  configured effort.
- JSON mode (Stage 6 O4). Same files, separate track, after this one (ordering plan §9).
- Streaming the reply early. The reply is checked whole before it goes (Stage 6 §6).

## 2. What providers take

The levels are Dom's own. The adapter for each route maps them to the request. "Listed" means the model's entry in
the provider's model list, which `dom/model_lists.py` already fetches and caches.

| Route | off | low | high | Notes |
|---|---|---|---|---|
| OpenRouter, model lists reasoning | `reasoning: {effort: "none"}` | `"low"` (or the nearest listed level above it) | `"high"` | A model listed with `reasoning.mandatory: true` rejects `"none"` with a 400 (Claude Opus 5.5, Gemini 3.5 Flash, Gemini 4 Argon). Off then sends the lowest listed level. |
| OpenRouter, model lists no reasoning | nothing sent | nothing sent | nothing sent | Auto does nothing on such a route. |
| DeepSeek direct | `thinking: {type: disabled}` | `"low"` | `"high"` | Already how `adapters.DeepSeek` works. It also adds empty `reasoning_content` slots to the history when thinking is on. |
| Anthropic direct, adaptive models (4.6 and later) | `thinking: {type: disabled}` | `output_config.effort: "low"` | `"high"` | **Bug to fix first:** today `"none"` sends no `thinking` field, and the 5.5 models then think adaptively at their default (medium). Opus 5.5 can't turn thinking off, so off sends low. Disabling is refused with `xhigh` or `max`, which auto never sends. |
| Anthropic direct, budget models (before 4.6) | no thinking | the low budget | the high budget | `_thinking_continues` already leaves thinking off when the tool loop holds a step without a thinking block. |
| OpenAI direct (o-series, gpt-5 and later) | the lowest listed level | `"low"` | `"high"` | OpenAI's list says nothing, so Dom offers low, medium and high. Off is therefore low until a probe shows a model takes `"none"` or `"minimal"`. |
| Generic OpenAI-compatible (the home lab's vLLM) | `reasoning_effort: "none"` | `"low"` | `"high"` | vLLM turns `"none"` into `enable_thinking=false` and any other level into `enable_thinking=true`. A template that knows only on or off then thinks the same at low and high. Other servers (llama.cpp, LM Studio, Ollama) are unknown. The probe in §6 decides. |

Two things follow from the table:

- **The home model may have two levels, not three.** If low and high produce the same reasoning on the home lab,
  then low for tool turns means full thinking. The Dev check measures this (§6); owner decision 3 covers it.
- **Fallbacks map on their own.** The turn's level is chosen once. The primary and each fallback map it through their
  own adapter, so a turn that fails over from the home lab to DeepSeek on OpenRouter still runs at the same level.

## 3. The design

### 3.1 The choice (Jev)

`triage_online` gains one question, `effort`, in the same `decide` call as `action`, `emoji`, `done` and `long`:

> How much should Dom think before he answers the newest messages?

| Choice | Criterion given to Jev |
|---|---|
| `off` | Small talk, banter, a greeting, a reaction, or anything Dom can answer from the conversation as it stands. |
| `low` | It needs a fact, a lookup, a tool, a plan or a few steps. |
| `high` | A hard problem: careful reasoning, maths, code, a decision with trade-offs, or an answer where a mistake would matter. |

`Triage` gets `effort` and `effort_confidence`. The answer is read in code:

- `off` needs confidence of at least 0.70 (the threshold `triage.py` already uses for `done` and `long`).
- `high` needs at least 0.85: "only when Jev is sure".
- Anything else, a malformed answer, or no answer is low.

Jev is asked only where triage already runs: online turns that are judged (not a follow-up, a catch-up, a resumed
turn or the last bot turn), in the owner's DM, friends' DMs and groups. The arrival verdict from the debounce carries
the choice, so a reply that started during the debounce has it.

### 3.2 The turn's level

Dispatch settles one level for the whole turn just before `_run_turn`, in a small function in the adaptive-effort
module:

1. **Start** from Jev's choice, or low when there is none (Jev failed, wasn't asked, or the turn wasn't judged: an
   opener, a noticing, a catch-up, an offline wake, background work).
2. **Floors.** Off becomes low when the turn has a required tool (`intent.required_lookup` or the preferred-name
   request), a skill Jev picked, Jev's `long` answer, or an attachment in the unread messages. These are known before
   the first chat call, so the floor costs nothing.
3. **Groups** cap at low (owner decision 2). Group replies are short, and the reply gates already cut long ones.

The level holds for every call of the turn: tool rounds, put-backs, the repair round and fallbacks. It never changes
mid-turn. Raising it after a tool call would put thinking into a history whose earlier steps have none, which the
Anthropic API refuses for budget models and DeepSeek needs special handling for. An escalated retry (the owner's
one-turn model switch) uses the effort configured on the escalation model, as today.

### 3.3 How the level reaches the request

`dom.usage.model_request` already carries a turn's attribution through tool rounds, retries and fallback with a
context variable. The level travels the same way, in the adaptive-effort track's own file: `dom/llm.py` gets
`turn_effort(level)`, a context manager that dispatch wraps around `_run_turn` (one call). `ChatClient._post` asks its
adapter for the wire value:

```python
effort = self.adapter.turn_effort(level, listed) if self.endpoint.reasoning_effort == "auto" else self.endpoint.reasoning_effort
```

`Adapter.turn_effort(level, listed)` holds the table in §2. `listed` is the model's cached list entry (its levels,
and the new `mandatory` flag read from OpenRouter's `reasoning` object in `adapters.OpenRouter._levels`). Outside a
`turn_effort` block (background roles, a probe), auto means low.

### 3.4 Config

One new value for the existing field, on chat routes only:

```toml
[models.chat]
base_url = "..."
model = "..."
reasoning_effort = "auto"   # Jev picks off, low or high per turn
```

- `"auto"` is accepted on `models.chat` and its fallbacks only. The other roles refuse it with a clear error
  (`dom/web/model_settings.py` already refuses an effort on search, embedding and triage).
- A fallback with a fixed level keeps it; a fallback set to auto maps the turn's level.
- The dashboard's effort list for a chat route gets **Auto (Jev picks)**, offered only when the model reasons and Jev
  is configured. `model_lists.effort_error` accepts auto for those models.
- Phase 2 adds `[dispatch] think_more = false`.
- The starter config is unchanged. Auto is opt-in until Dev and the real Dom have run it (owner decision 5).

### 3.5 Turn log fields

| Where | Field | Values |
|---|---|---|
| The `triage` event's verdict | `effort`, `effort_confidence` | Jev's raw choice and its confidence |
| A new `effort` event, once per turn | `level`, `source`, `floor`, `phase` | `off`, `low` or `high`; `jev`, `default` or `fixed`; the floor that raised it (`tool`, `skill`, `long`, `media`, `group_cap`) or none; 1, or 2 for a think-more follow-up |
| Each `ModelCall` | `effort` | The wire value actually sent (`"none"`, `"low"`, `"disabled"`, a budget, or null) |
| Each `ModelCall` | `reasoning_tokens` | From the response's usage, `completion_tokens_details.reasoning_tokens` (OpenRouter, OpenAI, vLLM, DeepSeek). Null when the provider doesn't split it out (Anthropic). |

The `turns.model_calls` column is JSON, so no migration. A step line `effort=off (jev 0.82)` goes into the visible
trace beside the existing `Jev action=…` lines. The turn report (O0) gains one table: time before the first bubble
and reasoning tokens by level.

### 3.6 Phase 2: answer now, think more, follow up

The owner wants Dom to answer fast and come back when he has thought it through. Built as a separate PR, after a week
of phase 1 on Dev.

- **The choice.** In the owner's DM, with `think_more` on, the `effort` question gets a fourth choice, `now_then_more`:
  "A good quick answer is possible now, but a careful second look would add real value." It also needs confidence of
  at least 0.85. It is still one field, so still no extra call.
- **Phase 1** runs at low, with one line in the note: answer as well as you can now, and don't announce that you'll
  think more. Dom's existing keep-your-word check would put back "let me think about it" anyway.
- **Phase 2** starts after the phase 1 bubbles are delivered, the way the stay check does
  (`attempt.stay_check`, traced with `turn_log.follow_up("think more", …)`). It composes a turn at high, with the same
  window plus what Dom just sent, and an `extra_note`: you answered quickly above; think it through; send a follow-up
  only if it corrects, completes or substantially adds to your answer; otherwise send nothing. The follow-up goes
  through every reply check a normal turn does.
- **It is dropped** when the owner writes again in that chat before phase 2 ends (the new message gets its own
  turn), when phase 1 failed, was flood-limited or ended in a reaction, or after four phase-2 runs in the last hour.
- **It is never shown as typing** while it thinks. The executor's typing pause applies only if a follow-up is sent.
- **Not in groups or friends' DMs** (owner decision 4).

Rejected: letting the chat model ask for a second look with a key in its JSON answer. That is a third optional key in
a format that already gets `side_summary` and `mind`, and the model can't judge its own answer before writing it.

## 4. PR plan

Both PRs wait for step 8 of the ordering plan (`triage.py`, `model_settings.py` and the settings screen are busy until
then). Neither needs a migration.

**PR E1: adaptive effort (phase 1).**
- `adapters.py`: `turn_effort` per adapter; OpenRouter reads `mandatory`. `anthropic_api.py`: off sends
  `thinking: {type: disabled}`, and Opus 5.5 gets low instead. `llm.py`: the `turn_effort` context and the auto
  branch in `_post`. `triage.py`: the question and the two fields. The level function and its floors live in a new
  `dom/effort.py`. `dispatch.py`: one call around `_run_turn`. `turn_log.py`: the two `ModelCall` fields and the
  event. `config.py`, `model_settings.py`, `model_lists.py` and the settings component: auto.
- Tests:
  - Adapters: the wire body for off, low and high on every adapter in §2, including a mandatory model, a model that
    lists no reasoning, and a level the model doesn't list.
  - Anthropic: off on a 5.5 model sends `disabled`; off on Opus 5.5 sends low; a history that holds thinking blocks
    from an earlier high turn, sent at off.
  - Triage: the question is asked once in the same call; the thresholds; malformed or missing means low.
  - Level: each floor; the group cap; unjudged turns get low; a Jev failure gets low.
  - One level per turn: a tool loop, a put-back, the repair round and a fallback all send the same level.
  - Config: auto accepted on chat and its fallbacks, refused elsewhere; the dashboard offers it only for reasoning
    models; `config_reference` regenerated.
  - The turn log: the fields are written and read back by the turn report.
- Dev check (§6).

**PR E2: think more (phase 2).** The fourth choice, the follow-up, the drop rules and the hourly cap, with tests for
each drop rule, for a follow-up that sends nothing, and for a new message that cancels phase 2 mid-call. Dev check
§6, step 5.

## 5. Risks

| Risk | What limits it |
|---|---|
| Thinking off makes format faults more common (the cloud route already malforms one turn in three). | The Dev check compares the malformed and salvaged rates by level. If off is worse on a route, that route's off maps to its lowest level instead, with no code change: the adapter table gets one row. |
| A chat turn that needed thinking runs at off. | Floors for tools, skills, long tasks and media; off needs 0.70 confidence. The owner's blind look in §6 is the check. |
| The home model has only on and off. | Measured on Dev (§6, step 2); owner decision 3. |
| A provider rejects a level. | The table follows the listed levels and `mandatory`. A 400 is already not worth a fallback (`llm.fallback_worthy`), so the PR adds a test for each table row, and the probe in the dashboard sends the auto mapping. |
| Thinking blocks across turns at different levels (Anthropic). | One level per turn; a test with mixed history. |
| Phase 2 feels like spam. | Owner DM only, 0.85 confidence, sends nothing unless it adds something, four an hour at most, dropped when the owner writes. |
| It touches files other tracks own. | See §7. |

## 6. Dev check

Dev only, never the real Dom until the owner says so.

1. **Baseline.** A day of normal owner use on Dev with the current config. Run the turn report (O0): time before
   the first bubble, reasoning tokens, malformed and salvaged rates, by route.
2. **Probe the home route.** Three short requests to the home lab at `none`, `low` and `high`. Record reasoning
   tokens and time for each. If low equals high, note it for owner decision 3.
3. **Switch Dev to auto.** Then a scripted round in the owner's DM: ten small-talk messages, five tool asks (a
   reminder, a search, a calendar look), three hard questions. In the turn log, each turn shows the level, the
   source, the wire value and the reasoning tokens. Expect off for the small talk, low for the tool asks, high for
   at most the three hard ones.
4. **A day of use at auto,** then the same report. Pass if the median model time before the first bubble on off
   turns falls by at least a third against step 1, the malformed and salvaged rates don't rise, and the owner, shown
   ten off-turn replies beside ten from step 1 without labels, doesn't pick out the off turns as worse.
5. **Fallback and phase 2.** Point the primary at a dead address for a few turns: the fallback gets the mapped level.
   With PR E2: three hard questions in the owner's DM get a quick answer, then a follow-up or nothing; a message sent
   while phase 2 thinks cancels it.

## 7. Files other tracks own

From the ordering plan §5. The adaptive-effort track owns `llm.py` and `adapters.py`.

| File | Other track | Note |
|---|---|---|
| `triage.py` | Cross-chat 1 (#250 noticing) and room style | Effort adds one question and two fields. Room style adds a line to the Jev state. Rebase after step 8. |
| `dispatch.py` | Cross-chat 1, side threads A, room style, cross-chat 2 | One call around `_run_turn`; phase 2 adds one start beside the stay check. |
| `model_settings.py`, `config.py`, `Settings.svelte` | Cross-chat 1, onboarding, plugins B and C | Regenerate the config reference; never hand-merge it. |
| `anthropic_api.py`, `model_lists.py`, `turn_log.py` | not in the ordering plan's table | Small additions. `turn_log.py` is also read by O0's report. |
| `doctor.py` | Stage 6 O4 | Only if the probe change needs it; O4 goes after this track. |

## 8. Owner decisions

1. **Where auto is switched on.** *Recommendation:* as a value of the chat route's existing effort setting
   (`reasoning_effort = "auto"`, "Auto (Jev picks)" on the dashboard), not a separate switch. It sits where the
   owner already sets effort, and a route whose model doesn't reason never shows it.
2. **High in groups.** *Recommendation:* no, cap groups at low. Group replies are short, and a slow answer misses
   the moment.
3. **If the home model has only on and off.** *Recommendation:* tool turns keep thinking on there (low maps to
   on), so tools stay right. Only plain chat turns get faster.
4. **Where phase 2 runs.** *Recommendation:* the owner's DM only, and as its own PR after a week of phase 1 on Dev.
5. **Default for new installs.** *Recommendation:* opt-in for now. Make auto the starter default only after a Dev
   week and a week on the real Dom.
6. **Release.** *Recommendation:* 0.10.1, as the ordering plan's decision 8 says. It changes every turn's request
   and needs a day on Dev.
