"""Cross-provider mid-tool-loop failover tests via `FallbackClient`, real adapters, and `run_turn`.

Uses synthetic mocked HTTP only (`httpx.MockTransport`), no live endpoints or real data, and reuses backend
definitions and response builders from `tests/test_cross_provider_contract.py`.
"""

from __future__ import annotations

import json
from urllib.parse import urlsplit

import httpx
import pytest

from dom import adapters
from dom.actions import Actions, Bubble, requested_actions
from dom.agent import run_turn
from dom.config import ProviderEndpoint
from dom.llm import ChatClient, FallbackClient
from dom.tools import REMIND_REQUEST, core_tools
from test_cross_provider_contract import (
    BACKENDS,
    REMIND_ARGS,
    REMIND_PROMPT,
    REMIND_REPLY,
    Backend,
    _compact,
    _owner_ctx,
    _text_response,
    _tool_response,
)

_BY_NAME = {b.name: b for b in BACKENDS}


async def _nosleep(_: float) -> None:
    return None


class _RoutedTransport:
    """Dispatches mocked HTTP responses (or transport errors) by provider host."""

    def __init__(self, queues: dict[str, list[httpx.Response | Exception]]):
        self._by_host: dict[str, list[httpx.Response | Exception]] = {}
        self._name_by_host: dict[str, str] = {}
        for name, items in queues.items():
            host = urlsplit(_BY_NAME[name].base_url).hostname
            assert host is not None
            self._by_host[host] = list(items)
            self._name_by_host[host] = name
        self.calls: list[tuple[str, httpx.Request, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        name = self._name_by_host[host]
        queue = self._by_host[host]
        assert queue, f"unexpected extra request to {name} ({request.url})"
        body = json.loads(request.content)
        self.calls.append((name, request, body))
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def calls_for(self, name: str) -> list[tuple[httpx.Request, dict]]:
        return [(req, body) for n, req, body in self.calls if n == name]

    def remaining(self) -> int:
        return sum(len(q) for q in self._by_host.values())


def _chat_client(backend: Backend, http: httpx.AsyncClient) -> ChatClient:
    endpoint = ProviderEndpoint(
        base_url=backend.base_url,
        model=backend.model,
        api_key_env=backend.api_key_env,
        reasoning_effort=backend.effort,
    )
    return ChatClient(endpoint, backend.api_key, http, sleep=_nosleep)


def _assert_clean_for_target(target: Backend, body: dict, *, forbidden: tuple[str, ...] = ()) -> None:
    serialized = json.dumps(body)
    for key in adapters.PRIVATE_MESSAGE_KEYS:
        assert f'"{key}"' not in serialized, f"private key {key} leaked to {target.name}"
    for leak in forbidden:
        assert leak not in serialized, f"primary secret {leak!r} leaked to {target.name}"

    if target.anthropic:
        for key in adapters.REASONING_MESSAGE_KEYS:
            assert f'"{key}"' not in serialized, f"foreign reasoning key {key} leaked to anthropic"
        return

    foreign_keys: tuple[str, ...] = {
        "openai": adapters.REASONING_MESSAGE_KEYS,
        "openrouter": ("reasoning_content",),
        "deepseek": ("reasoning", "reasoning_details"),
        "local_sse": ("reasoning_details",),
    }[target.name]
    for msg in body["messages"]:
        for key in foreign_keys:
            assert key not in msg, f"foreign key {key} leaked to {target.name}"


def _extract_paired_receipt(target: Backend, body: dict, call_id: str) -> tuple[dict, dict]:
    """Return `(assistant_message, receipt_dict)` and verify paired tool IDs on target wire format."""
    if target.anthropic:
        assistant_msg = next(m for m in body["messages"] if m["role"] == "assistant")
        tool_uses = [b for b in assistant_msg["content"] if b.get("type") == "tool_use"]
        assert len(tool_uses) == 1 and tool_uses[0]["id"] == call_id
        assert tool_uses[0]["name"] == "remind" and tool_uses[0]["input"] == REMIND_ARGS
        tool_results = [
            b
            for m in body["messages"]
            if m["role"] == "user" and isinstance(m.get("content"), list)
            for b in m["content"]
            if isinstance(b, dict) and b.get("type") == "tool_result"
        ]
        assert len(tool_results) == 1 and tool_results[0]["tool_use_id"] == call_id
        return assistant_msg, json.loads(tool_results[0]["content"])

    assistant_msg = next(m for m in body["messages"] if m["role"] == "assistant")
    assert len(assistant_msg["tool_calls"]) == 1
    assert assistant_msg["tool_calls"][0]["id"] == call_id
    assert assistant_msg["tool_calls"][0]["function"]["name"] == "remind"
    tool_msgs = [m for m in body["messages"] if m["role"] == "tool"]
    assert len(tool_msgs) == 1 and tool_msgs[0]["tool_call_id"] == call_id
    return assistant_msg, json.loads(tool_msgs[0]["content"])


def _openrouter_tool_with_details(call_id: str, sentinel: str) -> httpx.Response:
    return httpx.Response(200, json={
        "choices": [{
            "index": 0,
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "content": None,
                "reasoning": sentinel,
                "reasoning_details": [{"type": "reasoning.encrypted", "data": f"opaque_{sentinel}"}],
                "tool_calls": [{
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "remind", "arguments": json.dumps(REMIND_ARGS)},
                }],
            },
        }],
    })


