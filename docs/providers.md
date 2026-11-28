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

Anthropic's reply has no cost, so `dom/usage.py` prices it from the usage block (fresh input, 5-minute cache writes,
cache reads and output) with a table of the Claude models Dom offers, read from Anthropic's pricing on 2026-11-29. The
usage row's input count is the whole prompt (fresh plus cached plus written), as for every other provider. A model that
has no price in the table is stored with no cost (not $0), logged once, and counted toward the daily and monthly caps and
the area limits at the dearest known rate (`UNPRICED_INPUT_PER_MILLION`, `UNPRICED_OUTPUT_PER_MILLION`); add its rates to
the table and its new calls are priced exactly. Claude called through OpenRouter keeps the cost OpenRouter reports.
Earlier Anthropic rows, recorded before this table existed, stay at $0.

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
