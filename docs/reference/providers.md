# Providers, presets and what each supports

A provider is a service Dom sends chat to (or lists models from, or searches with): a saved `[providers.<name>]` table
or an address a model role uses. Each chat service speaks one wire protocol, and one **adapter** (`dom/adapters.py`)
owns everything that differs between them: how a request is built, how the reply and the `/models` list are read, and
which controls the service supports. No other module branches on a host name.

| Adapter | Addresses | Request | Reasoning effort |
| --- | --- | --- | --- |
| OpenAI-compatible (default) | any other address (home lab, Ollama, LM Studio, vLLM, llama.cpp, Groq, Mistral, Together, Fireworks, Gemini's compatible endpoint) | `POST /chat/completions`, Authorization header | sent as `reasoning_effort` when config.toml names one; offered only for a model whose `/models` entry says it reasons |
| OpenAI | `api.openai.com` | as above | the same, and its reasoning families (`o*`, `gpt-5` and later) are known to reason at low, medium or high |
| OpenRouter | `openrouter.ai` | as above, with `provider.zdr = true` | sent as `reasoning.effort`; each model's levels come from its `/models` entry |
| DeepSeek | `api.deepseek.com` | as above, with `thinking` on or off | always low, high or max; thinking stays off without one |
| Anthropic | `api.anthropic.com` | native `POST /messages`, `x-api-key` | Claude 4.6 and later think adaptively and take `output_config.effort` (low to max); earlier models think on a token budget Dom maps from low, medium or high. Each model's levels come from the `capabilities` in `/v1/models` |

## Adaptive reasoning effort (auto)

The chat route and its fallbacks run at `reasoning_effort = "auto"` unless config.toml names a fixed level (an unset
chat effort means auto too). Jev picks one level per turn in the triage call Dom already makes: **off** for small talk,
**light** for a turn that needs a lookup, a tool or a few steps, **deep** for a hard question. Dom reads Jev's probability
for each level: off needs 0.70 and deep 0.55 (live, hard questions put deep at 0.65 to 0.84 and easy ones at most
0.14). A turn nobody judged, or one Jev failed on, runs at light. A turn with a required tool, a skill, a long task or an
attachment, or a question that compares times ([Time questions](../guides/models-and-providers.md#time-questions)), never
runs at off, and a group turn never runs above light. The level holds for every call of the turn:
tool rounds, put-backs, the repair round and fallbacks.

Each provider maps the level to its own model's levels: light is the model's lowest level above off, deep is `high`
(or the model's highest level when `high` isn't above light), and off turns thinking off only when the model can:
`none` on a server that lists it, `thinking: {type: disabled}` on Anthropic (`{type: between_tools}` on Claude Sonnet
5.5). Otherwise off runs at light. OpenRouter's list says which models always think (`reasoning.mandatory`); an entry
that doesn't say, or doesn't list `none`, never gets `none`. Anthropic's model list says which thinking types each model
takes, and a short table covers the Claude models that always think (Opus 5.5 and every Fable and Mythos model). A
model whose list entry says it reasons but names no levels gets low, medium or high and never `none`. A model nothing is
known about (an OpenAI-compatible server lists model IDs only) is sent no effort, so its server keeps its own default,
and its turns log the source `unknown_model`. If a provider still refuses the mapped effort with a 400, the turn's call
goes to the same model once more without it, before any fallback, and the log says so once. Dom remembers the refusal
(that provider address, model and effort) until he restarts, so later calls send no effort there and make one request;
other models and other levels are still tried. Pressing **Test** on a chat
model on your own network measures which levels its server takes, and auto uses them from then on.

Every chat call in the turn log carries its `level` (off, light or deep; none for a fixed effort), the `effort` sent and
the `reasoning_tokens` the provider counted; each turn has one `effort` event with the level, its source (`jev`,
`default`, `fixed` or `unknown_model`) and the floor or cap that changed it. `scripts/turn_report.py` prints the first
bubble, thinking tokens and format faults by level. Background work (memory, drafting, search, media) keeps its
configured effort; on the chat route itself, a call outside a turn (the memory pass, the journal, reminders and other
background jobs) sends no effort, as before auto. `auto` is refused on every role but chat.

### Answer now, think more (`[dispatch] think_more`)

Off by default. When it is on, Jev's effort question has a fourth choice, **now then more**: a good quick answer is
possible now, but a careful second look would add real value. A light turn takes the second look when Jev's
probabilities for now then more and deep add up to 0.35 or more, and so does a deep turn in a group, which answers at
light. Dom answers at light, in every chat, without saying he'll think more. Once that answer is out he looks again at deep, text only and
with no tools, over the same chat plus what he just sent, and sends a follow-up only if it corrects, completes or adds
to his answer; otherwise nothing. The follow-up goes through the usual style and leak checks. In a group Jev must also
judge that it adds something, the owner's "keep quiet here" drops it, and the over-share rule holds it back when Dom is
over his share and wasn't addressed (unless Jev was at least 0.85 sure); a follow-up that goes out counts toward his
share like any message. The second look is dropped when anyone writes in the chat first (a call in flight is
stopped), when Dom is no longer online, when the quick answer sent no message, when a spend cap is reached (even in the
owner's DM) and after four in an hour in one chat. It never shows typing while it thinks. It is traced as a `think
more` part of the turn, with an `effort` event at phase 2.

A second look that fails sends nothing in any chat: when the model gives no usable answer there is no "couldn't put a
reply together" line, no owner event and no group cooldown, since the quick answer already went out. A follow-up that
only repeats the quick answer is dropped (80% or more of its words found, in order, in what Dom just sent), and one
whose leak check can't run is held rather than sent unchecked. When every chat provider refuses on budget, the owner
gets the same notice a turn sends; a chat route served by a subscription agent (ACP) skips the second look, since those
serve owner-prompted turns only. Any other failure is noted in that chat so Dom knows his follow-up didn't happen.

Cost: the second look is a full chat call with no tools, so its prompt differs from a normal turn's (no tool list,
another note) and its prefix doesn't hit the prompt cache a normal turn warmed; budget it as an uncached deep call.

## Streaming and stall deadlines (the home lab)

Chat calls to an OpenAI-compatible address on the owner's own network (the home lab: a loopback, private or Tailscale
address, or a local name such as `.local`) are sent with `"stream": true` and `"stream_options": {"include_usage":
true}`, and the chunks are assembled back into the one reply the rest of Dom reads (content, reasoning from
`reasoning_content` or vLLM's newer `reasoning`, tool calls joined by index, finish reason, and usage with its cached
tokens). Hosted providers on the same generic adapter (Groq, Mistral, Together, Fireworks, Gemini's compatible endpoint)
and every named service take a plain response with the 90 s limit, as before. A non-streamed call can't tell a stalled
server from a slow answer, so a streamed call has three deadlines, and a missed one raises a timeout that fails over to
the next provider like any other:

| Deadline | Limit |
| --- | --- |
| First token | `15 s + 1.5 ms` per estimated prompt token, kept between 20 s and 60 s (about 1.5 ms per uncached token was measured; a fully cold 30k-token prompt needs about 60 s). A role-only opening chunk, sent before the server has read the prompt, doesn't count: the clock stops at the first content, reasoning or tool-call delta |
| Between events | 20 s once tokens flow, counted from the last data event: SSE comments (`: keep-alive`) and blank lines don't renew it |
| Overall | the call's own limit, 90 s for a chat turn |

Some local tool parsers buffer an entire object argument before sending it. A long plugin page can take more than
20 seconds to generate. For local streamed chat with a recognized Qwen model, Dom asks for `draft_plugin.page` as JSON text so the parser
can send it incrementally. Dom restores the object after the reply finishes and runs the usual page and capability
checks. Hosted calls, including fallback calls, keep the nested object schema. On a local chat route, set
`stream_draft_page = true` to opt in for an opaque model alias (such as `default`) or `false` to opt out for a
Qwen-named model. Hosted and non-chat routes ignore it. The deadlines above still apply.

With just one local chat provider, Dom can retry once without streaming if the initial request offers tools
and stalls between events. Dom discards the partial response and gives the retry only the time remaining
on the original call. This recovery skips requests with attachments, previous tool calls or tool results,
and requests limited to a single attempt. If the interrupted stream never reported token usage, the usage
record for the retry alone can understate the work the server did.

A server that ignores `stream` and answers with a plain body is read whole under the overall limit once its headers
arrive, and so is an error status (retries and failover are unchanged). A stream that ends before a finish reason,
carries an error event or has a malformed event fails over too, instead of Dom guessing at a half reply; if it had
already sent its usage chunk, that usage is still recorded. The turn log keeps each call's time to its first token
(`first_byte_ms`) and, for a call that went silent, which deadline fired (`deadline`: `first_byte`, `between_chunks` or
`overall`), so the first-token formula, calibrated on one machine, can be retuned from real turns. A turn cancelled by a
newer message also records who sent it (`Superseded by owner`, `person` or `bot` in its steps).

An Anthropic reply that thinks keeps its signed thinking blocks in the assistant message (`anthropic_content`), and the
next request of a tool loop sends them back unchanged and in place. They are sent only to the model that wrote them;
every other adapter drops the key from the history it sends.

## Anthropic prompt caching and cost

Anthropic caches a prompt only up to a `cache_control` breakpoint, and a request may carry four. Dom places them where
the prompt stops changing, so each call of a turn, and the next turn, pays the cached rate for what came before:

1. the last system block, which caches the tool definitions and the system text before it;
2. the end of the chat's notes (they hold steady between refreshes);
3. the end of the last message in the chat window (the window only grows between trims, and it is cut into one block
   per message, so the next turn finds this turn's end of window as a block boundary of its own, within Anthropic's 20-block lookback);
4. on a tool-loop continuation, the last block of the request, so each step finds the step before it.

The closing tag of the window, recent life, the persona lines and the turn note change every turn and stay uncached.
Where the notes and the window end is decided in `dom/prompt.py` from the parts it joins (the window's per-message
offsets come from `render_chat_window` in the store), and travels on the user message as the private `cache_plan` key.
Only the Anthropic adapter reads it, and it splits the text into blocks that join back into the same prompt; every other
adapter drops the key, so their requests are unchanged. A breakpoint is left off a prefix too short for the model to
cache (`min_cache_tokens`: 512 to 4,096 tokens by model) and the request never holds more than four.

**Where the window cache misses.** Anthropic looks back at most 20 content blocks from a breakpoint for an earlier cache
write to reuse, and Dom's window is one block per message. A turn therefore finds the previous turn's end of window only
when fewer than about 19 new messages have arrived since (the new ones, plus the closing tag and the blocks around it,
must fit inside that lookback). In a chat where more than about 19 messages arrive between Dom's turns, the window
misses: the system, tools and notes still hit their own breakpoints, but the whole window is written again at the
cache-write rate (1.25 times the input rate for the 5-minute cache) instead of read at the cache-read rate. A busy group
can do this on many turns; the design stays as it is until the share of such turns on a real instance is measured
(compare `cached_tokens` with `input_tokens` of each chat turn on the Dev instance against the number of messages since
the previous turn).

**Resets Dom cannot avoid.** Anthropic keeps the cache per prefix of tools, system and messages, and these change that
prefix whatever Dom does with the breakpoints, so the call after them starts cold:

- a change of `tool_choice`: the withheld-tools final retry after the step limit sends `tool_choice: none`, which
  invalidates the cached tool and message prefix, and the next ordinary turn writes it again;
- images appearing or disappearing: a turn that carries a native photo changes the message blocks before the window's
  cached text, and so does the turn after it, in which the photo has dropped out of the window.

Anthropic's reply has no cost, so `dom/usage.py` prices it from the usage block (fresh input, 5-minute cache writes,
cache reads and output) with a table of the Claude models Dom offers, read from Anthropic's pricing on 2026-11-29. The
usage row's input count is the whole prompt (fresh plus cached plus written), as for every other provider. A model that
has no price in the table is stored with a conservative estimate: its tokens at the dearest known rate
(`UNPRICED_INPUT_PER_MILLION`, `UNPRICED_OUTPUT_PER_MILLION`) in `cost_usd`, with `cost_estimated` set to 1 on the usage
row, and logged once per model. The estimate counts toward the daily and monthly caps and the area limits like any other
cost, so a model nobody priced cannot run past them, and the dashboard marks a figure that includes one with a "≈"
(Usage, Spend's totals, its 30-day chart and table, Home's today figure, the (i) on a message's turn, and `/status`'s
"Today" line): add the model's rates to the table and its new calls are priced exactly, with
the flag clear. A price from the table, or a cost the provider reports, has the flag clear. Claude called through
OpenRouter keeps the cost OpenRouter reports. Earlier Anthropic rows, recorded before this table existed, stay at $0.

## Capabilities

`GET /api/models` reports what each provider supports, so the dashboard offers nothing a service can't use:

- `providers[].capabilities`, `roles.<role>.primary.capabilities` and `roles.<role>.fallbacks[].capabilities`
- `provider_presets[].capabilities`

```json
{"effort": "per_model", "efforts": [], "default_effort": null, "listing": true}
```

| Field | Meaning |
| --- | --- |
| `effort` | `per_model`: offer the reasoning effort for a model whose list entry says it reasons, with that entry's levels (`/api/providers/models` returns `reasoning` and `efforts` per model; a server whose list is silent never gets the control). `fixed`: always offer `efforts`. `unsupported`: never offer it (search, embedding, triage, media providers). |
| `efforts` | The levels of a `fixed` service. Empty otherwise. |
| `default_effort` | What the service does when Dom sends no effort. `"none"` means thinking stays off (DeepSeek). |
| `listing` | Whether the service has a model list to fetch. |

A level already saved in config.toml for a server that doesn't advertise reasoning is still sent, and the editor still
shows it so it can be cleared.

## Presets

**Settings → Providers → Add provider → Start from a preset** lists one preset per service the form offers, grouped by
type: chat (OpenRouter, OpenAI, Anthropic, Google Gemini, Groq, DeepSeek, Mistral, Together, Fireworks, Ollama, LM
Studio, llama.cpp, vLLM), media, decisions and web search (SearXNG, DeepSeek web search, Tavily, Firecrawl). A preset
fills the type, service, address and the service's usual key variable. `tests/test_provider_adapters.py` holds the
contract every preset must meet: it saves as offered, picks the right adapter, builds a valid request at every effort it
offers, lists its models the way its service wants, completes a chat, and offers no control it doesn't support.

## A key already in `.env`

A key variable that already holds a value is never pointed at a new host from the dashboard, so a mistake or a hijacked
dashboard can't send an existing key somewhere else. The one exception is a preset's own pairing: `FIRECRAWL_API_KEY`
may be bound to `https://api.firecrawl.dev`, `OPENAI_API_KEY` to `https://api.openai.com`, and so on, because the key
is going to the service that issued it. Add the key in `.env` first, then add the provider from its preset. Any other
pairing of a variable that holds a key stays a hand edit of `config.toml`.
