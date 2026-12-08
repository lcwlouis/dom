# Adaptive reasoning effort: design

Date: 2026-12-08. Status: owner decisions recorded (A2, A4, A5, release); docs only, no product code. Checked against
`main` at 1c764759 (`dom/llm.py`, `dom/adapters.py`, `dom/anthropic_api.py`, `dom/model_lists.py`, `dom/triage.py`,
`dom/dispatch.py`, `dom/turn_log.py`, `dom/web/model_settings.py`, `dom/config.py`). Provider behaviour was checked
in OpenRouter's and vLLM's current docs on 2026-12-08. The timings come from the Stage 6 measurements in the Stage 6 spec
(`2026-12-08-stage6-optimisation.md`, PR #268, not merged yet).

## In short

Today a chat route either names one fixed `reasoning_effort` in `config.toml` or names none. With none, the server
picks its own default. On Dev the home route then thinks at full effort on every reply, small talk included. The
median model time before the first bubble is 13 s on Dev, and output speed is the limit (§2.2 of the Stage 6 spec),
so thinking tokens are waiting time.

**Design.** Jev picks an abstract effort level for each turn: **off**, **light** or **deep**. It is one more question
in the triage decision Dom already asks while the debounce runs, so it adds no call and no wait. Off for chat, light
when the turn needs a tool or a few steps, deep only when Jev is sure the turn needs it. When Jev fails or isn't asked,
the turn runs at light. Each route maps the three abstract levels per model to the wire levels that model actually
supports, with **light** meaning that model's lowest thinking level above off. Groups are capped at light.

**Phase 2** (a separate PR, after a week of phase 1 on Dev): Dom answers quickly, then thinks the question through
and sends a follow-up only if it adds something. It works in every chat, like a human; in groups, Jev judges whether
the follow-up adds something before it goes out, and it counts toward the room-style talk share.

## 1. Goals and non-goals

**Goals.**
- Cut the wait on chat turns by sending no thinking where it adds nothing.
- Keep the quality of tool turns and hard questions.
- Keep effort abstract (`off`, `light`, `deep`) and map it per model to the levels that model actually supports.
- Make the abstract level and wire effort of every call visible in the turn log, so the turn report (O0) can compare
  levels.
- Fail safe: an unknown, failed or malformed choice means light, never deep and never an error.

**Non-goals.**
- Choosing a different model per turn. The route and its fallbacks stay as configured; only the effort changes.
- Changing the effort of background work (memory pass, journal, drafting, search, media). Those roles keep their
  configured effort.
- JSON mode (Stage 6 O4). Same files, separate track, after this one (ordering plan §9).
- Streaming the reply early. The reply is checked whole before it goes (Stage 6 §6).

## 2. Per-model level mapping and what providers take

The three turn levels (`off`, `light`, `deep`) are Dom's own abstract levels, never raw wire names. Models differ
widely in what wire levels they accept (ordered by `dom.adapters.KNOWN_EFFORTS`: `none < minimal < low < medium < high
< xhigh < max`): some support `off` / `low` / `high` / `xhigh`, some only `xhigh` / `max` (no off at all), and the home
model's supported set must be read from the server or measured.

### 2.1 How abstract levels map to a model's supported set

Given a model's ordered thinking levels above off (`L`, sorted in `KNOWN_EFFORTS` order) and whether thinking can be
turned off (`off_supported`):

- **`off`:** disable thinking (`"none"`, `thinking: {type: disabled}`, or no thinking block on budget models) when
  `off_supported` is true. When thinking is mandatory (the model cannot turn thinking off), `off` maps to **`light`**.
- **`light`:** that model's **lowest thinking level above off** (`L[0]`) — e.g. `"minimal"` or `"low"` when listed,
  `"xhigh"` on a model that only supports `xhigh` / `max`, or enabled thinking on a binary on/off home model.
- **`deep`:** `"high"` when `"high"` is in `L` and `L[0] != "high"`; otherwise the model's highest supported level
  (`L[-1]`, e.g. `"max"` on an `xhigh` / `max` model, `"medium"` on a `low` / `medium` model, or `L[0]` if there is
  only one thinking level).

Examples:

| Model's supported levels | `off` | `light` | `deep` |
|---|---|---|---|
| `off`, `low`, `high`, `xhigh` | off (`"none"` / disabled) | `"low"` | `"high"` |
| `xhigh`, `max` (mandatory) | `"xhigh"` | `"xhigh"` | `"max"` |
| `low`, `medium`, `high` (mandatory) | `"low"` | `"low"` | `"high"` |
| `off`, `on` (binary home model) | off (`"none"`) | on (lowest level above off) | on |

### 2.2 Where the per-model level table lives

The per-model level table is owned by `dom/adapters.py`, backed by the cached model lists in `dom/model_lists.py` (stored
in the store's `kv` table under `model-list:v5:…`) and a small measured-capabilities cache for self-hosted routes. It is
assembled from three sources in priority order:

1. **Provider model metadata (`ListedModel` in `dom/adapters.py`, fetched and cached by `dom/model_lists.py`).** Each
   adapter's `listed()` parses the provider's `/models` entry into the model's supported thinking levels (`efforts`) and
   whether thinking is mandatory (`mandatory: bool`, new field on `ListedModel`, read from OpenRouter's
   `reasoning.mandatory` and Anthropic's model capabilities).
2. **Adapter static table / overrides (`dom/adapters.py`).** Each `Adapter` subclass keeps a compact, explicit table for
   what a provider's `/models` list omits or gets wrong: OpenAI's reasoning families (`OpenAI.model_reasoning`),
   DeepSeek's fixed `DEEPSEEK_EFFORTS`, Anthropic's mandatory-thinking models (e.g. Opus 5.5, where `off` maps to
   `light`), and any per-model override found during Dev testing (e.g. a model whose format breaks at `off`).
3. **Measured home-route capabilities (store `kv` table, read by `Generic.turn_effort`).** Generic OpenAI-compatible
   servers (vLLM, llama.cpp, LM Studio, Ollama) list model IDs only in `/models`. The probe in §6 step 2 (and the
   dashboard's route probe) checks which wire levels the server accepts and whether they produce distinct reasoning
   token counts, caching the model's measured level set keyed by `(base_url, model)`.

### 2.3 How an unknown model falls back

A model can be unknown because its provider list hasn't been fetched yet, it isn't in the cached list, or it runs on an
unprobed generic OpenAI-compatible server:

1. **Listed as non-reasoning (`reasoning is False`):** auto sends no reasoning parameter (clean no-op).
2. **Known to reason (`reasoning is True`), levels not listed:** fall back to `DEFAULT_EFFORTS` (`("low", "medium",
   "high")`) with `off_supported = False` unless the adapter knows disabling is safe. That maps `off -> "low"`,
   `light -> "low"`, `deep -> "high"`, so Dom never sends `"none"` to a model that might reject it with a 400.
3. **Completely unknown (`reasoning is None` and not matched by the adapter's static `model_reasoning()` or cached
   probe):** fail safe by **omitting the reasoning parameter** so the server uses its own default and never returns a
   400. The turn log records wire `effort = null` (with source `unknown_model`). Fetching the provider's model list or
   running the probe populates the entry and activates auto on that route; an explicit fixed `reasoning_effort` in
   `config.toml` is still sent as today.

### 2.4 Wire mapping by provider

"Listed" means the model's entry in the cached provider list or static adapter table above.

| Route | off | light | deep | Notes |
|---|---|---|---|---|
| OpenRouter, model lists reasoning | `reasoning: {effort: "none"}` | lowest listed level above off (e.g. `"low"`, or `"xhigh"` on `xhigh`/`max`) | `"high"` (or highest listed when `light` is already `"high"`+ or `"high"` isn't listed) | A model with `reasoning.mandatory: true` rejects `"none"` with a 400 (Claude Opus 5.5, Gemini 3.5 Flash, Gemini 4 Argon). Off then maps to light (`L[0]`). |
| OpenRouter, model lists no reasoning | nothing sent | nothing sent | nothing sent | Auto is a no-op on such a route. |
| DeepSeek direct | `thinking: {type: disabled}` | lowest of `DEEPSEEK_EFFORTS` (`"low"`) | `"high"` | Already how `adapters.DeepSeek` works. It also adds empty `reasoning_content` slots to the history when thinking is on. |
| Anthropic direct, adaptive models (4.6 and later) | `thinking: {type: disabled}` | lowest listed effort above off (`"low"`) | `"high"` (or `L[-1]` if the model only lists `xhigh`/`max`) | **Bug to fix first:** today `"none"` sends no `thinking` field, and the 5.5 models then think adaptively at their default (medium). Opus 5.5 can't turn thinking off, so off maps to light. Disabling is refused with `xhigh` or `max`, which `off` never sends. |
| Anthropic direct, budget models (before 4.6) | no thinking | the low budget | the high budget | `_thinking_continues` already leaves thinking off when the tool loop holds a step without a thinking block. |
| OpenAI direct (o-series, gpt-5 and later) | light (until a model is known to accept `"none"`) | lowest supported level (`"low"`, or `"minimal"` if listed) | `"high"` | OpenAI's `/models` omits levels, so `OpenAI.model_reasoning` provides `DEFAULT_EFFORTS` (`low`, `medium`, `high`) until a probe or static override records `"none"` / `"minimal"`. |
| Generic OpenAI-compatible (the home lab's vLLM) | `reasoning_effort: "none"` (when probed as supported) | lowest measured level above off (e.g. `"low"`) | measured deep level (e.g. `"high"`, or same as light if binary on/off) | vLLM turns `"none"` into `enable_thinking=false` and any other level into `enable_thinking=true`; a template with only on/off thinks the same at light and deep. Unprobed generic routes omit the parameter (§2.3); the probe in §6 measures the home model's real set. |

Two things follow from the table:

- **The home model's set must be read or measured.** If the probe in §6 shows the home model only has on and off,
  `light` and `deep` both map to on, and plain chat turns still get faster at `off` (owner decision 3).
- **Fallbacks map on their own.** The turn's abstract level is chosen once. The primary and each fallback map it through
  their own adapter and model entry, so a turn that fails over from the home lab to DeepSeek or an `xhigh`/`max` model
  on OpenRouter still maps cleanly to that fallback's supported levels.

## 3. The design

### 3.1 The choice (Jev)

`triage_online` gains one question, `effort`, in the same `decide` call as `action`, `emoji`, `done` and `long`:

> How much should Dom think before he answers the newest messages?

| Choice | Criterion given to Jev |
|---|---|
| `off` | Small talk, banter, a greeting, a reaction, or anything Dom can answer from the conversation as it stands. |
| `light` | It needs a fact, a lookup, a tool, a plan or a few steps. |
| `deep` | A hard problem: careful reasoning, maths, code, a decision with trade-offs, or an answer where a mistake would matter. |

`Triage` gets `effort` and `effort_confidence`. The answer is read in code:

- `off` needs confidence of at least 0.70 (the threshold `triage.py` already uses for `done` and `long`).
- `deep` needs at least 0.85: "only when Jev is sure".
- Anything else, a malformed answer, or no answer is `light`.

Jev is asked only where triage already runs: online turns that are judged (not a follow-up, a catch-up, a resumed
turn or the last bot turn), in the owner's DM, friends' DMs and groups. The arrival verdict from the debounce carries
the choice, so a reply that started during the debounce has it.

### 3.2 The turn's level

Dispatch settles one abstract level for the whole turn just before `_run_turn`, in a small function in `dom/effort.py`:

1. **Start** from Jev's choice, or `light` when there is none (Jev failed, wasn't asked, or the turn wasn't judged: an
   opener, a noticing, a catch-up, an offline wake, background work).
2. **Floors.** `off` becomes `light` when the turn has a required tool (`intent.required_lookup` or the preferred-name
   request), a skill Jev picked, Jev's `long` answer, or an attachment in the unread messages. These are known before
   the first chat call, so the floor costs nothing.
3. **Groups** cap at `light` (owner decision 2, decided). Group replies are short, and the reply gates already cut long
   ones.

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

`Adapter.turn_effort(level, listed)` implements the per-model mapping and fallback rules in §2. `listed` is the model's
cached `ListedModel` entry (its supported levels and `mandatory` flag) or, for `Generic`, its cached probe result.
Outside a `turn_effort` block (background roles, a probe), auto means `light`.

### 3.4 Config

One new value for the existing field, on chat routes only:

```toml
[models.chat]
base_url = "..."
model = "..."
reasoning_effort = "auto"   # Jev picks off, light or deep per turn
```

- `"auto"` is accepted on `models.chat` and its fallbacks only. The other roles refuse it with a clear error
  (`dom/web/model_settings.py` already refuses an effort on search, embedding and triage).
- A fallback with a fixed level keeps it; a fallback set to auto maps the turn's level through its own adapter and
  model entry.
- The dashboard's effort list for a chat route gets **Auto (Jev picks)**, offered when the model reasons and Jev is
  configured. `model_lists.effort_error` accepts auto for those models.
- Phase 2 adds `[dispatch] think_more = false` (enabled on Dev first, then shipped after the Dev week).
- **Default for every install (owner decision 5, decided):** once adaptive effort ships (after a week running on Dev),
  `reasoning_effort = "auto"` is the default for **every install** — both new starter configs and existing installs
  whose chat route has no explicit fixed `reasoning_effort` set. An explicit fixed level stays respected, and on routes
  whose model doesn't reason (or is unknown/unprobed) auto safely sends nothing (§2.3). During the Dev week before
  shipping, auto is enabled on Dev only.

### 3.5 Turn log fields

| Where | Field | Values |
|---|---|---|
| The `triage` event's verdict | `effort`, `effort_confidence` | Jev's raw choice (`off`, `light`, `deep`, or `now_then_more` in phase 2) and its confidence |
| A new `effort` event, once per turn | `level`, `source`, `floor`, `phase` | `off`, `light` or `deep`; `jev`, `default`, `fixed` or `unknown_model`; the floor/cap that changed it (`tool`, `skill`, `long`, `media`, `group_cap`) or none; 1, or 2 for a think-more follow-up |
| Each `ModelCall` | `effort` | The wire value actually sent (`"none"`, `"low"`, `"high"`, `"xhigh"`, `"max"`, `"disabled"`, a budget, or null) |
| Each `ModelCall` | `reasoning_tokens` | From the response's usage, `completion_tokens_details.reasoning_tokens` (OpenRouter, OpenAI, vLLM, DeepSeek). Null when the provider doesn't split it out (Anthropic). |

The `turns.model_calls` column is JSON, so no migration. A step line `effort=off (jev 0.82)` goes into the visible
trace beside the existing `Jev action=…` lines. The turn report (O0) gains one table: time before the first bubble
and reasoning tokens by abstract level (and wire value).

### 3.6 Phase 2: answer now, think more, follow up

The owner wants Dom to answer fast and come back when he has thought it through — in **every chat**, like a human, not
only the owner's DM (owner decision 4, decided). Built as a separate PR, after a week of phase 1 on Dev.

- **The choice.** In every chat (owner's DM, friends' DMs and groups), with `think_more` on, the `effort` question gets
  a fourth choice, `now_then_more`: "A good quick answer is possible now, but a careful second look would add real
  value." It also needs confidence of at least 0.85. It is still one field, so still no extra call.
- **Phase 1** runs at `light`, with one line in the note: answer as well as you can now, and don't announce that you'll
  think more. Dom's existing keep-your-word check would put back "let me think about it" anyway. Because phase 1 is the
  immediate reply, groups stay fast and obey the `light` cap.
- **Phase 2** starts after the phase 1 bubbles are delivered, the way the stay check does
  (`attempt.stay_check`, traced with `turn_log.follow_up("think more", …)`). It composes an asynchronous follow-up turn
  at `deep` (since the fast reply has already landed), with the same window plus what Dom just sent, and an
  `extra_note`: you answered quickly above; think it through; send a follow-up only if it corrects, completes or
  substantially adds to your answer; otherwise send nothing. The follow-up goes through every reply check a normal turn
  does.
- **Group gate and talk share (owner decision 4, decided).** In groups, a candidate phase 2 follow-up does **not** go
  out on the chat model's say-so alone: **Jev judges** whether the candidate follow-up genuinely adds something to the
  conversation before it is sent (if Jev says no or fails, it is dropped silently). Any group follow-up that goes out
  **counts toward Dom's room-style talk share** (`dom/room_style.py`), obeys the room-style over-share rule (held back
  when Dom is over his fair share and unaddressed unless confidence clears the over-share bar), and respects the owner's
  "keep quiet here" (`pace`) directive.
- **It is dropped** when anyone writes again in that chat before phase 2 ends (the new message gets its own turn), when
  phase 1 failed, was flood-limited or ended in a reaction, or after four phase-2 runs in the last hour.
- **It is never shown as typing** while it thinks. The executor's typing pause applies only if a follow-up is sent.

Rejected: letting the chat model ask for a second look with a key in its JSON answer. That is a third optional key in
a format that already gets `side_summary` and `mind`, and the model can't judge its own answer before writing it.

## 4. PR plan

Both PRs target release **0.10.1** (owner decision 6, decided) and wait for step 8 of the ordering plan (`triage.py`,
`model_settings.py` and the settings screen are busy until then). Neither needs a migration.

**PR E1: adaptive effort (phase 1).**
- `adapters.py`: `turn_effort` per adapter and the per-model mapping rules (§2.1–§2.4); `ListedModel.mandatory` read by
  OpenRouter and Anthropic; unknown-model safe fallback (omit parameter when unknown, `DEFAULT_EFFORTS` without `off`
  when reasoning is known but levels are unlisted). `anthropic_api.py`: `off` sends `thinking: {type: disabled}`, and
  Opus 5.5 maps `off` to `light`. `llm.py`: the `turn_effort` context and the auto branch in `_post`. `triage.py`: the
  question and the two fields (`off` / `light` / `deep`). The level function and its floors/group cap live in a new
  `dom/effort.py`. `dispatch.py`: one call around `_run_turn`. `turn_log.py`: the two `ModelCall` fields and the
  `effort` event. `config.py`, `model_settings.py`, `model_lists.py`, probe cache in `kv`, and the settings component:
  `auto` (enabled on Dev for the one-week soak; becomes the default for every install when it ships in 0.10.1).
- Tests:
  - Adapters & per-model mapping: the wire body for `off`, `light` and `deep` on every adapter in §2.4, including an
    `off`/`low`/`high`/`xhigh` model, an `xhigh`/`max`-only model, a mandatory model, a model that lists no reasoning,
    a model with unlisted levels, a completely unknown model (omits the parameter), and a cached home-route probe entry.
  - Anthropic: `off` on a 5.5 model sends `disabled`; `off` on Opus 5.5 maps to `light`; a history that holds thinking
    blocks from an earlier `deep` turn, sent at `off`.
  - Triage: the question is asked once in the same call; the thresholds (`off` >= 0.70, `deep` >= 0.85); malformed or
    missing means `light`.
  - Level: each floor; the group cap at `light`; unjudged turns get `light`; a Jev failure gets `light`.
  - One level per turn: a tool loop, a put-back, the repair round and a fallback all send the same abstract level, each
    mapped through its own route's model entry.
  - Config: `auto` accepted on chat and its fallbacks, refused elsewhere; default becomes `auto` once shipped while
    explicit fixed settings remain respected; the dashboard offers it for reasoning models; `config_reference`
    regenerated.
  - The turn log: the fields are written and read back by the turn report.
- Dev check (§6), including a full week on Dev before shipping `auto` as default.

**PR E2: think more (phase 2).** The fourth choice across every chat (owner DM, friends' DMs and groups), the
asynchronous `deep` follow-up, Jev's group follow-up gate, room-style talk-share accounting, the drop rules and the
hourly cap, with tests for each chat scope, Jev rejecting vs approving a group follow-up, talk-share counting and
over-share holding, each drop rule, a follow-up that sends nothing, and a new message from any participant cancelling
phase 2 mid-call. Dev check §6, step 5.

## 5. Risks

| Risk | What limits it |
|---|---|
| Thinking off makes format faults more common (the cloud route already malforms one turn in three). | The Dev check compares the malformed and salvaged rates by level. If off is worse on a route, that route's off maps to `light` instead via one entry in the adapter's static table in `dom/adapters.py`. |
| A chat turn that needed thinking runs at off. | Floors for tools, skills, long tasks and media; `off` needs 0.70 confidence. The owner's blind look in §6 is the check. |
| The home model has only on and off (or unusual level names). | Measured on Dev (§6, step 2) and cached per `(base_url, model)`; owner decision 3. |
| A provider rejects a level. | Mapping follows the model's listed/measured levels and `mandatory`, and unknown models omit the parameter rather than guessing. A 400 is already not worth a fallback (`llm.fallback_worthy`), so the PR tests every table row and the dashboard probe sends the auto mapping. |
| Thinking blocks across turns at different levels (Anthropic). | One level per turn; a test with mixed history. |
| Phase 2 feels like spam (especially in groups). | 0.85 confidence, sends nothing unless it adds something, in groups Jev also judges whether the follow-up adds enough and it counts toward room-style talk share (and over-share / `pace` rules), four an hour at most, dropped when anyone writes. |
| Making auto the default breaks an install with a non-reasoning or custom model. | Non-reasoning and unknown/unprobed models safely omit the parameter (§2.3), and auto ships as the default only after a full week on Dev. |
| It touches files other tracks own. | See §7. |

## 6. Dev check

Dev only, never the real Dom until the owner says so. Auto ships as the default for every install only after a full week
on Dev (owner decision 5).

1. **Baseline.** A day of normal owner use on Dev with the current config. Run the turn report (O0): time before
   the first bubble, reasoning tokens, malformed and salvaged rates, by route.
2. **Probe the home route.** Short requests to the home lab across its candidate wire levels (`none`, `low`, `high`,
   and higher if advertised). Record which levels are accepted and the reasoning tokens and time for each. Cache the
   measured level set for the home model; if `low` equals `high`, note it for owner decision 3.
3. **Switch Dev to auto.** Then a scripted round in the owner's DM: ten small-talk messages, five tool asks (a
   reminder, a search, a calendar look), three hard questions. In the turn log, each turn shows the abstract level, the
   source, the wire value and the reasoning tokens. Expect `off` for the small talk, `light` for the tool asks, `deep`
   for at most the three hard ones. Also verify in a test group that a hard question stays capped at `light`.
4. **A week on Dev at auto** (checking the turn report after day 1 and again at the end of the week). Pass if the
   median model time before the first bubble on `off` turns falls by at least a third against step 1, the malformed and
   salvaged rates don't rise, no provider 400s occur from mapped levels, and the owner, shown ten `off`-turn replies
   beside ten from step 1 without labels, doesn't pick out the `off` turns as worse.
5. **Fallback and phase 2.** Point the primary at a dead address for a few turns: the fallback maps the turn's abstract
   level through its own model entry. With PR E2: test hard questions in the owner's DM, a friend's DM and a test group —
   each gets a quick `light` answer, then a `deep` follow-up or nothing; verify in the group that Jev gates the
   follow-up and that a sent follow-up counts toward room-style talk share; verify that a message sent by any
   participant while phase 2 thinks cancels it.

## 7. Files other tracks own

From the ordering plan §5. The adaptive-effort track owns `llm.py`, `adapters.py` and the new `dom/effort.py`.

| File | Other track | Note |
|---|---|---|
| `triage.py` | Cross-chat 1 (#250 noticing) and room style | Effort adds one question and two fields (plus the group follow-up check in PR E2). Room style adds a line to the Jev state. Rebase after step 8. |
| `dispatch.py` | Cross-chat 1, side threads A, room style, cross-chat 2 | One call around `_run_turn`; phase 2 adds one start beside the stay check. |
| `room_style.py` | Room style | PR E2 counts sent group phase-2 follow-ups toward Dom's talk share and checks the over-share rule. |
| `model_settings.py`, `config.py`, `Settings.svelte` | Cross-chat 1, onboarding, plugins B and C | Regenerate the config reference; never hand-merge it. |
| `anthropic_api.py`, `model_lists.py`, `turn_log.py` | not in the ordering plan's table | Small additions. `turn_log.py` is also read by O0's report. |
| `doctor.py` | Stage 6 O4 | Only if the probe change needs it; O4 goes after this track. |

## 8. Owner decisions

1. **Where auto is switched on.** *Proposed:* as a value of the chat route's existing effort setting
   (`reasoning_effort = "auto"`, "Auto (Jev picks)" on the dashboard), not a separate switch. It sits where the
   owner already sets effort, and a route whose model doesn't reason never shows it.
2. **Effort levels and groups (A2).** *Decided:* effort is abstract (`off`, `light`, `deep`), mapped per model to the
   levels that model actually supports (some have `off`/`low`/`high`/`xhigh`, some only `xhigh`/`max`, and the home
   model's set is read or measured). `light` means that model's lowest thinking level above `off`. Groups are capped at
   `light` for the immediate turn.
3. **If the home model has only on and off.** *Recommendation (pending §6 step 2 probe):* tool turns keep thinking on
   there (`light` maps to the lowest thinking level above `off`, which is on), so tools stay right. Only plain chat
   turns get faster at `off`.
4. **Where phase 2 runs (A4).** *Decided:* every chat (owner's DM, friends' DMs and groups), like a human — not only
   the owner's DM. In groups the follow-up only goes out if Jev judges it adds something, and it counts toward the
   room-style talk share. Still its own PR after a week of phase 1 on Dev.
5. **Default for installs (A5).** *Decided:* `auto` is the default for every install once it ships. It ships only after
   a week on Dev.
6. **Release.** *Decided:* `0.10.1`.
