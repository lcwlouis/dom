"""Provider adapters: what each chat service takes, says and returns.

A saved provider is one of a few wire protocols. The adapter owns everything that differs between them, so no other
module branches on a host name:

- how a chat request is built (URL, headers, body, reasoning parameters) and how its reply becomes an OpenAI-style
  assistant message;
- how one entry of the service's `/models` list is read (does the model reason, at which levels, what input it takes);
- which controls the service supports at all (`Capabilities`), which the dashboard offers and nothing else.

`adapter_for(base_url)` picks the adapter from the address, as the request path always has. A service Dom has no
adapter for is a generic OpenAI-compatible server: it gets the plain request and no reasoning control, because such
a server does not say whether its model reasons.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any, Literal

import httpx

from dom import anthropic_api
from dom.config import (
    DEEPSEEK_EFFORT_ERROR, DEEPSEEK_EFFORTS, EFFORT_PATTERN, TruncatedToolCallsError, deepseek_chat_host,
)

# Offered when a model reasons but its provider names no levels.
DEFAULT_EFFORTS = ("low", "medium", "high")
# Every level a provider is known to take, in order from none to most. A provider lists each model's own subset.
KNOWN_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
_INPUT_NAMES = ("text", "image", "audio", "video")
# Message keys only one adapter understands. Every other adapter drops them from the history it sends.
PRIVATE_MESSAGE_KEYS = (anthropic_api.CONTENT_KEY, anthropic_api.CACHE_PLAN_KEY)
# Provider-specific reasoning fields that may appear on assistant messages in the conversation history.
REASONING_MESSAGE_KEYS = ("reasoning_content", "reasoning", "reasoning_details")
# OpenAI-compatible finish reasons that indicate output was cut off before completion.
TRUNCATED_FINISH_REASONS = frozenset(("length", "content_filter", "max_tokens"))


def _is_truncated_finish_reason(reason: object) -> bool:
    return isinstance(reason, str) and reason.strip().lower() in TRUNCATED_FINISH_REASONS


def openrouter_host(host: str) -> bool:
    host = host.rstrip(".")
    return host == "openrouter.ai" or host.endswith(".openrouter.ai")


def openai_host(host: str | None) -> bool:
    return bool(host) and host.rstrip(".").lower() == "api.openai.com"


@dataclass(frozen=True)
class ListedModel:
    id: str
    name: str
    reasoning: bool | None  # None: the provider doesn't say
    efforts: tuple[str, ...]
    default_effort: str | None = None  # what the provider uses when Dom sends no effort; "none" when it doesn't reason by default
    input: tuple[str, ...] | None = None  # input types the provider lists (text, image, audio, video); None: it doesn't say
    # Thinking can't be turned off (OpenRouter's `reasoning.mandatory`, Anthropic's `thinking.types`), so "none" would
    # be refused. None: unknown (the list doesn't say, or was cached before Dom read it), which an auto route treats as
    # mandatory until the list says otherwise.
    mandatory: bool | None = None


class WithheldTools(list):
    """The tool definitions of a request that must not call any. A provider whose signed thinking is bound to the
    request prefix (Anthropic) still gets them, with calling forbidden, and so does a home server, which keeps the
    prompt it read last (dom.llm.ChatClient). Every other provider gets none. dom.acp drops them from its prompt too."""


@dataclass(frozen=True)
class WireRequest:
    url: str
    headers: dict[str, str]
    body: dict[str, Any]


@dataclass(frozen=True)
class Capabilities:
    """The controls a service supports, as the dashboard and `/api/models` show them.

    `effort` is how the reasoning-effort control works: `per_model` (offer it for a model whose list entry says it
    reasons, with that entry's levels; a server whose list says nothing about reasoning never gets it, though a level
    already in config.toml is still sent), `fixed` (the service always takes `efforts`) or `unsupported` (never
    offered). `default_effort` is what the service does when no effort is sent: "none" means thinking stays off.
    `listing` says whether the service has a model list to fetch."""

    effort: Literal["per_model", "fixed", "unsupported"]
    efforts: tuple[str, ...] = ()
    default_effort: str | None = None
    listing: bool = True


def effort_name(value: object) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(EFFORT_PATTERN, value) else None


def sorted_efforts(names) -> tuple[str, ...]:
    rank = {name: index for index, name in enumerate(KNOWN_EFFORTS)}
    unique = dict.fromkeys(name for item in names if (name := effort_name(item)))
    return tuple(sorted(unique, key=lambda name: rank.get(name, len(rank))))


def map_level(level: str, efforts, off_supported: bool) -> str | None:
    """A turn's abstract level (dom.effort: off, light or deep) as one of the model's own levels. Light is its lowest
    level above off; deep is "high" when that is above light, else its highest; off is "none" only when the model can
    turn thinking off, and light otherwise. None means send nothing: a model with no level above off that can't turn
    thinking off."""
    above = tuple(name for name in sorted_efforts(efforts) if name != "none")
    if level == "off" and off_supported:
        return "none"
    if not above:
        return "none" if off_supported else None
    if level == "deep":
        return "high" if "high" in above and above[0] != "high" else above[-1]
    return above[0]


def _input_types(entry: dict) -> tuple[str, ...] | None:
    """The input types OpenRouter lists as `architecture.input_modalities`."""
    architecture = entry.get("architecture")
    listed = architecture.get("input_modalities") if isinstance(architecture, dict) else None
    if isinstance(listed, list):
        return tuple(name for name in _INPUT_NAMES if name in listed)
    return None


class Adapter:
    """A generic OpenAI-compatible server: `/chat/completions` with an Authorization header, and a `/models` list of IDs."""

    name = "openai"
    kind = "openai"  # the saved-provider kind (dom.config.ProviderKind) a chat provider at this address is
    capabilities = Capabilities("per_model")
    streams = False  # whether this adapter can send a chat call as an event stream (`streamed`, `assemble`, `carries_tokens`)

    # --- chat ---------------------------------------------------------------------------------------------------
    def request(
        self, base_url: str, model: str, effort: str | None, wire: list[dict], tools: list[dict], api_key: str | None,
        max_tokens: int | None,
    ) -> WireRequest:
        body: dict[str, Any] = {"model": model, "messages": self.messages(wire)}
        if tools and not isinstance(tools, WithheldTools):
            body["tools"] = tools
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        self.reasoning(body, effort)
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        return WireRequest(f"{base_url.rstrip('/')}/chat/completions", headers, body)

    _DROP_MESSAGE_KEYS: frozenset[str] = frozenset((*PRIVATE_MESSAGE_KEYS, "reasoning_details"))

    def messages(self, wire: list[dict]) -> list[dict]:
        drop = self._DROP_MESSAGE_KEYS
        out: list[dict] = []
        for message in wire:
            # OpenRouter attaches `reasoning` alongside `reasoning_details`; drop both when forwarding to non-OpenRouter adapters.
            extra = ("reasoning",) if "reasoning_details" in drop and "reasoning_details" in message else ()
            if any(key in message for key in drop) or extra:
                out.append({key: value for key, value in message.items() if key not in drop and key not in extra})
            else:
                out.append(message)
        return out

    def reasoning(self, body: dict[str, Any], effort: str | None) -> None:
        if effort is not None:
            body["reasoning_effort"] = effort

    def turn_effort(self, level: str, listed: ListedModel | None, model_id: str) -> str | None:
        """The wire effort for a turn's abstract level on this model (a route set to auto), or None to send none.
        `listed` is the model's cached list entry or measured probe (dom.model_lists.lookup). A model nothing says
        reasons gets nothing, so its server keeps its own default and never refuses a level it doesn't know; one that
        reasons at levels nobody listed gets DEFAULT_EFFORTS and never "none"."""
        if listed is not None and listed.reasoning is not None:
            reasoning, efforts = listed.reasoning, listed.efforts
        else:
            reasoning, efforts = self.model_reasoning(model_id)
        if not reasoning:
            return None
        return map_level(level, efforts or DEFAULT_EFFORTS, self.can_turn_off(listed, model_id, efforts))

    def knows(self, listed: ListedModel | None, model_id: str) -> bool:
        """Whether the list, a probe or the adapter's own table says if this model reasons (adaptive effort §2.3)."""
        return (listed is not None and listed.reasoning is not None) or self.model_reasoning(model_id)[0] is not None

    def can_turn_off(self, listed: ListedModel | None, model_id: str, efforts: tuple[str, ...]) -> bool:
        """Whether this model takes "none": a generic server only when it was listed or measured."""
        return "none" in efforts

    def parse(self, payload: dict[str, Any], model: str) -> dict[str, Any]:
        choice = payload["choices"][0]
        message = choice["message"]
        finish_reason = choice.get("finish_reason")
        if isinstance(message, dict) and message.get("tool_calls") and _is_truncated_finish_reason(finish_reason):
            raise TruncatedToolCallsError(f"truncated tool call response (finish_reason={finish_reason})")
        return message

    def probe_reply(self, payload: dict[str, Any], model: str) -> dict[str, Any]:
        """What a health probe accepts as an answer; `parse` already refuses a payload without a message."""
        return self.parse(payload, model)

    def streamed(self, request: WireRequest) -> WireRequest:
        """The same request, asking for an event stream. Only an adapter with `streams` is sent one."""
        raise NotImplementedError(self.name)

    def assemble(self, events: list[dict[str, Any]]) -> dict[str, Any]:
        """The events of a stream, as the response body `parse` reads. Raises ValueError for a stream that is not a
        complete answer (an error event, a reply that never finished, a part the server sent out of shape)."""
        raise NotImplementedError(self.name)

    def carries_tokens(self, event: Any) -> bool:
        """Whether a stream event carries part of the reply (content, reasoning or a tool call), unlike the role-only
        chunk a server may send long before it has read the prompt."""
        raise NotImplementedError(self.name)

    def finishes_reply(self, event: Any) -> bool:
        """True once a server has explicitly closed the reply, before a possible usage trailer."""
        return False

    # --- model list ---------------------------------------------------------------------------------------------
    list_path = "/models"

    def list_headers(self, key: str | None) -> dict[str, str]:
        return {"Authorization": f"Bearer {key}"} if key else {}

    def listed(self, entry: dict, model_id: str, name: str) -> ListedModel:
        """One `/models` entry. OpenRouter says whether a model reasons (`supported_parameters`) and at which levels
        (`reasoning`); a server that says neither leaves `reasoning` unknown, with no levels to offer."""
        params = entry.get("supported_parameters")
        reasoning = bool({"reasoning", "reasoning_effort", "include_reasoning"} & set(params)) if isinstance(params, list) else None
        efforts, default = self._levels(entry, reasoning)
        if reasoning is None:
            reasoning, efforts = self.model_reasoning(model_id)
        details = entry.get("reasoning")
        mandatory = details.get("mandatory") if isinstance(details, dict) else None
        return ListedModel(model_id, name, reasoning, efforts, default, _input_types(entry),
                           mandatory if isinstance(mandatory, bool) else None)

    def serves(self, model_id: str) -> bool:
        """Whether Dom's chat endpoint can talk to a listed model; one it can't is left out of the list."""
        return True

    def model_reasoning(self, model_id: str) -> tuple[bool | None, tuple[str, ...]]:
        """What the adapter knows about a model whose list entry says nothing."""
        return None, ()

    @staticmethod
    def _levels(entry: dict, reasoning: bool | None) -> tuple[tuple[str, ...], str | None]:
        """OpenRouter's `reasoning` object: {"supported_efforts": [...], "default_effort": "high", "default_enabled": true}."""
        details = entry.get("reasoning")
        details = details if isinstance(details, dict) else {}
        listed = details.get("supported_efforts")
        names = sorted_efforts(listed) if isinstance(listed, list) else ()
        default = "none" if details.get("default_enabled") is False else effort_name(details.get("default_effort"))
        if names:
            return names, default
        return (DEFAULT_EFFORTS if reasoning else ()), default


