"""Native Anthropic Messages API adapter (/v1/messages and /v1/models)."""

from __future__ import annotations

import json
import logging
from typing import Any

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
THINKING_BUDGETS = {
    "minimal": 1024,
    "low": 2048,
    "medium": 6144,
    "high": 12288,
    "xhigh": 16384,
    "max": 24576,
}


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


def _user_blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if not isinstance(content, list):
        return []
    blocks: list[dict[str, Any]] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text" and isinstance(part.get("text"), str):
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
    budget before that (see `thinking_mode`). Without one the request names no thinking, and the model does what it
    does by default."""
    system_blocks: list[dict[str, Any]] = []
    out_messages: list[dict[str, Any]] = []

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
            append_turn("user", _user_blocks(msg.get("content")))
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
        system_blocks[-1]["cache_control"] = {"type": "ephemeral"}

    thinking: dict[str, Any] | None = None
    effort: str | None = None
    budget: int | None = None
    if reasoning_effort and reasoning_effort != "none":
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
    tokens = max_tokens if max_tokens is not None else THINKING_MAX_TOKENS if thinking else DEFAULT_MAX_TOKENS
    if budget is not None and tokens <= budget:
        tokens = budget + max(1024, tokens)

    body: dict[str, Any] = {
        "model": model,
        "max_tokens": tokens,
        "messages": out_messages or [{"role": "user", "content": [{"type": "text", "text": " "}]}],
    }
    if system_blocks:
        body["system"] = system_blocks
    if converted_tools := _convert_tools(tools):
        body["tools"] = converted_tools
        if tools_off:
            body["tool_choice"] = {"type": "none"}
    if thinking is not None:
        body["thinking"] = thinking
    if effort is not None:
        body["output_config"] = {"effort": effort}
    return body


def parse_response(payload: dict[str, Any], model: str = "") -> dict[str, Any]:
    """Convert an Anthropic `/v1/messages` response into an OpenAI-style assistant message dict.

    A reply with thinking blocks also keeps all its content blocks under `CONTENT_KEY`, tagged with the model that wrote
    them: the agent appends the reply to the history verbatim, and the next request of a tool loop sends the blocks
    back (`_kept_content`)."""
    texts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    blocks = [block for block in payload.get("content") or () if isinstance(block, dict)]
    for block in blocks:
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif kind == "tool_use" and isinstance(block.get("name"), str):
            args = block.get("input")
            tool_calls.append({
                "id": str(block.get("id") or f"call_{len(tool_calls)}"),
                "type": "function",
                "function": {
                    "name": block["name"],
                    "arguments": json.dumps(args if isinstance(args, dict) else {}, ensure_ascii=False),
                },
            })
    message: dict[str, Any] = {"role": "assistant", "content": "\n".join(texts) if texts else None}
    if tool_calls:
        message["tool_calls"] = tool_calls
    if model and any(block.get("type") in THINKING_BLOCKS for block in blocks):
        message[CONTENT_KEY] = {"model": model, "blocks": blocks}
    return message
