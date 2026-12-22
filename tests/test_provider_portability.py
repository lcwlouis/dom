"""Provider portability regressions: truncated tool-call rejection, OpenAI o-series token limits,
DeepSeek `reasoning_effort = "none"` validation parity, and cross-provider reasoning key isolation."""

from __future__ import annotations

import copy
import json

import httpx
import pytest

from dom import adapters, anthropic_api
from dom.actions import Actions, Bubble
from dom.agent import NoFinalAnswer, run_turn
from dom.config import DEEPSEEK_EFFORT_ERROR, ModelEndpoint, ProviderEndpoint, TruncatedToolCallsError
from dom.escalation import Escalation, EscalationTurn, Pinned
from dom.home import Home
from dom.llm import ChatClient, FallbackClient
from dom.store import Store
from dom.tools import Tool, TurnCtx


async def _nosleep(_: float) -> None:
    return None


def _sse(*events: dict) -> httpx.Response:
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


def _chunk(delta: dict | None = None, finish: str | None = None, **extra) -> dict:
    return {"choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}], **extra}


def _side_effect_tool(log: list[dict]) -> Tool:
    async def handler(args: dict, ctx: TurnCtx) -> str:
        log.append(args)
        return "executed"

    return Tool(
        name="record_note",
        description="Record a note.",
        schema={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
        scopes={"owner_dm"},
        handler=handler,
    )


def _ctx(tmp_path) -> tuple[TurnCtx, Store]:
    store = Store(tmp_path, owner_id=1)
    ctx = TurnCtx(scope="owner_dm", chat_id=1, sender_id=1, home=Home(tmp_path), store=store, owner_id=1)
    return ctx, store


# --- 1. Provider-neutral rejection of truncated responses with tool_calls ------------------------------------


@pytest.mark.parametrize("base_url, model", [
    ("https://api.openai.com/v1", "gpt-5.5"),
    ("https://openrouter.ai/api/v1", "vendor/model"),
    ("https://api.deepseek.com", "deepseek-chat"),
    ("https://llm.example.org/v1", "generic-model"),
])
@pytest.mark.parametrize("finish_reason", ["length", "content_filter"])
async def test_truncated_openai_compat_tool_calls_rejected_before_execution_without_retry(
    tmp_path, base_url: str, model: str, finish_reason: str,
):
    executed: list[dict] = []
    requests = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(200, json={
            "choices": [{
                "index": 0,
                "finish_reason": finish_reason,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "record_note", "arguments": '{"text": "complete looking"}'},
                    }],
                },
            }],
        })

    ctx, store = _ctx(tmp_path)
    try:
        endpoint = ProviderEndpoint(base_url=base_url, model=model, api_key_env=None)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = ChatClient(endpoint, None, http, sleep=_nosleep)
            with pytest.raises(TruncatedToolCallsError):
                await run_turn(client, [{"role": "user", "content": "save it"}], [_side_effect_tool(executed)], ctx)
    finally:
        store.close()

    assert executed == []
    assert requests == 1


@pytest.mark.parametrize("stop_reason", ["max_tokens", "refusal", "model_context_window_exceeded"])
async def test_truncated_anthropic_tool_use_rejected_before_execution_without_retry(tmp_path, stop_reason: str):
    executed: list[dict] = []
    requests = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(200, json={
            "id": "msg_trunc",
            "type": "message",
            "role": "assistant",
            "stop_reason": stop_reason,
            "content": [
                {"type": "tool_use", "id": "toolu_1", "name": "record_note", "input": {"text": "cut off"}},
            ],
            "usage": {"input_tokens": 20, "output_tokens": 50},
        })

    ctx, store = _ctx(tmp_path)
    try:
        endpoint = ProviderEndpoint(base_url="https://api.anthropic.com/v1", model="claude-sonnet-5-5", api_key_env="K")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = ChatClient(endpoint, "sk-ant-test", http, sleep=_nosleep)
            with pytest.raises(TruncatedToolCallsError):
                await run_turn(client, [{"role": "user", "content": "save it"}], [_side_effect_tool(executed)], ctx)
    finally:
        store.close()

    assert executed == []
    assert requests == 1


