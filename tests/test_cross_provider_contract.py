"""Cross-provider chat contracts exercised through `ChatClient`, real adapters, and `run_turn`.

Uses fake `httpx.MockTransport` transports only, identical fictional inputs across distinct supported chat
backends (OpenAI, OpenRouter, DeepSeek, Anthropic Messages, and local OpenAI-compatible SSE streaming), and real
`core_tools()` / reminder persistence to check wire serialization, ID preservation, reasoning isolation, and
side-effect safety on truncated tool calls.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

import httpx
import pytest

from dom import adapters
from dom.actions import Actions, Bubble, requested_actions
from dom.agent import run_turn
from dom.config import ProviderEndpoint
from dom.llm import ChatClient
from dom.tools import REMIND_REQUEST, TurnCtx, core_tools
from tghelpers import OWNER


@dataclass(frozen=True)
class Backend:
    name: str
    base_url: str
    model: str
    api_key_env: str | None
    api_key: str | None
    effort: str | None = None
    streamed: bool = False
    anthropic: bool = False
    reasoning_key: str | None = None  # "reasoning_content" or "reasoning"


BACKENDS = (
    Backend(
        name="openai",
        base_url="https://api.openai.com/v1",
        model="gpt-5.5",
        api_key_env="OPENAI_API_KEY",
        api_key="fictional-openai-key",
        reasoning_key="reasoning_content",
    ),
    Backend(
        name="openrouter",
        base_url="https://openrouter.ai/api/v1",
        model="vendor/chat-test",
        api_key_env="OPENROUTER_API_KEY",
        api_key="fictional-openrouter-key",
        effort="low",
        reasoning_key="reasoning",
    ),
    Backend(
        name="deepseek",
        base_url="https://api.deepseek.com",
        model="deepseek-flash",
        api_key_env="DEEPSEEK_API_KEY",
        api_key="fictional-deepseek-key",
        effort="high",
        reasoning_key="reasoning_content",
    ),
    Backend(
        name="anthropic",
        base_url="https://api.anthropic.com/v1",
        model="claude-sonnet-5-5",
        api_key_env="ANTHROPIC_API_KEY",
        api_key="fictional-anthropic-key",
        effort="medium",
        anthropic=True,
    ),
    Backend(
        name="local_sse",
        base_url="http://127.0.0.1:8080/v1",
        model="qwen-local-test",
        api_key_env=None,
        api_key=None,
        streamed=True,
        reasoning_key="reasoning_content",
    ),
)

OPENAI_COMPAT_BACKENDS = tuple(b for b in BACKENDS if not b.anthropic)
TRUNCATION_BACKENDS = (BACKENDS[0], BACKENDS[3], BACKENDS[4])  # openai, anthropic, local_sse

COMPACT_TEXT = "Try jasmine tea at 16:00."
REMIND_PROMPT = "remind me at 15:00 to water the fern"
REMIND_ARGS = {"action": "create", "text": "Water the fern", "when": "2026-01-01T15:00"}
REMIND_REPLY = "Set for 15:00 to water the fern."


def _compact(*bubbles: str) -> str:
    return json.dumps({"bubbles": list(bubbles)})


def _owner_ctx(app, owner_text: str) -> TurnCtx:
    return TurnCtx(
        scope="owner_dm",
        chat_id=OWNER,
        sender_id=OWNER,
        home=app.home,
        store=app.store,
        owner_id=OWNER,
        app=app,
        reminders=app.dispatch.reminders,
        owner_texts=(owner_text,),
    )


def _sse_response(events: list[dict]) -> httpx.Response:
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


def _text_response(
    backend: Backend,
    text: str | None,
    *,
    reasoning: str | None = None,
    signature: str | None = None,
    finish: str = "stop",
    inline_think: bool = False,
) -> httpx.Response:
    if backend.anthropic:
        blocks: list[dict] = []
        if reasoning:
            blocks.append({"type": "thinking", "thinking": reasoning, "signature": signature or "sig_fictional"})
        if text is not None:
            blocks.append({"type": "text", "text": text})
        stop_reason = {"stop": "end_turn", "length": "max_tokens", "tool_calls": "tool_use"}.get(finish, finish)
        return httpx.Response(200, json={"type": "message", "role": "assistant", "content": blocks, "stop_reason": stop_reason})

    if backend.streamed:
        events: list[dict] = [{"choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}]
        if reasoning:
            mid = max(1, len(reasoning) // 2)
            # Newer vLLM style uses `reasoning` delta.
            events.append({"choices": [{"index": 0, "delta": {"reasoning": reasoning[:mid]}, "finish_reason": None}]})
            events.append({"choices": [{"index": 0, "delta": {"reasoning": reasoning[mid:]}, "finish_reason": None}]})
        if text is not None:
            if inline_think and reasoning:
                events.append({"choices": [{"index": 0, "delta": {"content": f"<think>{reasoning}</think>\n"}, "finish_reason": None}]})
            mid = max(1, len(text) // 2)
            events.append({"choices": [{"index": 0, "delta": {"content": text[:mid]}, "finish_reason": None}]})
            events.append({"choices": [{"index": 0, "delta": {"content": text[mid:]}, "finish_reason": None}]})
        events.append({"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
        events.append({"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 8}})
        return _sse_response(events)

    content = f"<think>{reasoning}</think>\n{text}" if (inline_think and reasoning and text is not None) else text
    message: dict = {"role": "assistant", "content": content}
    if reasoning and backend.reasoning_key:
        message[backend.reasoning_key] = reasoning
    return httpx.Response(200, json={"choices": [{"index": 0, "message": message, "finish_reason": finish}]})


def _tool_response(
    backend: Backend,
    *,
    call_id: str,
    name: str,
    raw_arguments: str,
    parsed_arguments: dict | None = None,
    reasoning: str | None = None,
    signature: str | None = None,
    finish: str = "tool_calls",
) -> httpx.Response:
    if backend.anthropic:
        blocks: list[dict] = []
        if reasoning:
            blocks.append({"type": "thinking", "thinking": reasoning, "signature": signature or "sig_tool_1"})
        if parsed_arguments is None:
            parsed_arguments = json.loads(raw_arguments)
        blocks.append({"type": "tool_use", "id": call_id, "name": name, "input": parsed_arguments})
        stop_reason = {"tool_calls": "tool_use", "length": "max_tokens", "stop": "end_turn"}.get(finish, finish)
        return httpx.Response(200, json={"type": "message", "role": "assistant", "content": blocks, "stop_reason": stop_reason})

    if backend.streamed:
        events: list[dict] = [{"choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}]
        if reasoning:
            # llama.cpp style uses `reasoning_content` delta.
            events.append({"choices": [{"index": 0, "delta": {"reasoning_content": reasoning}, "finish_reason": None}]})
        step = max(1, len(raw_arguments) // 3)
        chunks = [raw_arguments[i:i + step] for i in range(0, len(raw_arguments), step)] or [""]
        events.append({
            "choices": [{
                "index": 0,
                "delta": {"tool_calls": [{"index": 0, "id": call_id, "type": "function", "function": {"name": name, "arguments": chunks[0]}}]},
                "finish_reason": None,
            }]
        })
        for piece in chunks[1:]:
            # Later deltas repeat an empty `id` on real llama.cpp / vLLM servers.
            events.append({
                "choices": [{
                    "index": 0,
                    "delta": {"tool_calls": [{"index": 0, "id": "", "function": {"arguments": piece}}]},
                    "finish_reason": None,
                }]
            })
        events.append({"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
        events.append({"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 12}})
        return _sse_response(events)

    message: dict = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": call_id, "type": "function", "function": {"name": name, "arguments": raw_arguments}}],
    }
    if reasoning and backend.reasoning_key:
        message[backend.reasoning_key] = reasoning
    return httpx.Response(200, json={"choices": [{"index": 0, "message": message, "finish_reason": finish}]})


class _ScriptedTransport:
    def __init__(self, responses: list[httpx.Response]):
        self.responses = list(responses)
        self.requests: list[tuple[httpx.Request, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert self.responses, f"unexpected extra request to {request.url}"
        body = json.loads(request.content)
        self.requests.append((request, body))
        return self.responses.pop(0)


def _client(backend: Backend, http: httpx.AsyncClient) -> ChatClient:
    endpoint = ProviderEndpoint(
        base_url=backend.base_url,
        model=backend.model,
        api_key_env=backend.api_key_env,
        reasoning_effort=backend.effort,
    )
    return ChatClient(endpoint, backend.api_key, http)


def _tool_names(backend: Backend, body: dict) -> list[str]:
    tools = body.get("tools") or []
    return [tool["name"] if backend.anthropic else tool["function"]["name"] for tool in tools]


@pytest.mark.parametrize("backend", BACKENDS, ids=lambda b: b.name)
async def test_compact_reply_contract_across_backends(make_app, backend: Backend):
    app = make_app()
    sentinel = "INTERNAL_REASON_TOKEN_491"
    transport = _ScriptedTransport([
        _text_response(backend, _compact(COMPACT_TEXT), reasoning=sentinel, inline_think=(backend.name == "openai")),
    ])
    history = [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "Any thoughts on tea?", "cache_plan": {"cuts": [10], "marks": [10]}},
    ]

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        actions = await run_turn(_client(backend, http), history, core_tools(), _owner_ctx(app, "Any thoughts on tea?"))

    assert actions == Actions(bubbles=[Bubble(text=COMPACT_TEXT)])
    assert sentinel not in json.dumps(actions.model_dump(mode="json"))
    assert len(transport.requests) == 1 and not transport.responses

    req, body = transport.requests[0]
    assert req.url.path.endswith("/messages" if backend.anthropic else "/chat/completions")
    assert ("x-api-key" in req.headers) == backend.anthropic
    assert ("authorization" in req.headers) == bool(backend.api_key and not backend.anthropic)
    assert "response_format" not in body
    assert "tool_choice" not in body
    names = _tool_names(backend, body)
    assert "remind" in names and "reply" not in names

    # Private adapter keys never leak into any serialized request body.
    serialized = json.dumps(body)
    for key in adapters.PRIVATE_MESSAGE_KEYS:
        assert f'"{key}"' not in serialized

    if backend.streamed:
        assert body.get("stream") is True
        assert body.get("stream_options") == {"include_usage": True}
    else:
        assert "stream" not in body

    if backend.name == "openrouter":
        assert body["provider"] == {"zdr": True}
        assert body["reasoning"] == {"effort": "low"}
    elif backend.name == "deepseek":
        assert body["thinking"] == {"type": "enabled"}
        assert body["reasoning_effort"] == "high"
    elif backend.anthropic:
        assert body["thinking"] == {"type": "adaptive"}
        assert body["output_config"] == {"effort": "medium"}


@pytest.mark.parametrize("backend", BACKENDS, ids=lambda b: b.name)
async def test_native_tool_result_round_trip_preserves_ids_and_hides_reasoning(make_app, backend: Backend):
    app = make_app()
    call_id = "call_fern_9042"
    step_sentinel = "SECRET_STEP_REASON_88"
    final_sentinel = "SECRET_FINAL_REASON_99"
    signature = "sig_fern_step_1"
    transport = _ScriptedTransport([
        _tool_response(
            backend,
            call_id=call_id,
            name="remind",
            raw_arguments=json.dumps(REMIND_ARGS),
            parsed_arguments=REMIND_ARGS,
            reasoning=step_sentinel,
            signature=signature,
        ),
        _text_response(backend, _compact(REMIND_REPLY), reasoning=final_sentinel),
    ])

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        actions = await run_turn(
            _client(backend, http),
            [{"role": "system", "content": "Be brief."}, {"role": "user", "content": REMIND_PROMPT}],
            core_tools(),
            _owner_ctx(app, REMIND_PROMPT),
            requested=requested_actions(REMIND_PROMPT),
            required_tool=("remind", REMIND_REQUEST),
            keep_word=True,
        )

    assert actions == Actions(bubbles=[Bubble(text=REMIND_REPLY)])
    dumped = json.dumps(actions.model_dump(mode="json"))
    for leak in (step_sentinel, final_sentinel, signature):
        assert leak not in dumped
    assert len(transport.requests) == 2 and not transport.responses

    active = await app.dispatch.reminders.active()
    assert len(active) == 1 and len(await app.dispatch.reminders.list_all()) == 1
    assert active[0]["text"] == "Water the fern"
    assert active[0]["due_at"] == "2026-01-01T15:00:00+00:00"

    _, round2_body = transport.requests[1]
    assert "response_format" not in round2_body
    assert "reply" not in _tool_names(backend, round2_body)
    assert "remind" in _tool_names(backend, round2_body)

    if backend.anthropic:
        assert "reasoning_content" not in json.dumps(round2_body)
        assistant_msg = next(m for m in round2_body["messages"] if m["role"] == "assistant")
        assert assistant_msg["content"][0] == {"type": "thinking", "thinking": step_sentinel, "signature": signature}
        tool_use = next(b for b in assistant_msg["content"] if b.get("type") == "tool_use")
        assert tool_use["id"] == call_id and tool_use["name"] == "remind" and tool_use["input"] == REMIND_ARGS
        result_msg = round2_body["messages"][-1]
        assert result_msg["role"] == "user"
        tool_result = next(b for b in result_msg["content"] if b.get("type") == "tool_result")
        assert tool_result["tool_use_id"] == call_id
        receipt = json.loads(tool_result["content"])
    else:
        for key in adapters.PRIVATE_MESSAGE_KEYS:
            assert f'"{key}"' not in json.dumps(round2_body)
        assistant_msg = next(m for m in round2_body["messages"] if m["role"] == "assistant")
        assert assistant_msg["tool_calls"][0]["id"] == call_id
        assert assistant_msg["tool_calls"][0]["function"]["name"] == "remind"
        if backend.name == "deepseek":
            assert assistant_msg.get("reasoning_content") == step_sentinel
        tool_msg = next(m for m in round2_body["messages"] if m["role"] == "tool")
        assert tool_msg["tool_call_id"] == call_id
        receipt = json.loads(tool_msg["content"])

    assert receipt["action"] == "create"
    assert receipt["id"] == active[0]["public_id"]


@pytest.mark.parametrize("backend", BACKENDS, ids=lambda b: b.name)
async def test_withheld_tools_and_reasoning_strip_on_malformed_recovery(make_app, backend: Backend):
    app = make_app()
    draft_sentinel = "SECRET_DRAFT_442"
    transport = _ScriptedTransport([
        _text_response(backend, None if backend.anthropic else f"<think>{draft_sentinel}</think>", reasoning=draft_sentinel),
        _text_response(backend, _compact("Ready whenever you are.")),
    ])

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        actions = await run_turn(
            _client(backend, http),
            [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Hi"}],
            core_tools(),
            _owner_ctx(app, "Hi"),
        )

    assert actions == Actions(bubbles=[Bubble(text="Ready whenever you are.")])
    assert len(transport.requests) == 2 and not transport.responses
    _, round2_body = transport.requests[1]
    assert draft_sentinel not in json.dumps(round2_body)
    assert draft_sentinel not in json.dumps(actions.model_dump(mode="json"))

    if backend.anthropic:
        assert round2_body.get("tools")
        assert round2_body.get("tool_choice") == {"type": "none"}
    elif backend.name == "local_sse":  # the same definitions, so the home server still knows the start of the prompt
        assert round2_body["tools"] == transport.requests[0][1]["tools"]
        assert round2_body["tool_choice"] == "none"
    else:
        assert "tools" not in round2_body
        assert "tool_choice" not in round2_body


@pytest.mark.parametrize("backend", OPENAI_COMPAT_BACKENDS, ids=lambda b: b.name)
async def test_truncated_json_tool_call_has_no_side_effects_and_preserves_id(make_app, backend: Backend):
    app = make_app()
    call_id = "call_trunc_771"
    sentinel = "SECRET_TRUNC_REASON_17"
    transport = _ScriptedTransport([
        _tool_response(
            backend,
            call_id=call_id,
            name="remind",
            raw_arguments='{"action":"create","text":"Water the fern"',
            reasoning=sentinel,
        ),
        _text_response(backend, _compact("I couldn't save that reminder yet.")),
    ])

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        actions = await run_turn(
            _client(backend, http),
            [{"role": "system", "content": "Be brief."}, {"role": "user", "content": REMIND_PROMPT}],
            core_tools(),
            _owner_ctx(app, REMIND_PROMPT),
        )

    assert actions == Actions(bubbles=[Bubble(text="I couldn't save that reminder yet.")])
    assert sentinel not in json.dumps(actions.model_dump(mode="json"))
    assert await app.dispatch.reminders.active() == []
    assert await app.dispatch.reminders.list_all() == []
    assert len(transport.requests) == 2 and not transport.responses

    _, round2_body = transport.requests[1]
    assistant_msg = next(m for m in round2_body["messages"] if m["role"] == "assistant")
    assert assistant_msg["tool_calls"][0]["id"] == call_id
    tool_msg = next(m for m in round2_body["messages"] if m["role"] == "tool")
    assert tool_msg["tool_call_id"] == call_id
    assert tool_msg["content"].startswith("error: incomplete tool arguments")


async def test_anthropic_incomplete_arguments_return_a_paired_error(make_app):
    app = make_app()
    backend = next(b for b in BACKENDS if b.anthropic)
    call_id = "toolu_trunc_882"
    sentinel = "SECRET_ANTHROPIC_TRUNC_55"
    transport = _ScriptedTransport([
        _tool_response(
            backend,
            call_id=call_id,
            name="remind",
            raw_arguments="",
            parsed_arguments={"action": "create", "text": "Water the fern"},
            reasoning=sentinel,
        ),
        _text_response(backend, _compact("I couldn't save that reminder yet.")),
    ])

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        actions = await run_turn(
            _client(backend, http),
            [{"role": "system", "content": "Be brief."}, {"role": "user", "content": REMIND_PROMPT}],
            core_tools(),
            _owner_ctx(app, REMIND_PROMPT),
        )

    assert actions == Actions(bubbles=[Bubble(text="I couldn't save that reminder yet.")])
    assert sentinel not in json.dumps(actions.model_dump(mode="json"))
    assert await app.dispatch.reminders.active() == []
    assert await app.dispatch.reminders.list_all() == []

    _, round2_body = transport.requests[1]
    assistant_msg = next(m for m in round2_body["messages"] if m["role"] == "assistant")
    tool_use = next(b for b in assistant_msg["content"] if b.get("type") == "tool_use")
    assert tool_use["id"] == call_id
    tool_result = next(b for b in round2_body["messages"][-1]["content"] if b.get("type") == "tool_result")
    assert tool_result["tool_use_id"] == call_id
    assert tool_result["content"].startswith("error:")


@pytest.mark.parametrize("backend", TRUNCATION_BACKENDS, ids=lambda b: b.name)
async def test_length_truncated_complete_tool_call_has_no_side_effects(make_app, backend: Backend):
    """A provider that stops at `length` / `max_tokens` after emitting a syntactically complete call
    must not execute side effects from a truncated turn."""
    app = make_app()
    call_id = "call_maxlen_303"
    transport = _ScriptedTransport([
        _tool_response(
            backend,
            call_id=call_id,
            name="remind",
            raw_arguments=json.dumps(REMIND_ARGS),
            parsed_arguments=REMIND_ARGS,
            finish="length",
        ),
    ])

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        with pytest.raises(httpx.RemoteProtocolError, match="truncated"):
            await run_turn(
                _client(backend, http),
                [{"role": "system", "content": "Be brief."}, {"role": "user", "content": REMIND_PROMPT}],
                core_tools(),
                _owner_ctx(app, REMIND_PROMPT),
            )

    assert len(transport.requests) == 1
    assert await app.dispatch.reminders.active() == []
    assert await app.dispatch.reminders.list_all() == []
