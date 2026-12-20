"""Native Anthropic Messages API adapter (/v1/messages and /v1/models)."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from dom.config import TruncatedToolCallsError

log = logging.getLogger("dom.anthropic")

ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_MAX_TOKENS = 4096
# Thinking spends the same `max_tokens` as the answer, so a thinking request gets more room when the caller names none.
THINKING_MAX_TOKENS = 16000
# The assistant message key that carries a reply's content blocks, thinking blocks and their signatures included.
CONTENT_KEY = "anthropic_content"
THINKING_BLOCKS = ("thinking", "redacted_thinking")
# Models before 4.6 think on a token budget (`thinking: {type: enabled, budget_tokens}`), which Opus 4.7, Sonnet 5.5
# and every later model reject with HTTP 400. Models from 4.6 think adaptively and take `output_config.effort`.
ADAPTIVE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
# The message key that carries where a prompt may be cut into cacheable blocks (`prompt.build_messages` sets it). Only
# this adapter reads it; every other adapter drops it (adapters.PRIVATE_MESSAGE_KEYS), so their requests don't change.
CACHE_PLAN_KEY = "cache_plan"
# Anthropic allows 4 `cache_control` breakpoints a request. The last system block takes one (it caches the tools and the
# system text before it) and a tool-loop continuation takes one on its last block; the rest go to the user message.
MAX_BREAKPOINTS = 4
MAX_PLAN_MARKS = MAX_BREAKPOINTS - 2
# The shortest prefix that is cached, in tokens, by model (platform.claude.com prompt caching, read 2026-11-29). A
# shorter prefix is processed uncached without an error, so a breakpoint there does nothing. A model not listed gets the
# strictest minimum. Newer models are 512, the 4.x Sonnets and Opus 4.8 are 1,024.
_MIN_CACHE_TOKENS = {
    **dict.fromkeys((
        "claude-fable-5-2", "claude-mythos-5-2", "claude-fable-5-1", "claude-mythos-5-1", "claude-fable-5", "claude-mythos-5",
        "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-haiku-5-5",
    ), 512),
    **dict.fromkeys((
        "claude-opus-4-8", "claude-sonnet-5", "claude-sonnet-4-6", "claude-sonnet-4-5", "claude-opus-4-1", "claude-opus-4",
        "claude-sonnet-4",
    ), 1024),
    **dict.fromkeys(("claude-opus-4-7", "claude-mythos-preview"), 2048),
    **dict.fromkeys(("claude-opus-4-6", "claude-opus-4-5", "claude-haiku-4-5"), 4096),
}
STRICTEST_MIN_CACHE_TOKENS = 4096
# Plain text runs about 4 characters to a token. A breakpoint is left off a prefix estimated under the minimum; dense
# text (CJK) holds more tokens than that, so the estimate only ever errs toward skipping a marker that would have worked.
CHARS_PER_TOKEN_ESTIMATE = 4
# Models that always think: they refuse `thinking: {type: disabled}` at every effort, so a turn at off runs at their
# lowest level. Every Fable and Mythos model, and Opus 5.5 (platform.claude.com, checked 2026-12-09).
MANDATORY_THINKING = re.compile(r"claude-(?:fable|mythos)-|claude-opus-5-5$")
# Models that refuse `disabled` but turn thinking off with `{type: between_tools}` (no other field, effort high or below).
BETWEEN_TOOLS_OFF = frozenset(("claude-sonnet-5-5",))
THINKING_BUDGETS = {
    "minimal": 1024,
    "low": 2048,
    "medium": 6144,
    "high": 12288,
    "xhigh": 16384,
    "max": 24576,
}


def canonical_model(model: str) -> str:
    """A model ID without its snapshot date or `-latest` alias, which share the base model's price and cache minimum."""
    return re.sub(r"-(?:latest|\d{8})$", "", model.strip().lower())


def anthropic_host(host: str | None) -> bool:
    if not host:
        return False
    clean = host.rstrip(".").lower()
    return clean == "api.anthropic.com" or clean.endswith(".anthropic.com")


def headers(api_key: str | None) -> dict[str, str]:
    out = {"anthropic-version": ANTHROPIC_VERSION}
    if api_key:
        out["x-api-key"] = api_key
    return out


def _image_block(url: str) -> dict[str, Any] | None:
    if url.startswith("data:"):
        head, _, data = url.partition(",")
        media_type = head[5:].partition(";")[0].strip().lower()
        if media_type and data:
            return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}
        return None
    if url.startswith(("https://", "http://")):
        return {"type": "image", "source": {"type": "url", "url": url}}
    return None


