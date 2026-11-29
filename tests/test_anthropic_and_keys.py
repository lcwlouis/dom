import json

import httpx
import pytest

from dom import anthropic_api, model_lists
from dom.config import ProviderEndpoint
from dom.home import Home
from dom.llm import ChatClient
from dom.prompt import build_messages
from dom.usage import token_counts


async def test_chat_client_speaks_native_anthropic_messages_and_tools():
    seen = []

    def handler(request: httpx.Request):
        seen.append((str(request.url), dict(request.headers), json.loads(request.content)))
        return httpx.Response(200, json={
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Checking that."},
                {"type": "tool_use", "id": "toolu_1", "name": "search", "input": {"q": "durian"}},
            ],
            "usage": {"input_tokens": 120, "output_tokens": 30, "cache_read_input_tokens": 80},
        })

    ep = ProviderEndpoint(
        base_url="https://api.anthropic.com/v1", model="claude-fable-5-2",
        api_key_env="ANTHROPIC_API_KEY", reasoning_effort="medium",
    )
    messages = [
        {"role": "system", "content": "You are Dom."},
        {"role": "user", "content": [
            {"type": "text", "text": "look"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ]},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "toolu_0", "type": "function", "function": {"name": "ping", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "toolu_0", "content": "pong"},
    ]
    tools = [{"type": "function", "function": {"name": "search", "description": "Web search", "parameters": {"type": "object"}}}]

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = ChatClient(ep, "sk-ant-test", http)
        reply = await client.complete(messages, tools, once=True)

    url, hdrs, body = seen[0]
    assert url == "https://api.anthropic.com/v1/messages"
    assert hdrs["x-api-key"] == "sk-ant-test"
    assert hdrs["anthropic-version"] == anthropic_api.ANTHROPIC_VERSION
    assert "authorization" not in hdrs
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    # Fable 5.2 answers 400 to a thinking budget: it thinks adaptively, at the effort the route names.
    assert body["thinking"] == {"type": "adaptive"}
    assert body["output_config"] == {"effort": "medium"}
    assert body["max_tokens"] == anthropic_api.THINKING_MAX_TOKENS
    assert body["tools"][0]["name"] == "search" and "input_schema" in body["tools"][0]
    assert body["messages"][0]["content"][1]["source"]["type"] == "base64"
    assert body["messages"][2]["content"][0]["type"] == "tool_result"

    assert reply["role"] == "assistant"
    assert reply["content"] == "Checking that."
    assert reply["tool_calls"][0]["function"] == {"name": "search", "arguments": '{"q": "durian"}'}
    # Anthropic's input_tokens leaves out what it read from the cache; the prompt count adds those back.
    assert token_counts({"input_tokens": 120, "output_tokens": 30, "cache_read_input_tokens": 80}) == (200, 30, 80)


async def test_model_lists_fetch_uses_anthropic_headers_and_parses_display_name():
    seen_headers = {}

    def handler(request: httpx.Request):
        seen_headers.update(request.headers)
        return httpx.Response(200, json={"data": [
            {
                "id": "claude-fable-5-2",
                "display_name": "Claude Fable 5.2",
                "capabilities": {"image_input": {"supported": True}},
            },
        ]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        models = await model_lists.fetch(http, "https://api.anthropic.com/v1", "sk-ant-test", secrets=())
    assert seen_headers["x-api-key"] == "sk-ant-test"
    assert seen_headers["anthropic-version"] == anthropic_api.ANTHROPIC_VERSION
    assert models[0].id == "claude-fable-5-2"
    assert models[0].name == "Claude Fable 5.2"
    assert models[0].input == ("text", "image")


async def test_anthropic_request_is_valid_for_every_model_generation_and_effort():
    """Regression: `claude-sonnet-5-5` with a reasoning effort returned HTTP 400 because the request carried a
    thinking budget, which Claude 4.7 and every later model reject."""
    for model in ("claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-2", "claude-haiku-5-5", "claude-opus-4-8",
                  "claude-opus-4-7", "claude-sonnet-4-6", "claude-sonnet-latest"):
        for effort in anthropic_api.ADAPTIVE_EFFORTS:
            body = anthropic_api.build_request(model, [{"role": "user", "content": "hi"}], [], reasoning_effort=effort)
            assert body["thinking"] == {"type": "adaptive"}, model
            assert body["output_config"] == {"effort": effort}, model
            assert "budget_tokens" not in json.dumps(body), model
    for model in ("claude-haiku-4-5", "claude-sonnet-4-5", "claude-3-7-sonnet-latest", "claude-opus-4-1"):
        body = anthropic_api.build_request(model, [{"role": "user", "content": "hi"}], [], reasoning_effort="high")
        assert body["thinking"] == {"type": "enabled", "budget_tokens": 12288}, model
        assert body["max_tokens"] > 12288 and "output_config" not in body, model
    for model in ("claude-sonnet-5-5", "claude-haiku-4-5"):  # no effort: no thinking parameters at all
        body = anthropic_api.build_request(model, [{"role": "user", "content": "hi"}], [])
        assert "thinking" not in body and "output_config" not in body
        assert body["max_tokens"] == anthropic_api.DEFAULT_MAX_TOKENS


def test_anthropic_effort_names_the_model_cannot_take_are_refused_not_sent():
    with pytest.raises(ValueError):
        anthropic_api.build_request("claude-sonnet-5-5", [], [], reasoning_effort="turbo")
    with pytest.raises(ValueError):
        anthropic_api.build_request("claude-haiku-4-5", [], [], reasoning_effort="turbo")
    # `minimal` is a budget level; an adaptive model reads it as the lowest effort.
    body = anthropic_api.build_request("claude-sonnet-5-5", [], [], reasoning_effort="minimal")
    assert body["output_config"] == {"effort": "low"}


def _thinking_reply(model="claude-sonnet-5-5"):
    return anthropic_api.parse_response({
        "content": [
            {"type": "thinking", "thinking": "", "signature": "sig-1"},
            {"type": "text", "text": "Checking."},
            {"type": "tool_use", "id": "toolu_1", "name": "search", "input": {"q": "durian"}},
        ],
    }, model)


async def test_signed_thinking_blocks_survive_a_multi_turn_tool_loop():
    """A thinking reply that calls a tool must go back with its signed thinking block, unchanged and in place."""
    reply = _thinking_reply()
    assert reply["content"] == "Checking." and reply["tool_calls"][0]["id"] == "toolu_1"
    history = [
        {"role": "system", "content": "You are Dom."},
        {"role": "user", "content": "find durian"},
        reply,
        {"role": "tool", "tool_call_id": "toolu_1", "content": "found"},
        {"role": "user", "content": "now answer"},
    ]
    seen = []

    def handler(request: httpx.Request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"content": [{"type": "text", "text": "done"}]})

    ep = ProviderEndpoint(base_url="https://api.anthropic.com/v1", model="claude-sonnet-5-5", api_key_env="K", reasoning_effort="high")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        await ChatClient(ep, "k", http).complete(history, [], once=True)
    assistant = seen[0]["messages"][1]
    assert assistant["role"] == "assistant"
    assert [block["type"] for block in assistant["content"]] == ["thinking", "text", "tool_use"]
    assert assistant["content"][0] == {"type": "thinking", "thinking": "", "signature": "sig-1"}


def test_thinking_blocks_are_not_replayed_to_another_model_or_after_an_edit():
    reply = _thinking_reply("claude-sonnet-5-5")
    history = [{"role": "user", "content": "go"}, reply, {"role": "tool", "tool_call_id": "toolu_1", "content": "r"}]
    other = anthropic_api.build_request("claude-opus-5-5", history, [])
    assert [block["type"] for block in other["messages"][1]["content"]] == ["text", "tool_use"]
    edited = {**reply, "tool_calls": [{**reply["tool_calls"][0], "id": "toolu_2"}]}
    again = anthropic_api.build_request("claude-sonnet-5-5", [history[0], edited], [])
    assert all(block["type"] != "thinking" for block in again["messages"][1]["content"])


def test_a_thinking_budget_stays_off_while_a_tool_step_has_no_thinking_block():
    """Before Claude 4.6, thinking on needs the thinking block on every tool step of the loop: a step written by
    another model has none, so the loop finishes without thinking rather than answering 400."""
    plain = {"role": "assistant", "content": None, "tool_calls": [
        {"id": "toolu_9", "type": "function", "function": {"name": "ping", "arguments": "{}"}}]}
    history = [{"role": "user", "content": "go"}, plain, {"role": "tool", "tool_call_id": "toolu_9", "content": "pong"},
               {"role": "user", "content": "answer now"}]
    body = anthropic_api.build_request("claude-haiku-4-5", history, [], reasoning_effort="high")
    assert "thinking" not in body
    fresh = anthropic_api.build_request("claude-haiku-4-5", [{"role": "user", "content": "go"}], [], reasoning_effort="high")
    assert fresh["thinking"]["type"] == "enabled"


async def test_other_providers_never_see_the_thinking_blocks():
    reply = _thinking_reply()
    seen = []

    def handler(request: httpx.Request):
        seen.append(request.content.decode())
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]})

    ep = ProviderEndpoint(base_url="https://llm.example.org/v1", model="m")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        await ChatClient(ep, None, http).complete([{"role": "user", "content": "go"}, reply], [], once=True)
    assert "anthropic_content" not in seen[0] and "sig-1" not in seen[0]