def test_anthropic_parse_rejects_partial_nameless_tool_use_on_max_tokens():
    payload = {
        "type": "message",
        "role": "assistant",
        "stop_reason": "max_tokens",
        "content": [{"type": "tool_use", "id": "toolu_partial"}],
    }
    with pytest.raises(TruncatedToolCallsError):
        anthropic_api.parse_response(payload, "claude-sonnet-5-5")


@pytest.mark.parametrize("finish_reason", ["length", "content_filter"])
async def test_truncated_generic_stream_tool_calls_rejected_before_execution_without_retry(
    tmp_path, finish_reason: str,
):
    executed: list[dict] = []
    requests = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return _sse(
            _chunk({"tool_calls": [{"index": 0, "id": "call_s1", "type": "function",
                                    "function": {"name": "record_note", "arguments": '{"text": "ok"}'}}]}),
            _chunk(finish=finish_reason),
        )

    ctx, store = _ctx(tmp_path)
    try:
        endpoint = ModelEndpoint(base_url="http://127.0.0.1:8080/v1", model="local-qwen", api_key_env=None)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = ChatClient(endpoint, None, http, sleep=_nosleep)
            with pytest.raises(httpx.RemoteProtocolError, match=finish_reason):
                await run_turn(client, [{"role": "user", "content": "save it"}], [_side_effect_tool(executed)], ctx)
    finally:
        store.close()

    assert executed == []
    assert requests == 1


def test_generic_assemble_directly_rejects_truncated_tool_call_stream():
    adapter = adapters.adapter_for("http://127.0.0.1:8080/v1")
    events = [
        _chunk({"tool_calls": [{"index": 0, "id": "c1", "type": "function",
                                "function": {"name": "record_note", "arguments": '{"text": "hi"}'}}]}),
        _chunk(finish="length"),
    ]
    with pytest.raises(TruncatedToolCallsError):
        adapter.assemble(events)


async def test_truncated_tool_calls_fail_over_cleanly_on_fallback_client_without_running_primary_tools(tmp_path):
    executed: list[dict] = []
    seen_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host)
        if request.url.host == "api.openai.com":
            return httpx.Response(200, json={
                "choices": [{
                    "index": 0,
                    "finish_reason": "length",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "call_trunc",
                            "type": "function",
                            "function": {"name": "record_note", "arguments": '{"text": "truncated"}'},
                        }],
                    },
                }],
            })
        return httpx.Response(200, json={
            "type": "message",
            "role": "assistant",
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": json.dumps({"bubbles": ["Recovered safely."]})}],
            "usage": {"input_tokens": 10, "output_tokens": 10},
        })

    ctx, store = _ctx(tmp_path)
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            primary = ChatClient(
                ProviderEndpoint(base_url="https://api.openai.com/v1", model="gpt-5.5", api_key_env=None),
                None, http, sleep=_nosleep,
            )
            fallback = ChatClient(
                ProviderEndpoint(base_url="https://api.anthropic.com/v1", model="claude-sonnet-5-5", api_key_env=None),
                None, http, sleep=_nosleep,
            )
            actions = await run_turn(
                FallbackClient(primary, fallback),
                [{"role": "user", "content": "save it"}],
                [_side_effect_tool(executed)],
                ctx,
            )
    finally:
        store.close()

    assert actions == Actions(bubbles=[Bubble(text="Recovered safely.")])
    assert executed == []
    assert seen_hosts == ["api.openai.com", "api.anthropic.com"]


async def test_escalation_does_not_retry_local_model_on_truncated_tool_calls():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={
            "choices": [{
                "index": 0,
                "finish_reason": "length",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "x", "arguments": "{}"}}],
                },
            }],
        })

    manager = Escalation.__new__(Escalation)
    manager.clock = lambda: 0.0
    manager.pending = {}
    manager.closed = False

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        local = ChatClient(
            ProviderEndpoint(base_url="https://api.openai.com/v1", model="gpt-5.5", api_key_env=None),
            None, http, sleep=_nosleep,
        )
        turn = EscalationTurn(manager, 1, Pinned(local, None, lambda: None), "gpt-5.5")
        with pytest.raises(NoFinalAnswer):
            await turn.complete(local, [{"role": "user", "content": "hi"}], [])

    assert calls == 1
    assert turn.skip_recovery is True