def _reasoning_text(delta: dict[str, Any]) -> str:
    """A delta's reasoning: `reasoning_content` (llama.cpp, older vLLM) or `reasoning` (newer vLLM)."""
    for key in ("reasoning_content", "reasoning"):
        if isinstance(delta.get(key), str) and delta[key]:
            return delta[key]
    return ""


class Generic(Adapter):
    """Any other OpenAI-compatible server. Dom streams its chat calls only when it is on the owner's own network (the
    home lab: llama.cpp, vLLM, MLX), so a stall shows as silence long before the overall timeout; a hosted one, and
    every other adapter, takes one plain response."""

    streams = True

    def streamed(self, request: WireRequest) -> WireRequest:
        body = {**request.body, "stream": True, "stream_options": {"include_usage": True}}
        return replace(request, body=body)

    def carries_tokens(self, event: Any) -> bool:
        for choice in event.get("choices") or () if isinstance(event, dict) else ():
            delta = choice.get("delta") if isinstance(choice, dict) and choice.get("index", 0) == 0 else None
            if isinstance(delta, dict) and (delta.get("content") or _reasoning_text(delta) or delta.get("tool_calls")):
                return True
        return False

    def finishes_reply(self, event: Any) -> bool:
        choices = event.get("choices") if isinstance(event, dict) else None
        return isinstance(choices, list) and any(
            isinstance(choice, dict) and choice.get("index", 0) == 0
            and isinstance(choice.get("finish_reason"), str) and choice["finish_reason"]
            for choice in choices
        )

    def assemble(self, events: list[dict[str, Any]]) -> dict[str, Any]:
        """Chat completion chunks to one completion: content and reasoning joined in order, tool-call deltas joined by
        index (id and name arrive once, arguments in pieces), the finish reason, and the usage chunk."""
        content: list[str] = []
        reasoning: list[str] = []
        calls: dict[int, dict[str, Any]] = {}
        finish: str | None = None
        usage: dict[str, Any] | None = None
        for event in events:
            if not isinstance(event, dict):
                raise ValueError("stream event is not an object")
            if event.get("error"):
                raise ValueError("stream carried an error event")
            if isinstance(event.get("usage"), dict):
                usage = event["usage"]
            choices = event.get("choices")
            if choices is None:
                choices = []  # a usage chunk may leave it out, or send it empty
            if not isinstance(choices, list):
                raise ValueError("stream choices is not a list")
            for choice in choices:
                if not isinstance(choice, dict):
                    raise ValueError("stream choice is not an object")
                if choice.get("index", 0) != 0:
                    continue
                delta = choice.get("delta") or {}
                if not isinstance(delta, dict):
                    raise ValueError("stream delta is not an object")
                if isinstance(delta.get("content"), str):
                    content.append(delta["content"])
                if text := _reasoning_text(delta):
                    reasoning.append(text)
                parts = delta.get("tool_calls") or []
                if not isinstance(parts, list):
                    raise ValueError("stream tool calls are not a list")
                for part in parts:
                    index = part["index"] if isinstance(part, dict) and isinstance(part.get("index"), int) else None
                    if index is None:
                        raise ValueError("stream tool call has no index")
                    call = calls.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                    function = part.get("function") or {}
                    if not isinstance(function, dict):
                        raise ValueError("stream tool call function is not an object")
                    if isinstance(part.get("id"), str) and part["id"]:  # later deltas may repeat it empty
                        call["id"] = part["id"]
                    if isinstance(function.get("name"), str):
                        call["function"]["name"] += function["name"]
                    if isinstance(function.get("arguments"), str):
                        call["function"]["arguments"] += function["arguments"]
                if choice.get("finish_reason"):
                    finish = choice["finish_reason"]
        if finish is None:
            raise ValueError("stream ended before the reply finished")
        if calls and _is_truncated_finish_reason(finish):
            raise TruncatedToolCallsError(f"truncated tool call stream (finish_reason={finish})")
        message: dict[str, Any] = {"role": "assistant", "content": "".join(content) if content or not calls else None}
        if reasoning:
            message["reasoning_content"] = "".join(reasoning)
        if calls:
            message["tool_calls"] = [calls[index] for index in sorted(calls)]
        payload: dict[str, Any] = {"choices": [{"index": 0, "message": message, "finish_reason": finish}]}
        if usage is not None:
            payload["usage"] = usage
        return payload