def test_chat_tagged_memory_md_lines_appear_in_their_chat_and_owner_dm_only(tmp_path):
    (tmp_path / "SOUL.md").write_text("---\nname: Dom\n---\nSoul.\n")
    (tmp_path / "memory").mkdir()
    (tmp_path / "memory/MEMORY.md").write_text(
        "- Global fact\n- Durian secret {chat -1001}\n- Other secret {chat -2002}\n"
    )
    (tmp_path / "memory/HABITS.md").write_text("")
    home = Home(tmp_path)

    durian = build_messages(home, "group", -1001, [], "<chat_window/>", "note")
    other = build_messages(home, "group", -2002, [], "<chat_window/>", "note")
    owner = build_messages(home, "owner_dm", 111, [], "<chat_window/>", "note")

    # Shared system prefix stays identical across chats (cache-stable)
    assert durian[0] == other[0] == owner[0]
    assert "Durian secret" not in durian[0]["content"]
    # Per-chat user message surfaces the matching chat-tagged line
    assert "Durian secret" in durian[1]["content"] and "Other secret" not in durian[1]["content"]
    assert "Other secret" in other[1]["content"] and "Durian secret" not in other[1]["content"]
    assert "Durian secret" in owner[1]["content"] and "Other secret" in owner[1]["content"]