def _cut_text(text: str, plan: dict[str, Any], marks: list[int]) -> list[dict[str, Any]]:
    """`text` as text blocks cut where the plan says. The blocks join back into `text` exactly, so the model reads the
    same prompt; a block ending at a mark carries a cache breakpoint."""
    ends = sorted({end for end in (*plan["cuts"], *marks) if 0 < end < len(text)} | {len(text)})
    blocks: list[dict[str, Any]] = []
    start = 0
    for end in ends:
        block: dict[str, Any] = {"type": "text", "text": text[start:end]}
        if end in marks:
            block["cache_control"] = {"type": "ephemeral"}
        blocks.append(block)
        start = end
    return blocks


def _user_blocks(content: Any, plan: dict[str, Any] | None = None, marks: tuple[int, ...] | list[int] = ()) -> list[dict[str, Any]]:
    """Content blocks for a user message. `plan` (see `_cache_plan`) cuts its first text, which is the prompt the
    context was built into, into the cacheable blocks it names."""
    if isinstance(content, str):
        if not content:
            return []
        return _cut_text(content, plan, marks) if plan else [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return []
    blocks: list[dict[str, Any]] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text" and isinstance(part.get("text"), str):
            if plan and not blocks and part["text"]:  # the prompt's own text leads; media follows it
                blocks.extend(_cut_text(part["text"], plan, marks))
            else:
                blocks.append({"type": "text", "text": part["text"]})
        elif kind == "image_url":
            img = part.get("image_url")
            url = img.get("url") if isinstance(img, dict) else None
            if isinstance(url, str) and (block := _image_block(url)) is not None:
                blocks.append(block)
    return blocks


def thinking_mode(model: str) -> str:
    """`adaptive` for Claude 4.6 and later, and for a name that carries no version (an alias); `budget` before 4.6.
    The versions are the short numbers in the ID: claude-sonnet-5-5, claude-opus-4-6, claude-3-7-sonnet-latest."""
    numbers = [int(part) for part in model.lower().split("-")[1:] if part.isdigit() and len(part) <= 2]
    if not numbers:
        return "adaptive"
    return "adaptive" if (numbers[0], numbers[1] if len(numbers) > 1 else 0) >= (4, 6) else "budget"


def mandatory_thinking(model: str) -> bool:
    return MANDATORY_THINKING.match(canonical_model(model)) is not None


def thinking_off(model: str) -> dict[str, str] | None:
    """The `thinking` field that turns thinking off on an adaptive model, or None for one that can't turn it off."""
    if mandatory_thinking(model):
        return None
    return {"type": "between_tools" if canonical_model(model) in BETWEEN_TOOLS_OFF else "disabled"}


def budget_levels() -> tuple[str, ...]:
    return tuple(level for level in THINKING_BUDGETS if level not in ("xhigh", "max"))


def _kept_content(message: dict[str, Any], model: str) -> list[dict[str, Any]] | None:
    """The reply's own content blocks, when this message is one of this model's replies carrying thinking blocks.
    Anthropic wants thinking blocks back unchanged, in place, with the tool calls they preceded; the signature binds
    them to the model that wrote them. A message whose tool calls no longer match its stored blocks was edited, so it
    is rebuilt without the thinking."""
    kept = message.get(CONTENT_KEY)
    if not isinstance(kept, dict) or kept.get("model") != model or not isinstance(kept.get("blocks"), list):
        return None
    blocks = [block for block in kept["blocks"] if isinstance(block, dict)]
    stored = {block.get("id") for block in blocks if block.get("type") == "tool_use"}
    called = {str(tc.get("id")) for tc in message.get("tool_calls") or () if isinstance(tc, dict)}
    return blocks if stored == called and any(block.get("type") in THINKING_BLOCKS for block in blocks) else None


def _assistant_blocks(message: dict[str, Any], model: str = "") -> list[dict[str, Any]]:
    if (kept := _kept_content(message, model)) is not None:
        return kept
    blocks: list[dict[str, Any]] = []
    content = message.get("content")
    if isinstance(content, str) and content:
        blocks.append({"type": "text", "text": content})
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                blocks.append({"type": "text", "text": part["text"]})
    for tc in message.get("tool_calls") or ():
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        name = fn.get("name")
        if not isinstance(name, str) or not name:
            continue
        raw_args = fn.get("arguments")
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args) if raw_args.strip() else {}
            except ValueError:
                parsed = {}
        elif isinstance(raw_args, dict):
            parsed = raw_args
        else:
            parsed = {}
        if not isinstance(parsed, dict):
            parsed = {"value": parsed}
        blocks.append({
            "type": "tool_use",
            "id": str(tc.get("id") or f"call_{len(blocks)}"),
            "name": name,
            "input": parsed,
        })
    return blocks