@pytest.mark.parametrize("finish_reason", ["length", "content_filter"])
async def test_truncated_non_tool_responses_remain_usable_across_adapters(finish_reason: str):
    # OpenAI-compatible non-streaming (with empty/absent tool_calls)
    for base_url in ("https://api.openai.com/v1", "https://openrouter.ai/api/v1", "https://api.deepseek.com", "https://llm.example.org/v1"):
        adapter = adapters.adapter_for(base_url)
        msg = adapter.parse({
            "choices": [{
                "index": 0,
                "finish_reason": finish_reason,
                "message": {"role": "assistant", "content": "partial text", "tool_calls": []},
            }],
        }, "model-x")
        assert msg["content"] == "partial text"

    # Generic SSE stream without tool_calls
    def stream_handler(request: httpx.Request) -> httpx.Response:
        return _sse(_chunk({"content": "partial stream"}), _chunk(finish=finish_reason))

    async with httpx.AsyncClient(transport=httpx.MockTransport(stream_handler)) as http:
        local = ChatClient(
            ModelEndpoint(base_url="http://127.0.0.1:8080/v1", model="local-qwen", api_key_env=None),
            None, http, sleep=_nosleep,
        )
        reply = await local.complete([{"role": "user", "content": "hi"}], [])
    assert reply["content"] == "partial stream"

    # Anthropic without tool_use blocks
    anthropic_msg = anthropic_api.parse_response({
        "type": "message",
        "role": "assistant",
        "stop_reason": "max_tokens" if finish_reason == "length" else "refusal",
        "content": [{"type": "text", "text": "partial claude text"}],
    }, "claude-sonnet-5-5")
    assert anthropic_msg["content"] == "partial claude text"
    assert "tool_calls" not in anthropic_msg


# --- 2. Direct OpenAI adapter: max_completion_tokens for o-series (and gpt-5+) -------------------------------


@pytest.mark.parametrize("model", ["o1", "o1-mini", "o3", "o3-mini", "o4-mini", "O4-mini", "gpt-5", "gpt-5.5"])
def test_direct_openai_sends_max_completion_tokens_for_reasoning_models(model: str):
    adapter = adapters.adapter_for("https://api.openai.com/v1")
    req = adapter.request("https://api.openai.com/v1", model, None, [{"role": "user", "content": "hi"}], [], "k", 256)
    assert req.body["max_completion_tokens"] == 256
    assert "max_tokens" not in req.body

    unlimited = adapter.request("https://api.openai.com/v1", model, None, [{"role": "user", "content": "hi"}], [], "k", None)
    assert "max_completion_tokens" not in unlimited.body and "max_tokens" not in unlimited.body


@pytest.mark.parametrize("model", ["gpt-4o", "gpt-4o-mini", "gpt-4.1"])
def test_direct_openai_keeps_max_tokens_for_non_reasoning_models(model: str):
    adapter = adapters.adapter_for("https://api.openai.com/v1")
    req = adapter.request("https://api.openai.com/v1", model, None, [{"role": "user", "content": "hi"}], [], "k", 256)
    assert req.body["max_tokens"] == 256
    assert "max_completion_tokens" not in req.body


@pytest.mark.parametrize("base_url, model", [
    ("https://openrouter.ai/api/v1", "openai/o4-mini"),
    ("https://llm.example.org/v1", "o4-mini"),
])
def test_non_direct_openai_adapters_keep_max_tokens(base_url: str, model: str):
    adapter = adapters.adapter_for(base_url)
    req = adapter.request(base_url, model, None, [{"role": "user", "content": "hi"}], [], "k", 256)
    assert req.body["max_tokens"] == 256
    assert "max_completion_tokens" not in req.body


# --- 3. DeepSeek reasoning_effort = "none" validator parity with adapter -------------------------------------