class OpenAI(Adapter):
    """api.openai.com. Its list names no capabilities, but its reasoning families (o-series, gpt-5 and later) take a
    reasoning effort and `max_completion_tokens`, while its other models refuse `reasoning_effort`."""

    name = "openai"
    capabilities = Capabilities("per_model")
    _REASONING = re.compile(r"^(?:o\d|gpt-(?:[5-9]|\d{2,}))", re.IGNORECASE)
    # OpenAI documents these as Responses API models (the -pro line, Codex, deep research, computer use): they answer
    # /chat/completions with an error, so offering them or their reasoning efforts would only fail at the first call.
    _RESPONSES_ONLY = re.compile(r"-pro(?:-|$)|codex|deep-research|computer-use")
    _DROP_MESSAGE_KEYS = frozenset((*PRIVATE_MESSAGE_KEYS, *REASONING_MESSAGE_KEYS))

    def request(
        self, base_url: str, model: str, effort: str | None, wire: list[dict], tools: list[dict], api_key: str | None,
        max_tokens: int | None,
    ) -> WireRequest:
        wire_request = super().request(base_url, model, effort, wire, tools, api_key, max_tokens)
        if max_tokens is not None and self._REASONING.match(model.strip()):
            wire_request.body.pop("max_tokens", None)
            wire_request.body["max_completion_tokens"] = max_tokens
        return wire_request

    def serves(self, model_id: str) -> bool:
        return not self._RESPONSES_ONLY.search(model_id)

    def model_reasoning(self, model_id: str) -> tuple[bool | None, tuple[str, ...]]:
        return (True, DEFAULT_EFFORTS) if self._REASONING.match(model_id.strip()) else (None, ())