@pytest.mark.parametrize(
    "primary_name, fallback_name, fail_mode",
    [
        ("anthropic", "openai", "http_503"),
        ("openai", "anthropic", "timeout"),
        ("openrouter", "deepseek", "http_502"),
        ("deepseek", "anthropic", "timeout"),
    ],
)
async def test_failover_after_completed_create_preserves_id_and_receipt_without_replay(
    make_app, primary_name: str, fallback_name: str, fail_mode: str,
):
    app = make_app()
    primary = _BY_NAME[primary_name]
    fallback = _BY_NAME[fallback_name]
    call_id = f"call_{primary_name}_to_{fallback_name}"
    sentinel = f"PRIMARY_SECRET_{primary_name}"
    sig = f"sig_{primary_name}_hidden"

    if primary_name == "openrouter":
        round1 = _openrouter_tool_with_details(call_id, sentinel)
    else:
        round1 = _tool_response(
            primary,
            call_id=call_id,
            name="remind",
            raw_arguments=json.dumps(REMIND_ARGS),
            parsed_arguments=REMIND_ARGS,
            reasoning=sentinel,
            signature=sig,
        )

    if fail_mode == "timeout":
        primary_failures: list[httpx.Response | Exception] = [httpx.ReadTimeout("simulated stall")]
    else:
        status = int(fail_mode.split("_")[1])
        # Default ChatClient retry schedule makes 3 attempts before failing over.
        primary_failures = [httpx.Response(status, json={"error": "temporary"}) for _ in range(3)]

    transport = _RoutedTransport({
        primary_name: [round1, *primary_failures],
        fallback_name: [_text_response(fallback, _compact(REMIND_REPLY))],
    })

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        client = FallbackClient(_chat_client(primary, http), _chat_client(fallback, http))
        actions = await run_turn(
            client,
            [
                {"role": "system", "content": "Be brief."},
                {"role": "user", "content": REMIND_PROMPT, "cache_plan": {"cuts": [10], "marks": [10]}},
            ],
            core_tools(),
            _owner_ctx(app, REMIND_PROMPT),
            requested=requested_actions(REMIND_PROMPT),
            required_tool=("remind", REMIND_REQUEST),
            keep_word=True,
        )

    assert actions == Actions(bubbles=[Bubble(text=REMIND_REPLY)])
    assert sentinel not in json.dumps(actions.model_dump(mode="json"))
    assert sig not in json.dumps(actions.model_dump(mode="json"))
    assert client.last_model == fallback.model
    assert client.last_fallback_at is not None
    assert transport.remaining() == 0

    active = await app.dispatch.reminders.active()
    all_rows = await app.dispatch.reminders.list_all()
    assert len(active) == 1 and len(all_rows) == 1
    assert active[0]["text"] == "Water the fern"

    assert len(transport.calls_for(primary_name)) == 1 + len(primary_failures)
    fb_calls = transport.calls_for(fallback_name)
    assert len(fb_calls) == 1
    _, fb_body = fb_calls[0]

    forbidden = (sentinel, sig, f"opaque_{sentinel}")
    _assert_clean_for_target(fallback, fb_body, forbidden=forbidden)
    assistant_msg, receipt = _extract_paired_receipt(fallback, fb_body, call_id)
    assert receipt["action"] == "create"
    assert receipt["id"] == active[0]["public_id"]

    if fallback_name == "deepseek":
        # OpenRouter `reasoning` + `reasoning_details` were dropped; DeepSeek fills its required empty slot.
        assert "reasoning" not in assistant_msg
        assert "reasoning_details" not in assistant_msg
        assert assistant_msg.get("reasoning_content") == ""


