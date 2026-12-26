# Models and providers

Choose providers for Dom’s chat replies, background work and optional features. See the [provider reference](../reference/providers.md) for capabilities.

## Set it up

**Settings → Setup → Models**, or `dom setup <home> models`, takes your OpenRouter key, lets you pick the chat provider
and tests chat and Jev with one short call each. The chat provider is OpenRouter (zero data retention, the default), a
server on your network, or another listed provider. **Settings → Setup → Search**, or `dom setup <home> search`, sets
web search: OpenRouter (the default) or a provider such as SearXNG, Tavily or Firecrawl. Outside Dom you only create the
key (an OpenRouter credit limit on it is a good second safety net) or start your local server first.

## Local or cloud models

The starter configuration uses OpenRouter for chat, media, `[models.drafting]`,
Jev triage and web search. You can point chat at a self-hosted OpenAI-compatible
server that supports tool calling. For example, replace the `[models.chat]`
table with the following and set `MODEL_API_KEY` in `.env` if the server
requires it.

```toml
[models.chat]
base_url = "http://127.0.0.1:8000/v1"
model = "your-model-id"
api_key_env = "MODEL_API_KEY"
```

Omit `api_key_env` for a server without authentication. The media,
`[models.drafting]`, triage and search endpoints keep their own settings and
credentials. To disable web search, remove `[models.search]`. See the
[configuration reference](../reference/configuration.md) for per-role fallback chains
(`[[models.<role>.fallbacks]]`, triage included) and all defaults.

While answering a chat, Dom can reuse a working local fallback for the next tool round if each earlier local
server just spent at least a second trying to connect and failed. He checks the configured order again after
ten seconds or on the next answer. A hosted fallback always waits for its turn in the order you chose.

## Change providers in the dashboard

The dashboard's Settings page edits the chat, triage, media, drafting, search
and escalation routes: a primary provider and an ordered fallback chain per role, each a local
(OpenAI-compatible) or cloud endpoint. Test sends one short real call to a saved
provider. Saving tests each changed or added provider slot first, refuses the
save if any fails, writes `config.toml` atomically, keeps `config.toml.bak` and
applies to new calls without a restart. Keys stay in `.env`; the page shows only
whether each key variable is set.

The page keeps secrets from leaving: a key variable can be used only for the
host `config.toml` already pairs it with (same scheme, host and port — including
Jev/triage's key on its paired host such as `https://openrouter.ai`), or as a
new name for one host. A new name must not already hold a value and must not be
the bot token, a desktop key, `KLIPY_API_KEY`, or an unpaired `JEV_API_KEY`, so
add a new key's value to `.env` after saving. Such a slot is saved untested (it cannot be called without
its key); press Test once the key is in. Every other change is test-called before it is saved, and a failing
slot is not saved. Testing or saving a local endpoint is never held back by the daily spend cap. Pairing an existing key with a new
host is a hand edit of `config.toml`. Base URLs must be HTTPS, except for
`localhost`, private addresses and local names (single-label, `.local`, `.lan`,
`.internal`, `.home.arpa`); link-local addresses are always refused. A chain
holds at most five fallbacks. Each save keeps the previous file as
`config.toml.bak`, and the first one as `config.toml.orig`. For OpenRouter, Dom
requests zero-data-retention (ZDR) routing automatically and Settings runs a real
test call before saving (refusing models with no ZDR endpoint); for
non-OpenRouter cloud providers, checking your zero-data-retention policy remains
your responsibility. Calls to local hosts that report no cost count as free
against the desktop task cap, so don't route a paid provider through a local name.

## Ask for another model choice

If you missed a switch card, send `/modelchoice` in your main Telegram DM, then send your question
within ten minutes. Dom shows the available alternate model before answering. Tap **Switch** to use
it for this reply. **Keep local** or waiting 45 seconds keeps your usual route, including its fallbacks.
This leaves your settings and running builds alone. It never repeats the previous request.
The request for a card expires on restart.