class OpenRouter(Adapter):
    name = kind = "openrouter"
    capabilities = Capabilities("per_model")
    _DROP_MESSAGE_KEYS = frozenset((*PRIVATE_MESSAGE_KEYS, "reasoning_content"))

    def request(self, base_url, model, effort, wire, tools, api_key, max_tokens) -> WireRequest:
        request = super().request(base_url, model, effort, wire, tools, api_key, max_tokens)
        request.body["provider"] = {"zdr": True}
        return request

    def reasoning(self, body: dict[str, Any], effort: str | None) -> None:
        if effort is not None:
            body["reasoning"] = {"effort": effort}

    def can_turn_off(self, listed: ListedModel | None, model_id: str, efforts: tuple[str, ...]) -> bool:
        """OpenRouter takes "none" for a listed reasoning model whose entry lists it as a supported effort and says
        thinking isn't mandatory."""
        return (listed is not None and listed.reasoning is True and listed.mandatory is False
                and "none" in listed.efforts)


class DeepSeek(Adapter):
    """api.deepseek.com: thinking stays off unless a route asks for one of its levels (api-docs.deepseek.com/guides/thinking_mode)."""

    name = "deepseek"
    capabilities = Capabilities("fixed", DEEPSEEK_EFFORTS, default_effort="none")
    _DROP_MESSAGE_KEYS = frozenset((*PRIVATE_MESSAGE_KEYS, "reasoning", "reasoning_details"))

    def turn_effort(self, level: str, listed: ListedModel | None, model_id: str) -> str | None:
        return map_level(level, DEEPSEEK_EFFORTS, True)

    def knows(self, listed: ListedModel | None, model_id: str) -> bool:
        return True

    def reasoning(self, body: dict[str, Any], effort: str | None) -> None:
        if effort is None or effort == "none":
            body["thinking"] = {"type": "disabled"}
        elif effort in DEEPSEEK_EFFORTS:
            body["thinking"] = {"type": "enabled"}
            body["reasoning_effort"] = effort
            body["messages"] = self._with_reasoning_slots(body["messages"])
        else:
            raise ValueError(DEEPSEEK_EFFORT_ERROR)

    @staticmethod
    def _with_reasoning_slots(messages: list[dict]) -> list[dict]:
        """DeepSeek's thinking mode answers 400 when an assistant tool call in the history has no `reasoning_content`
        (verified live 2026-11-24). DeepSeek's own replies keep theirs, since the agent appends them verbatim; a step
        made by another model (a fallback or an escalation mid-turn) gets an empty one, which DeepSeek accepts."""
        return [
            {**message, "reasoning_content": ""}
            if message.get("role") == "assistant" and message.get("tool_calls") and "reasoning_content" not in message
            else message
            for message in messages
        ]