def test_deepseek_none_effort_accepted_by_config_validator_and_adapter():
    ep = ProviderEndpoint(base_url="https://api.deepseek.com", model="deepseek-chat", reasoning_effort="none")
    mep = ModelEndpoint(base_url="https://api.deepseek.com/v1", model="deepseek-chat", reasoning_effort="none")
    assert ep.reasoning_effort == "none" and mep.reasoning_effort == "none"

    adapter = adapters.adapter_for(ep.base_url)
    req = adapter.request(ep.base_url, ep.model, ep.reasoning_effort, [{"role": "user", "content": "hi"}], [], "k", None)
    assert req.body["thinking"] == {"type": "disabled"}
    assert "reasoning_effort" not in req.body


@pytest.mark.parametrize("effort", ["low", "high", "max", "auto"])
def test_deepseek_allowed_efforts_accepted_by_validator(effort: str):
    ep = ProviderEndpoint(base_url="https://api.deepseek.com", model="deepseek-chat", reasoning_effort=effort)
    assert ep.reasoning_effort == effort


@pytest.mark.parametrize("bad_effort", ["medium", "minimal", "xhigh", "off"])
def test_deepseek_unsupported_efforts_rejected_by_both_validator_and_adapter(bad_effort: str):
    with pytest.raises(ValueError, match=DEEPSEEK_EFFORT_ERROR):
        ProviderEndpoint(base_url="https://api.deepseek.com", model="deepseek-chat", reasoning_effort=bad_effort)
    adapter = adapters.adapter_for("https://api.deepseek.com")
    with pytest.raises(ValueError, match=DEEPSEEK_EFFORT_ERROR):
        adapter.request("https://api.deepseek.com", "deepseek-chat", bad_effort, [], [], "k", None)


# --- 4. Foreign provider reasoning keys do not propagate on fallback -----------------------------------------


def test_foreign_reasoning_keys_stripped_on_incompatible_adapters_without_breaking_same_provider():
    tool_call = [{"id": "c1", "type": "function", "function": {"name": "search", "arguments": "{}"}}]

    deepseek_msg = {"role": "assistant", "content": None, "tool_calls": tool_call, "reasoning_content": "ds thought"}
    openrouter_msg = {
        "role": "assistant",
        "content": None,
        "tool_calls": tool_call,
        "reasoning": "or summary",
        "reasoning_details": [{"type": "reasoning.encrypted", "data": "opaque"}],
    }
    generic_vllm_msg = {"role": "assistant", "content": None, "tool_calls": tool_call, "reasoning": "vllm thought"}
    anthropic_msg = anthropic_api.parse_response({
        "content": [
            {"type": "thinking", "thinking": "claude thought", "signature": "sig-claude"},
            {"type": "tool_use", "id": "c1", "name": "search", "input": {}},
        ],
    }, "claude-sonnet-5-5")

    wire = [
        {"role": "user", "content": "start"},
        deepseek_msg,
        openrouter_msg,
        generic_vllm_msg,
        anthropic_msg,
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
    ]
    snapshot = copy.deepcopy(wire)

    # Direct OpenAI drops ALL foreign reasoning keys and private keys.
    openai_body = adapters.adapter_for("https://api.openai.com/v1").request(
        "https://api.openai.com/v1", "gpt-5.5", None, wire, [], "k", None,
    ).body
    for msg in openai_body["messages"]:
        assert not ({"reasoning_content", "reasoning", "reasoning_details", anthropic_api.CONTENT_KEY, anthropic_api.CACHE_PLAN_KEY} & msg.keys())

    # OpenRouter keeps its own `reasoning` & `reasoning_details`, drops foreign `reasoning_content` & Anthropic keys.
    or_body = adapters.adapter_for("https://openrouter.ai/api/v1").request(
        "https://openrouter.ai/api/v1", "vendor/model", None, wire, [], "k", None,
    ).body
    assert "reasoning_content" not in or_body["messages"][1]
    assert or_body["messages"][2]["reasoning"] == "or summary"
    assert or_body["messages"][2]["reasoning_details"] == [{"type": "reasoning.encrypted", "data": "opaque"}]
    assert anthropic_api.CONTENT_KEY not in or_body["messages"][4]

    # DeepSeek keeps its own `reasoning_content`, drops OpenRouter/vLLM `reasoning` & `reasoning_details`,
    # and fills empty `reasoning_content` slots for foreign tool calls when thinking is enabled.
    ds_body = adapters.adapter_for("https://api.deepseek.com").request(
        "https://api.deepseek.com", "deepseek-chat", "high", wire, [], "k", None,
    ).body
    assert ds_body["messages"][1]["reasoning_content"] == "ds thought"
    assert "reasoning" not in ds_body["messages"][2] and "reasoning_details" not in ds_body["messages"][2]
    assert ds_body["messages"][2]["reasoning_content"] == ""
    assert "reasoning" not in ds_body["messages"][3] and ds_body["messages"][3]["reasoning_content"] == ""
    assert anthropic_api.CONTENT_KEY not in ds_body["messages"][4] and ds_body["messages"][4]["reasoning_content"] == ""

    # Generic keeps `reasoning_content` and plain vLLM `reasoning`, drops OpenRouter `reasoning_details` (+ its `reasoning`) and Anthropic keys.
    generic_body = adapters.adapter_for("http://127.0.0.1:8080/v1").request(
        "http://127.0.0.1:8080/v1", "local-qwen", None, wire, [], None, None,
    ).body
    assert generic_body["messages"][1]["reasoning_content"] == "ds thought"
    assert "reasoning_details" not in generic_body["messages"][2] and "reasoning" not in generic_body["messages"][2]
    assert generic_body["messages"][3]["reasoning"] == "vllm thought"
    assert anthropic_api.CONTENT_KEY not in generic_body["messages"][4]

    # Anthropic keeps same-model signed thinking blocks and never forwards OpenAI/DeepSeek/OpenRouter reasoning keys.
    anth_body = adapters.adapter_for("https://api.anthropic.com/v1").request(
        "https://api.anthropic.com/v1", "claude-sonnet-5-5", "medium",
        [{"role": "user", "content": "start"}, deepseek_msg, openrouter_msg, anthropic_msg],
        [], "k", None,
    ).body
    dumped = json.dumps(anth_body)
    assert "ds thought" not in dumped and "or summary" not in dumped and "opaque" not in dumped
    assert "sig-claude" in dumped

    # Caller's transcript is never mutated.
    assert wire == snapshot