TOOLS = [{"type": "function", "function": {"name": "search", "description": "find", "parameters": {"type": "object", "properties": {}}}}]


def test_a_withheld_tools_request_keeps_the_tool_definitions_and_only_forbids_calling_them():
    """The step-limit request dropped the tool definitions, which changes the prefix the signed thinking blocks were made
    against (Anthropic's preserved-thinking prefix checks)."""
    from dom.adapters import WithheldTools

    history = [{"role": "user", "content": "go"}]
    offered = anthropic_api.build_request("claude-sonnet-5-5", history, TOOLS, reasoning_effort="high")
    withheld = anthropic_api.build_request(
        "claude-sonnet-5-5", history, WithheldTools(TOOLS), reasoning_effort="high", tools_off=True)
    assert withheld["tools"] == offered["tools"] and withheld["tool_choice"] == {"type": "none"}
    assert withheld["thinking"] == offered["thinking"] and "tool_choice" not in offered
    # Nothing to withhold when no tool was ever offered
    assert "tool_choice" not in anthropic_api.build_request("claude-sonnet-5-5", history, [], tools_off=True)


async def test_the_final_request_after_the_step_limit_still_carries_the_claude_tools(tmp_path):
    from dom.actions import Actions
    from dom.agent import run_turn
    from dom.store import Store
    from dom.tools import TurnCtx, core_tools

    final = {"no_response": False, "react": None, "bubbles": [{"text": "hey", "reply_to": None, "delete_after": None}]}
    bodies, replies = [], [
        {"content": [{"type": "tool_use", "id": f"t{n}", "name": "search", "input": {"query": "x"}}], "stop_reason": "tool_use"}
        for n in range(2)] + [{"content": [{"type": "text", "text": json.dumps(final)}]}]

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={**replies.pop(0), "usage": {}})

    store = Store(tmp_path, owner_id=1)
    try:
        ctx = TurnCtx(scope="group", chat_id=-1009, sender_id=2, home=Home(tmp_path), store=store, owner_id=1)
        ep = ProviderEndpoint(base_url="https://api.anthropic.com/v1", model="claude-sonnet-5-5", api_key_env="K")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            actions = await run_turn(ChatClient(ep, "k", http), [], core_tools(), ctx, max_steps=2)
    finally:
        store.close()
    assert isinstance(actions, Actions) and actions.bubbles[0].text == "hey"
    assert all("tool_choice" not in body for body in bodies[:2])
    assert bodies[2]["tool_choice"] == {"type": "none"}
    assert bodies[2]["tools"] == bodies[0]["tools"]