class Anthropic(Adapter):
    """The native Messages API (dom.anthropic_api holds the message and tool conversion)."""

    name = kind = "anthropic"
    capabilities = Capabilities("per_model")
    list_path = "/models?limit=1000"  # a page holds 20 models unless asked for more

    def request(self, base_url, model, effort, wire, tools, api_key, max_tokens) -> WireRequest:
        body = anthropic_api.build_request(
            model, wire, tools, max_tokens=max_tokens, reasoning_effort=effort, tools_off=isinstance(tools, WithheldTools))
        return WireRequest(f"{base_url.rstrip('/')}/messages", anthropic_api.headers(api_key), body)

    def parse(self, payload: dict[str, Any], model: str) -> dict[str, Any]:
        return anthropic_api.parse_response(payload, model)

    def probe_reply(self, payload: dict[str, Any], model: str) -> dict[str, Any]:
        """A health probe's answer must be a real Messages response: `parse` is lenient (`{}` is an empty reply)."""
        if not isinstance(payload, dict) or payload.get("type") != "message" or not isinstance(payload.get("content"), list):
            raise ValueError("not a Messages response")
        return self.parse(payload, model)

    def list_headers(self, key: str | None) -> dict[str, str]:
        return anthropic_api.headers(key)

    def listed(self, entry: dict, model_id: str, name: str) -> ListedModel:
        """Anthropic's `capabilities`: `image_input`, `effort` (one `{supported}` per level) and `thinking`. A newer
        model takes an effort through `effort`; an older one thinks on a budget that Dom maps from the same names."""
        capabilities = entry.get("capabilities")
        capabilities = capabilities if isinstance(capabilities, dict) else {}
        image = capabilities.get("image_input")
        inputs = None if not isinstance(image, dict) else ("text", "image") if image.get("supported") else ("text",)
        effort, thinking = capabilities.get("effort"), capabilities.get("thinking")
        mandatory = self._mandatory(thinking, model_id)
        if isinstance(effort, dict) and effort.get("supported"):
            levels = sorted_efforts([
                level for level, detail in effort.items() if isinstance(detail, dict) and detail.get("supported")
            ])
            return ListedModel(model_id, name, True, levels or anthropic_api.ADAPTIVE_EFFORTS, None, inputs, mandatory)
        if isinstance(thinking, dict) and thinking.get("supported"):
            return ListedModel(model_id, name, True, anthropic_api.budget_levels(), None, inputs, mandatory)
        known = isinstance(effort, dict) or isinstance(thinking, dict)
        return ListedModel(model_id, name, False if known else None, (), None, inputs)

    @staticmethod
    def _mandatory(thinking: object, model_id: str) -> bool | None:
        """Whether the model refuses the thinking-off field Dom would send it (anthropic_api.thinking_off), from
        `thinking.types.<type>.supported`, which the Models API sets false exactly when that type is a 400. None when
        the list doesn't say."""
        types = thinking.get("types") if isinstance(thinking, dict) else None
        off = anthropic_api.thinking_off(model_id)
        detail = types.get(off["type"]) if isinstance(types, dict) and off is not None else None
        if off is not None and isinstance(detail, dict) and isinstance(detail.get("supported"), bool):
            return not detail["supported"]
        if isinstance(types, dict) and off is None:
            return True
        return None

    def can_turn_off(self, listed: ListedModel | None, model_id: str, efforts: tuple[str, ...]) -> bool:
        """Every Claude model but those that always think (anthropic_api.MANDATORY_THINKING, or a list entry that says
        it refuses the thinking-off field): "none" turns thinking off (anthropic_api.thinking_off)."""
        return not anthropic_api.mandatory_thinking(model_id) and not (listed is not None and listed.mandatory)

    def model_reasoning(self, model_id: str) -> tuple[bool | None, tuple[str, ...]]:
        return True, (anthropic_api.ADAPTIVE_EFFORTS if anthropic_api.thinking_mode(model_id) == "adaptive"
                      else anthropic_api.budget_levels())


_GENERIC = Generic()
_OPENAI = OpenAI()
_OPENROUTER = OpenRouter()
_DEEPSEEK = DeepSeek()
_ANTHROPIC = Anthropic()
ADAPTERS = (_GENERIC, _OPENAI, _OPENROUTER, _DEEPSEEK, _ANTHROPIC)


def adapter_for(base_url: str) -> Adapter:
    """The adapter for an address, by its host."""
    try:
        host = httpx.URL(base_url).host
    except httpx.InvalidURL:
        return _GENERIC
    if anthropic_api.anthropic_host(host):
        return _ANTHROPIC
    if openrouter_host(host):
        return _OPENROUTER
    if deepseek_chat_host(host):
        return _DEEPSEEK
    if openai_host(host):
        return _OPENAI
    return _GENERIC