async def test_multi_step_fallback_from_deepseek_to_openai_strips_reasoning_content(tmp_path):
    """Step 1 on DeepSeek records reasoning_content on the tool-call assistant message; when step 2 fails over to
    direct OpenAI, OpenAI must not receive DeepSeek's foreign `reasoning_content` key."""
    executed: list[dict] = []
    openai_bodies: list[dict] = []
    deepseek_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal deepseek_calls
        body = json.loads(request.content)
        if request.url.host == "api.deepseek.com":
            deepseek_calls += 1
            if deepseek_calls == 1:
                return httpx.Response(200, json={
                    "choices": [{
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "reasoning_content": "deepseek private trace",
                            "tool_calls": [{
                                "id": "ds_call_1",
                                "type": "function",
                                "function": {"name": "record_note", "arguments": '{"text": "saved"}'},
                            }],
                        },
                    }],
                })
            return httpx.Response(503, json={"error": "overloaded"})
        openai_bodies.append(body)
        return httpx.Response(200, json={
            "choices": [{
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": json.dumps({"bubbles": ["Done."]})},
            }],
        })

    ctx, store = _ctx(tmp_path)
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            primary = ChatClient(
                ProviderEndpoint(base_url="https://api.deepseek.com", model="deepseek-chat", reasoning_effort="high"),
                "ds-key", http, sleep=_nosleep,
            )
            fallback = ChatClient(
                ProviderEndpoint(base_url="https://api.openai.com/v1", model="o4-mini"),
                "oa-key", http, sleep=_nosleep,
            )
            actions = await run_turn(
                FallbackClient(primary, fallback),
                [{"role": "user", "content": "save it"}],
                [_side_effect_tool(executed)],
                ctx,
            )
    finally:
        store.close()

    assert actions == Actions(bubbles=[Bubble(text="Done.")])
    assert executed == [{"text": "saved"}]
    assert len(openai_bodies) == 1
    assistant_msgs = [m for m in openai_bodies[0]["messages"] if m.get("role") == "assistant"]
    assert len(assistant_msgs) == 1
    assert "reasoning_content" not in assistant_msgs[0]
    assert assistant_msgs[0]["tool_calls"][0]["id"] == "ds_call_1"