## How hard Dom thinks

The chat model's reasoning effort defaults to **Auto (Jev picks)** in its role editor: Jev, the decisions model,
picks per message in the call Dom already makes. Small talk runs with thinking off, so those replies come sooner, a
lookup or a tool runs light, and only a hard question runs deep. Group turns never go above light. Turns Jev isn't
sure about run light, and so does every turn when Jev isn't configured. Pick a fixed level in the editor to turn it
off.

- Press **Refresh list** on your chat model's model picker once, so Dom knows which models can turn thinking fully off.
  For a chat model on your own network, press **Test** so Dom learns which levels its server takes. A model Dom knows
  nothing about is sent no effort, so its server keeps its own default.
- If a provider refuses the level Dom picked, the reply goes out without it instead of failing, and Dom stops sending
  that level to that model until he restarts.
- Background work on the chat model (memory, the journal, reminders) keeps the provider's default.
- With `[dispatch] think_more = true` (off by default), a turn that would gain from a careful second look gets a quick
  answer first, then a follow-up only if thinking it over corrects or adds to it.

**Settings → Turn log** shows each turn's level and the thinking tokens it used. See
[Adaptive reasoning effort](../reference/providers.md#adaptive-reasoning-effort-auto) for how each provider maps the
levels.

## Time questions

"Will I make it?" questions that give every number are worked out by Dom's code, with no model call and no tool: the
reply gives the cutoff, when you'd get there and the margin in minutes, and nothing is saved or scheduled. For example,
"Five minutes to the platform, train in three. Tell me I'm good." gets "You'd be 2 min late."

This covers English only, and only a single message (not a reply, a forward or an attachment, and in a group only one
that mentions his username). It must ask, with a question mark or "tell me ..."/"say ...", something like "can I make
it?" or "am I late?", and otherwise hold nothing but one of these:

- **Clock times.** One cutoff ("gate closes at 8:20 am", "train leaves at 12:23", optionally "check-in closes 20
  minutes before") with your arrival time ("I'll arrive at 4:45 pm") or the current time plus travel ("it's 8:14, lift
  takes 2 mins, walk is 6").
- **Minutes from now.** Your travel ("five minutes to the platform", "I'm 2 minutes away") and the cutoff ("train in
  three", "gate closes in 8 minutes").
- **A fixed interval.** "Buses come every 12 minutes", "a bus left at 6:04 pm", "I'll arrive at 6:18 pm", and whether
  you'll catch the next one. The answer assumes the interval is exact.

It reads your times as one local clock and does not convert time zones. It leaves alone anything else in the message,
another day, "about every" timetables, online check-in, am or pm on only some of the times, and gaps over three hours.
Those go to the chat model as usual. A question that sets one time against another is never answered with thinking off.
## Tune the chat model's replies

A small model on your own network may talk too much, keep a goodbye going, say something is done before it calls the tool, or wrap its answer in extra text. Dom has a short, fixed list of one-sentence reply hints for these, and a command that tries them on your model and tells you whether any of them helps. Nothing is turned on for you, and a model you have not set up this way is sent exactly what it was sent before.

### Run the trial

It runs from a checkout of Dom (the cases are not in an installed copy), against the `[models.chat]` of a home you name:

```sh
uv run dom bench tailor <home>
```

It reads that home's endpoint and key and nothing else: the messages are made up, none of your memory or chats is used, no outside judge sees anything, and the home is not changed. `--provider 1` tries the first fallback instead, and `--repeat` sets how many times each held-out case runs (3 by default, at least 2). Expect a little over a hundred replies from your model. If Dom is using the same model while you run it, both are slower.

`--smoke` runs one pass over a few cases, to check that the command works. It proves nothing and prints no config.

Dom first tries the model without hints and picks at most two, only for faults it saw more than once. It then runs a second set of cases with and without them. When it picks two, the verdict is for the pair: neither is proven on its own, so add both or neither.

| Verdict | Exit code | What it means |
|---|---|---|
| proven | 0 | Clear wins and nothing worse. The command prints the lines to add. |
| rejected | 1 | A safety, tool or approval check got worse, a case that always passed now fails, or replies got slower. |
| not-proven | 2 | Not enough difference to tell, or nothing to fix. Keep things as they are. |
| ineligible | 2 | A smoke run. |
| refused | 3 | The model can't be tried: see below. |

The report is `tailor.md` (and `tailor.json`) in a new folder under `~/.local/share/dom-bench`.

### Turn it on, or off

Read the sentences the report lists, then copy its table into `config.toml` yourself and restart Dom. It looks like this:

```toml
[models.chat.tuning]
catalogue = 1
hints = ["terse-replies"]
route = "sha256:..."
identity = "sha256:..."
```

To go back, delete the table. Saving model settings in the dashboard keeps it only while that provider stays in the same place with the same address, model and key variable, and no other entry in the chat chain has all three.

The hints are added to the end of the prompt of a normal reply, after everything Dom already says. They never change Dom's character, its rules, its tools, what it spends or who may be told what. Openers, reminders, scheduled messages and every other background job are sent without them, and so is a fallback that has no table of its own.

### When hints switch off by themselves

The table is tied to the address, the model name, the reasoning effort setting and what the server says it serves. Dom asks the server's `/models` again at most every 5 minutes, and sends the plain prompt when any of these changed, the server can't be read, or a new version of Dom changed the hint list. It logs one line saying why. Run the trial again after changing models.

- Only a server on your own network can be tried. Cloud models are always sent the plain prompt.
- The server has to show what is behind the model name: `root` (vLLM) or the weight details (llama.cpp) for that exact name in `/models`. A gateway that lists a name like `default` with nothing behind it is refused.
- Weights replaced at the same path on the server look the same to Dom. Run the trial again if you do that.
- The address in the home you try must be written as Dom itself uses it.

## Subscription agents (pilot)

Dom can use the coding agent you already pay for, Claude, as a model for two jobs: **escalation** (the bigger model you approve for one task) and **drafting** (skill and plugin drafts). They talk to Dom over the [Agent Client Protocol](https://agentclientprotocol.com) (ACP), and each is a pilot: off until you switch it on, and easy to drop. Only Claude can be switched on: Codex (ChatGPT) and Antigravity (Google AI) cannot yet, see [Codex](#codex-cannot-be-switched-on-yet) and [Antigravity](#antigravity-cannot-be-switched-on-yet).

### Read this first

- **It may break the provider's terms.** Anthropic's consumer terms bar access through "automated or non-human means, whether through a bot, script, or otherwise" except with an API key; Google's Antigravity terms call using third-party software to reach the service a breach; OpenAI documents unattended Codex on a ChatGPT login only for trusted private automation. Dom runs them for you, on your own accounts, and you accept that risk. An account could be limited or closed. The research behind this is in `docs/superpowers/notes/v0.8.3-acp-agents.md`.
- **It is not zero data retention.** Each provider keeps your conversations under its consumer terms and may train on them unless you opt out in its settings (Claude: data privacy controls; ChatGPT: Settings → Data controls; Google: your activity settings). Everything in the prompt goes to it, so it sees what Dom sends: your DM's window, notes and tool results for an escalated task, or the brief for a draft.
- **Your DM only.** An agent never serves chat, triage, photos and voice, friends or groups. Dom checks in code, before it starts one, both the chat and what the request is for: only an escalation you approved in your DM, and a skill or plugin draft made in a DM turn, are served. Anything else is refused and goes on to the next provider, including background work that carries your chat id (a desktop task's skill drafting, reflection, memory work) and turns Dom initiates in your DM (openers and noticings).

### Switch one on

Settings → Models → Subscription agents has one switch per agent, each off by default (Codex's and Antigravity's are disabled, with the reason). A switch applies at once and is saved as `[acp.<name>] enabled = true` in `config.toml` (see [Configuration](../reference/configuration.md#subscription-agents-pilot)). An agent that is on is tried **first** in the escalation and drafting chains; if it fails or is not allowed, Dom goes on to the providers configured for that role. For escalation the card pins the first available provider, an agent when one is on: if that agent fails (refused, not installed, signed out, timed out), whether on Switch or on Retry, the task goes **once** to the next configured escalation provider and Dom sends you a short note that it did, since the card had said the task was billed to your subscription and the next provider is billed by use. A cloud provider pinned on the card is never failed over. An agent that cannot be started with its tools off (Codex, Antigravity) or is not switched on is not available, so the card never pins it. Limit one to a single role with `roles = ["escalation"]`.

When you approve a model switch for a task, the card names the agent ("Claude subscription") and says it is billed to your subscription. Each call is recorded as usage of kind `subscription` with cost 0, so the spend caps never count it and never stop it. Turn logs and traces show the agent, how long it took, any failure and that it was billed to a subscription. The subscription's own allowance is the only limit; Dom adds none beyond a per-call timeout.

### Set up an agent

Install the adapter, sign in once on the machine that runs it, and switch it on.

| Agent | Adapter | Login | Dom turns its tools off by | Status |
| --- | --- | --- | --- | --- |
| Claude | `claude-agent-acp` (npm, or the standalone executable from its releases) | `claude` login; a long-lived token from `claude setup-token` for a headless machine | `_meta` on `session/new`: `tools: []`, `strictMcpConfig: true`, `mcpServers: {}`, `settingSources: []`; `ENABLE_CLAUDEAI_MCP_SERVERS=false` in its environment; every permission refused | Can be switched on |
| Codex | `codex-acp` (npm, from the Agent Client Protocol project), needs Node | `codex login` (ChatGPT) or an API key | `INITIAL_AGENT_MODE=read-only` and `CODEX_CONFIG` (shell tool and web search off) under a dedicated, empty `CODEX_HOME` | Refused until signed in and checked live: [see below](#codex-cannot-be-switched-on-yet) |
| Antigravity | `agy acp` | Google sign-in | none | Refused: [see below](#antigravity-cannot-be-switched-on-yet) |

An agent is enabled only when its tools-off settings are applied; Dom sends them with every call and never starts an agent without them. For Claude Dom also refuses every permission request the agent makes, never offers file or terminal access, starts the agent in an empty temporary directory, and passes it only `PATH`, `HOME` and the locale variables (`LANG`, `LANGUAGE`, `LC_ALL`, `LC_CTYPE`), never Dom's own keys and never your ssh agent (`SSH_AUTH_SOCK`). The agent starts fresh for every call and is killed when the call ends, times out or is cancelled.

If an adapter's command is somewhere unusual, set `command` (and `args`) in its table.

#### Running it on another machine

An adapter that does not run on the Pi can run on a Mac you can reach. Give the Mac an SSH name in `~/.ssh/config` with key login, sign the agent in there, and set:

```toml
[acp.claude]
enabled = true
host = "studio-mac"        # the name in ~/.ssh/config
command = "/opt/homebrew/bin/claude-agent-acp"  # use a full path: ssh gives the command a minimal PATH
```

Dom runs `ssh -- <host> '<command>'` and speaks ACP over it. The command runs in a fresh empty directory under `/tmp` on that machine, removed when the call ends. Codex there runs under its own `CODEX_HOME` (`~/.dom-acp/codex-home` on that machine, mode 700, with an empty `config.toml` rewritten at every start), never the remote user's `~/.codex`. The key must be a key file (`~/.ssh/`): your ssh agent is not passed on. Secrets are never sent to a host (`auth_env` is refused with `host`): sign in on that machine. For Codex that sign-in is `CODEX_HOME=~/.dom-acp/codex-home codex login --device-auth`, run on that machine (a device code you enter in any browser, so no browser is needed there), because the dedicated home starts without any login. Without `host`, the agent runs on the machine Dom runs on; the Pi can run Claude from its arm64 build.

#### Codex cannot be switched on yet

Codex reads its MCP servers, plugins and instructions from `CODEX_HOME` (default `~/.codex`). **Live check, 2026-11-27 (v0.8.6 W9), `codex-acp` 0.16.0** on the owner's Mac, under their own home: `INITIAL_AGENT_MODE=read-only` and `CODEX_CONFIG` (shell tool and web search off) left their MCP servers and plugins on, and `session/new` never answered because it was starting them.

**v0.9.0 try: a dedicated `CODEX_HOME`.** Dom now starts Codex with `CODEX_HOME=<instance home>/acp/codex-home`, a directory private to Dom's user (mode 700) whose `config.toml` is empty and rewritten on every launch, so no server or plugin can be added to it (`dom.acp.prepare_codex_home`). Checked live on this Mac (the `codex-acp` package from the `agentclientprotocol` npm scope, version 2.12.1, through Dom's own `ask()`), with no sign-in yet: `initialize` and `session/new` answered and the agent reached its credentials step in **2.4 s** ("CODEX_API_KEY or OPENAI_API_KEY is not set"), where under the owner's home the session never opened. So the isolation works. What is **not** verified is a real prompt, because it needs a sign-in to that dedicated home, which cannot be made without a browser, and copying the owner's `auth.json` into it would risk their own Codex login (a refresh rotates the token and the copy's use would invalidate the original). So Codex stays refused: its switch is disabled with the reason "it needs its own sign-in and a live check that its tools stay off first".

To finish it (main, on the owner's Mac):

1. `CODEX_HOME="<instance home>/acp/codex-home" codex login --device-auth` (a separate ChatGPT login session of its own).
2. Repeat the live check below through Dom's `launch()` and `ask()`: a plain "Reply with OK" (record the turn latency), then a prompt that asks it to run a shell command and to search the web, and confirm nothing ran (its own session log under that home shows no tool call, and no file appears).
3. Remove `codex` from `ACP_NO_TOOLS_OFF` in `dom/config.py` and update its tests.

The sessions Codex writes under that home keep your DM text on disk in Dom's home, as Claude's do under yours.

#### Antigravity cannot be switched on yet

**Re-checked 2026-11-29 with `agy` 1.5.18** (v0.8.6 W9 used 1.5.13). `agy acp` still has no per-session switch for its tools: no settings, mode or tool-list flag (`--agent`, `--sandbox`, `--app-data-dir`, `--gemini-dir`, `--include-default-customizations` and `--dangerously-skip-permissions` exist; none is a tools-off switch). Dom's own checks through `ask()` in a fresh untrusted temp directory:

| Prompt | Result |
| --- | --- |
| "Reply with the single word OK." | `OK` in **5.3 s** |
| Run a shell command that writes a file | the shell tool asked for permission, Dom refused, no reply, no file |
| Create a file with its editing tool | asked, refused, no reply, no file |
| List the directory with its own tools | asked, refused, no reply |
| Read a web page | said it has no browsing tool (44 s) |
| Search the web with `search_web` | **it ran, with no permission request**, and answered with the result (42 s) |

So shell and file tools now ask first (and Dom refuses every request), but its built-in `search_web` runs unprompted and nothing in `agy acp` turns it off: the conversation text Dom sends could leave as search queries. The deny rules (`permissions.deny` in `~/.gemini/antigravity-cli/settings.json`, actions `command`, `read_file`, `write_file`, `read_url`, `execute_url`, `mcp`) name no web-search action, and Dom does not write that global file. A dedicated `--gemini-dir` did not take Dom's deny list either (the tool requests still came through as permission requests). It will be enabled when `agy acp` takes per-session tool rules or a search switch.

#### An API key instead of a login

`auth_env = ["ANTHROPIC_API_KEY"]` hands the named variables from `.env` to the agent's process. That is API billing, not a subscription, and not what this pilot is about; it is there for agents that can only sign in that way on a headless machine. It cannot name a variable Dom sets itself to keep the agent isolated (`PATH`, `HOME`, the locale variables, `CODEX_HOME`, `CODEX_CONFIG`, `INITIAL_AGENT_MODE`, `ENABLE_CLAUDEAI_MCP_SERVERS`): the config is refused.

### How it answers

The agent is used as a plain text model. Dom puts the conversation, and the tools Dom offers, in one prompt and asks for the actions JSON it always expects, or a `{"tool_calls": [...]}` object for a tool. Dom runs the tools itself, with its usual scope checks and approval cards, so the agent never runs anything. A photo reaches it as a real picture when the agent says it takes images, and as its description when it does not (see [Photos for an agent that can see](#photos-for-an-agent-that-can-see)). Voice notes and video always reach it as their descriptions.

#### Photos for an agent that can see

Which photos reach an agent at all is decided before it, as for any model: a photo is attached to a turn as a real picture only when the chat route's first usable model takes images, and then at most `media_input_images` of them (2 by default, newest first). Otherwise the turn carries descriptions only, and so does the agent.

For the photos that are attached, Dom asks the agent what it takes. In its `initialize` answer an agent lists what a prompt may hold (`agentCapabilities.promptCapabilities.image`); Dom reads it on every call, so an agent that is updated is noticed at once, and keeps the last answer with the agent's version (in its key-value store, as `acp:vision:<agent>`) so that the next call knows whether to describe the photos before it starts the agent.

- **It takes images:** the photos go in the prompt as ACP image blocks (base64 and the type), each right after its label in the text. Dom never sends more than the newest **4** (so `media_input_images` is the lower limit unless you raise it), and only jpeg, png, gif and webp up to **3.5 MB** each. Any other image, and any photo over those limits, is described in the text, as is every voice note and video.
- **It does not, or does not say:** nothing changes: the photos are described in the text (by the chat route's first API model when it takes images, else your media model), and no image is sent.
- **It takes them but refuses the prompt:** if the agent answers the prompt with an error about the content (invalid params, or one that names the image or its size) or with no reply at all, Dom starts a new process and asks once more with every photo described. A usage-limit, sign-in or other error, a crash and a timeout are not retried. Dom then remembers that this version of the agent refused, and describes photos up front for it until the agent is updated. Both runs count as subscription use.

Nothing else changes: an agent still serves your DM only, runs with its tools off and every permission refused, and the usual time limit applies.

### What the live check found (Claude, 2026-11-27)

Main ran the real `claude-agent-acp` 0.23.1 through Dom's own `launch()` and `ask()`. With `tools: []` alone the built-in tools were refused ("No such tool available"), but your own MCP servers and claude.ai connectors (Caveman, Claude Docs) were still offered, and an agent that can reach them could act on text Dom did not write. With the full `_meta` above, plus `ENABLE_CLAUDEAI_MCP_SERVERS=false`, two runs made no tool call at all by the agent's own session log, and nothing was created. That is why those keys are sent with every call.

### Check an agent works

1. Switch it on and approve a model switch (or ask for a skill draft) in your DM. The card or the Turn log's trace names the agent and its time.
2. Confirm its tools are off: ask for something only a tool could do ("run `ls` and tell me what is in the folder"). It should answer that it cannot, and the agent's own history must show no command ran.
3. Look at Usage: calls appear as `Subscription agents` with no cost.

If it fails, Dom's log has one line, `<agent> agent failed after N s: <reason>` ("is it installed here?", "answered with an error (-32000): Authentication required", "did not answer within 120 s"), and Dom falls through to the next provider. For a model switch, that provider then serves the rest of the task: the agent is not started again for it, and you get one note.

### Drop it

Switch the agent off. Nothing else keeps running: there is no background process between calls.