def _convert_tools(tools: list[dict]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if tool.get("type") == "function" else tool
        if not isinstance(fn, dict) or not isinstance(fn.get("name"), str):
            continue
        entry: dict[str, Any] = {
            "name": fn["name"],
            "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
        }
        if isinstance(fn.get("description"), str) and fn["description"]:
            entry["description"] = fn["description"]
        converted.append(entry)
    return converted


def min_cache_tokens(model: str) -> int:
    return _MIN_CACHE_TOKENS.get(canonical_model(model), STRICTEST_MIN_CACHE_TOKENS)


def _cache_plan(message: dict[str, Any], before_chars: int, model: str) -> tuple[dict[str, Any] | None, list[int]]:
    """The cache plan a message carries and the offsets in its text that may take a breakpoint: the plan's marks that
    follow enough prompt (`before_chars` of tools and system text, then the text up to the mark) to reach the model's
    cacheable minimum, and no more than the request has breakpoints for (the last ones: they cover the most)."""
    plan = message.get(CACHE_PLAN_KEY)
    if not isinstance(plan, dict):
        return None, []
    cuts, wanted = plan.get("cuts"), plan.get("marks")
    if not isinstance(cuts, list) or not isinstance(wanted, list):
        return None, []
    floor = min_cache_tokens(model) * CHARS_PER_TOKEN_ESTIMATE
    marks = [end for end in wanted if type(end) is int and end > 0 and before_chars + end >= floor][-MAX_PLAN_MARKS:]
    return ({"cuts": [end for end in cuts if type(end) is int]}, marks) if marks else (None, [])


def _thinking_continues(out_messages: list[dict[str, Any]]) -> bool:
    """Whether thinking may stay on for a request whose history ends in a tool loop. With a thinking budget on, every
    assistant step of the current loop that called a tool must start with its thinking block, or the API answers 400.
    A step another model wrote has none, so thinking is left off for the rest of that loop."""
    start = 0
    for index, message in enumerate(out_messages):
        # The agent's "answer now" note merges into the turn that holds the tool results, so a turn with a result is part of the loop.
        if message["role"] == "user" and not any(block.get("type") == "tool_result" for block in message["content"]):
            start = index
    for message in out_messages[start:]:
        if message["role"] == "assistant":
            blocks = message["content"]
            if any(block.get("type") == "tool_use" for block in blocks) and blocks[0].get("type") not in THINKING_BLOCKS:
                return False
    return True


def build_request(
    model: str,
    wire_messages: list[dict],
    tools: list[dict],
    *,
    max_tokens: int | None = None,
    reasoning_effort: str | None = None,
    tools_off: bool = False,
) -> dict[str, Any]:
    """Convert OpenAI-style messages and tools into an Anthropic `/v1/messages` request body. `tools_off` keeps the tool
    definitions, which the signed thinking blocks of the history are bound to, and sets `tool_choice` to none.

    A reasoning effort turns thinking on: adaptively with `output_config.effort` on Claude 4.6 and later, on a token
    budget before that (see `thinking_mode`). "none" turns it off on an adaptive model, which would otherwise think at
    its default (`thinking_off`: `disabled`, or `between_tools` on Sonnet 5.5), except one that always thinks
    (MANDATORY_THINKING), which is sent no thinking field. Without one the request names no thinking, and the model does what it does by default."""
    system_blocks: list[dict[str, Any]] = []
    out_messages: list[dict[str, Any]] = []
    converted_tools = _convert_tools(tools)
    before_chars = len(json.dumps(converted_tools, ensure_ascii=False)) + sum(
        len(msg["content"]) for msg in wire_messages if msg.get("role") == "system" and isinstance(msg.get("content"), str)
    )

    def append_turn(role: str, blocks: list[dict[str, Any]]) -> None:
        if not blocks:
            return
        if out_messages and out_messages[-1]["role"] == role:
            out_messages[-1]["content"].extend(blocks)
        else:
            out_messages.append({"role": role, "content": list(blocks)})

    for msg in wire_messages:
        role = msg.get("role")
        if role == "system":
            text = msg.get("content")
            if isinstance(text, str) and text:
                system_blocks.append({"type": "text", "text": text})
        elif role == "user":
            plan, marks = _cache_plan(msg, before_chars, model)
            append_turn("user", _user_blocks(msg.get("content"), plan, marks))
        elif role == "assistant":
            append_turn("assistant", _assistant_blocks(msg, model))
        elif role == "tool":
            content = msg.get("content")
            text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
            append_turn("user", [{
                "type": "tool_result",
                "tool_use_id": str(msg.get("tool_call_id") or ""),
                "content": text,
            }])

    if system_blocks:
        system_blocks[-1]["cache_control"] = {"type": "ephemeral"}  # the tools and the system text, which render first
    if out_messages and out_messages[-1]["role"] == "user" and any(
        block.get("type") == "tool_result" for block in out_messages[-1]["content"]
    ):  # a tool-loop continuation: the next one finds this step's prompt cached up to here
        out_messages[-1]["content"][-1]["cache_control"] = {"type": "ephemeral"}

    thinking: dict[str, Any] | None = None
    effort: str | None = None
    budget: int | None = None
    if reasoning_effort == "none" and thinking_mode(model) == "adaptive":
        thinking = thinking_off(model)
    elif reasoning_effort and reasoning_effort != "none":
        if thinking_mode(model) == "adaptive":
            effort = "low" if reasoning_effort == "minimal" else reasoning_effort
            if effort not in ADAPTIVE_EFFORTS:
                raise ValueError(f"This Claude model takes {', '.join(ADAPTIVE_EFFORTS)}, or the provider default.")
            thinking = {"type": "adaptive"}
        else:
            budget = THINKING_BUDGETS.get(reasoning_effort)
            if budget is None:
                raise ValueError(f"This Claude model takes {', '.join(budget_levels())}, or the provider default.")
            if not _thinking_continues(out_messages):
                log.info("thinking left off for %s: the tool loop holds a step without its thinking block", model)
                budget = None
            else:
                thinking = {"type": "enabled", "budget_tokens": budget}
    thinks = thinking is not None and thinking["type"] in ("adaptive", "enabled")
    tokens = max_tokens if max_tokens is not None else THINKING_MAX_TOKENS if thinks else DEFAULT_MAX_TOKENS
    if budget is not None and tokens <= budget:
        tokens = budget + max(1024, tokens)

    body: dict[str, Any] = {
        "model": model,
        "max_tokens": tokens,
        "messages": out_messages or [{"role": "user", "content": [{"type": "text", "text": " "}]}],
    }
    if system_blocks:
        body["system"] = system_blocks
    if converted_tools:
        body["tools"] = converted_tools
        if tools_off:
            body["tool_choice"] = {"type": "none"}
    if thinking is not None:
        body["thinking"] = thinking
    if effort is not None:
        body["output_config"] = {"effort": effort}
    return body


TRUNCATED_STOP_REASONS = frozenset(("max_tokens", "refusal", "model_context_window_exceeded"))


def _is_truncated_stop_reason(reason: object) -> bool:
    return isinstance(reason, str) and reason.strip().lower() in TRUNCATED_STOP_REASONS


def parse_response(payload: dict[str, Any], model: str = "") -> dict[str, Any]:
    """Convert an Anthropic `/v1/messages` response into an OpenAI-style assistant message dict.

    A reply with thinking blocks also keeps all its content blocks under `CONTENT_KEY`, tagged with the model that wrote
    them: the agent appends the reply to the history verbatim, and the next request of a tool loop sends the blocks
    back (`_kept_content`).

    A truncated response (`stop_reason` in `max_tokens`, `refusal`, or `model_context_window_exceeded`) carrying any
    `tool_use` block is rejected with `TruncatedToolCallsError` before tool execution; non-tool responses remain usable."""
    texts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    blocks = [block for block in payload.get("content") or () if isinstance(block, dict)]
    has_tool_use = False
    for block in blocks:
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif kind == "tool_use":
            has_tool_use = True
            if isinstance(block.get("name"), str):
                args = block.get("input")
                tool_calls.append({
                    "id": str(block.get("id") or f"call_{len(tool_calls)}"),
                    "type": "function",
                    "function": {
                        "name": block["name"],
                        "arguments": json.dumps(args if isinstance(args, dict) else {}, ensure_ascii=False),
                    },
                })
    stop_reason = payload.get("stop_reason")
    if has_tool_use and _is_truncated_stop_reason(stop_reason):
        raise TruncatedToolCallsError(f"truncated tool call response (stop_reason={stop_reason})")
    message: dict[str, Any] = {"role": "assistant", "content": "\n".join(texts) if texts else None}
    if tool_calls:
        message["tool_calls"] = tool_calls
    if model and any(block.get("type") in THINKING_BLOCKS for block in blocks):
        message[CONTENT_KEY] = {"model": model, "blocks": blocks}
    return message