@pytest.mark.parametrize(
    "primary_name, fallback_name",
    [
        ("openai", "anthropic"),
        ("anthropic", "openai"),
        ("local_sse", "openai"),
    ],
)
async def test_failover_after_truncated_tool_call_creates_exactly_one_row(
    make_app, primary_name: str, fallback_name: str,
):
    app = make_app()
    primary = _BY_NAME[primary_name]
    fallback = _BY_NAME[fallback_name]
    truncated_id = f"call_trunc_{primary_name}"
    fallback_id = f"call_ok_{fallback_name}"
    sentinel = f"TRUNC_SECRET_{primary_name}"

    transport = _RoutedTransport({
        primary_name: [
            _tool_response(
                primary,
                call_id=truncated_id,
                name="remind",
                raw_arguments=json.dumps(REMIND_ARGS),
                parsed_arguments=REMIND_ARGS,
                reasoning=sentinel,
                finish="length",
            ),
            # FallbackClient.complete starts at start=0 on every tool-loop round, so round 2 hits primary again.
            httpx.ReadTimeout("primary still unavailable"),
        ],
        fallback_name: [
            _tool_response(
                fallback,
                call_id=fallback_id,
                name="remind",
                raw_arguments=json.dumps(REMIND_ARGS),
                parsed_arguments=REMIND_ARGS,
            ),
            _text_response(fallback, _compact(REMIND_REPLY)),
        ],
    })

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        client = FallbackClient(_chat_client(primary, http), _chat_client(fallback, http))
        actions = await run_turn(
            client,
            [
                {"role": "system", "content": "Be brief."},
                {"role": "user", "content": REMIND_PROMPT, "cache_plan": {"cuts": [10], "marks": [10]}},
            ],
            core_tools(),
            _owner_ctx(app, REMIND_PROMPT),
            requested=requested_actions(REMIND_PROMPT),
            required_tool=("remind", REMIND_REQUEST),
            keep_word=True,
        )

    assert actions == Actions(bubbles=[Bubble(text=REMIND_REPLY)])
    assert client.last_model == fallback.model
    assert client.last_fallback_at is not None
    assert transport.remaining() == 0

    active = await app.dispatch.reminders.active()
    all_rows = await app.dispatch.reminders.list_all()
    assert len(active) == 1 and len(all_rows) == 1
    assert active[0]["text"] == "Water the fern"

    # Round 1 truncated without retrying primary; round 2 hits primary once (start=0) before failing back over.
    assert len(transport.calls_for(primary_name)) == 2
    fb_calls = transport.calls_for(fallback_name)
    assert len(fb_calls) == 2

    _, fb_round1 = fb_calls[0]
    _assert_clean_for_target(fallback, fb_round1, forbidden=(truncated_id, sentinel))

    # Even the round-2 attempt against primary must not receive fallback private keys.
    _, primary_round2 = transport.calls_for(primary_name)[1]
    _assert_clean_for_target(primary, primary_round2, forbidden=(truncated_id, sentinel))

    _, fb_round2 = fb_calls[1]
    _assert_clean_for_target(fallback, fb_round2, forbidden=(truncated_id, sentinel))
    _, receipt = _extract_paired_receipt(fallback, fb_round2, fallback_id)
    assert receipt["action"] == "create"
    assert receipt["id"] == active[0]["public_id"]
