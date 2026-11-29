"""The generic OpenAI-compatible adapter (the home lab) streams its chat calls, with a deadline for the first event and
for each gap after it. Every stall fails over like a transport error."""

import asyncio
import json

import httpx
import pytest

from dom import llm, turn_log
from dom.config import ModelEndpoint
from dom.llm import ChatClient, FallbackClient

OK = {"choices": [{"message": {"role": "assistant", "content": "hi"}}]}
USAGE = {"prompt_tokens": 900, "completion_tokens": 3, "prompt_tokens_details": {"cached_tokens": 800}}


def chunk(delta=None, finish=None, **extra):
    return {"choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}], **extra}


def sse(*events, done=True):
    lines = [f"data: {json.dumps(event)}\n\n" if isinstance(event, dict) else event for event in events]
    return [*lines, "data: [DONE]\n\n"] if done else lines


class Stream(httpx.AsyncByteStream):
    """Pieces of an event stream, with a pause (seconds, or forever) before each piece that names one."""

    def __init__(self, pieces, pauses=None):
        self.pieces, self.pauses = pieces, pauses or {}

    async def __aiter__(self):
        for index, piece in enumerate(self.pieces):
            if (pause := self.pauses.get(index)) is not None:
                await asyncio.sleep(pause)
            yield piece.encode()


def streaming(pieces, pauses=None, status=200):
    return httpx.Response(status, headers={"content-type": "text/event-stream"}, stream=Stream(pieces, pauses))


def client(handler, name="home", usage=None):
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    endpoint = ModelEndpoint(base_url=f"http://{name}/v1", model=name, api_key_env=None)
    return ChatClient(endpoint, None, http, sleep=_nosleep, usage=usage)


async def _nosleep(_):
    return None


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(llm, "FIRST_BYTE_RANGE", (0.1, 0.1))
    monkeypatch.setattr(llm, "CHUNK_GAP_SECONDS", 0.1)


async def traced(coro_fn):
    trace = turn_log.TurnTrace()
    with turn_log.track(trace):
        result = await coro_fn()
    return result, trace


async def test_a_stream_gives_the_message_the_plain_body_would():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return streaming(sse(
            chunk({"role": "assistant", "content": ""}), chunk({"content": "h"}), chunk({"content": "i"}),
            chunk(finish="stop"), {"choices": [], "usage": USAGE},
        ))

    reply = await client(handler).complete([{"role": "user", "content": "yo"}], [])
    assert reply == {"role": "assistant", "content": "hi"}
    assert reply["content"] == OK["choices"][0]["message"]["content"]
    assert seen[0]["stream"] is True and seen[0]["stream_options"] == {"include_usage": True}


async def test_tool_call_deltas_split_across_chunks_assemble():
    def handler(request):
        return streaming(sse(
            chunk({"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "remi", "arguments": ""}}]}),
            chunk({"tool_calls": [{"index": 0, "function": {"name": "nd", "arguments": '{"when": "to'}}]}),
            chunk({"tool_calls": [{"index": 1, "id": "c2", "function": {"name": "note", "arguments": "{}"}}]}),
            chunk({"tool_calls": [{"index": 0, "function": {"arguments": 'morrow"}'}}]}),
            chunk(finish="tool_calls"),
        ))

    reply = await client(handler).complete([], [])
    assert reply["content"] is None
    assert [(call["id"], call["function"]["name"], call["function"]["arguments"]) for call in reply["tool_calls"]] == [
        ("c1", "remind", '{"when": "tomorrow"}'), ("c2", "note", "{}"),
    ]


async def test_usage_with_cached_tokens_and_the_first_byte_reach_the_trace_and_the_recorder():
    recorded = []

    class Recorder:
        async def record_response(self, response, *args, **kwargs):
            recorded.append(response.json()["usage"])

    def handler(request):
        return streaming(sse(chunk({"content": "hi"}), chunk(finish="stop"), {"choices": [], "usage": USAGE}), {0: 0.02})

    _, trace = await traced(lambda: client(handler, usage=Recorder()).complete([{"role": "user", "content": "yo"}], []))
    assert recorded == [USAGE]
    [call] = trace.model_calls
    assert (call.input_tokens, call.cached_tokens, call.output_tokens) == (900, 800, 3)
    assert call.first_byte_ms is not None and call.first_byte_ms >= 20 and call.deadline is None


async def test_a_silent_server_fails_over_at_the_first_byte_deadline(quick):
    calls = []

    def handler(request):
        calls.append(request.url.host)
        if request.url.host == "home":
            return streaming(sse(chunk({"content": "late"}), chunk(finish="stop")), {0: 5})
        return httpx.Response(200, json=OK)

    async def ask():
        return await FallbackClient(client(handler, "home"), client(handler, "cloud")).complete([], [])

    reply, trace = await traced(ask)
    assert reply["content"] == "hi" and calls == ["home", "cloud"]
    assert trace.model_calls[0].deadline == "first_byte" and trace.model_calls[0].status == "ReadTimeout"


async def test_a_server_that_never_answers_the_request_fails_at_the_first_byte_deadline(quick):
    async def handler(request):
        await asyncio.sleep(5)

    async def ask():
        with pytest.raises(httpx.ReadTimeout):
            await client(handler).complete([], [])

    _, trace = await traced(ask)
    assert trace.model_calls[0].deadline == "first_byte"


async def test_a_stall_mid_stream_fails_over_at_the_chunk_gap(quick):
    def handler(request):
        if request.url.host == "home":
            return streaming(sse(chunk({"content": "hel"}), chunk({"content": "lo"}), chunk(finish="stop")), {1: 5})
        return httpx.Response(200, json=OK)

    async def ask():
        return await FallbackClient(client(handler, "home"), client(handler, "cloud")).complete([], [])

    reply, trace = await traced(ask)
    assert reply["content"] == "hi"
    first = trace.model_calls[0]
    assert first.deadline == "between_chunks" and first.first_byte_ms is not None


async def test_a_slow_trickle_stops_at_the_overall_timeout(quick):
    def handler(request):
        pieces = sse(*[chunk({"content": "x"}) for _ in range(40)], chunk(finish="stop"))
        return streaming(pieces, {index: 0.04 for index in range(len(pieces))})

    async def ask():
        with pytest.raises(httpx.ReadTimeout):
            await client(handler).complete([], [], timeout=0.3)

    _, trace = await traced(ask)
    assert trace.model_calls[0].deadline == "overall"


@pytest.mark.parametrize("pieces", [
    sse(chunk({"content": "hi"}), "data: {not json\n\n"),
    sse(chunk({"content": "hi"})),  # ended before a finish reason
    sse({"error": {"message": "out of memory"}}),
    sse(chunk({"tool_calls": [{"id": "c1", "function": {"name": "x"}}]}), chunk(finish="tool_calls")),  # no index
], ids=["bad-json", "never-finished", "error-event", "tool-call-out-of-shape"])
async def test_a_malformed_stream_fails_over_instead_of_crashing(pieces):
    def handler(request):
        if request.url.host == "home":
            return streaming(pieces)
        return httpx.Response(200, json=OK)

    reply = await FallbackClient(client(handler, "home"), client(handler, "cloud")).complete([], [])
    assert reply["content"] == "hi"


async def test_a_server_that_ignores_stream_is_read_as_a_plain_body():
    reply = await client(lambda request: httpx.Response(200, json=OK)).complete([], [])
    assert reply["content"] == "hi"


async def test_an_error_status_keeps_its_retry_and_failover_policy():
    calls = []

    def handler(request):
        calls.append(request.url.host)
        if request.url.host == "home":
            return streaming(["upstream down"], status=503)
        return httpx.Response(200, json=OK)

    reply = await FallbackClient(client(handler, "home"), client(handler, "cloud")).complete([], [])
    assert reply["content"] == "hi" and calls == ["home", "home", "home", "cloud"]


async def test_only_the_generic_adapter_streams():
    bodies = {}

    def handler(request):
        bodies[request.url.host] = json.loads(request.content)
        return httpx.Response(200, json=OK)

    for host in ("openrouter.ai", "api.deepseek.com", "api.openai.com"):
        endpoint = ModelEndpoint(base_url=f"https://{host}/v1", model="m", api_key_env=None)
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        await ChatClient(endpoint, None, http, sleep=_nosleep).complete([], [])
    assert bodies and all("stream" not in body for body in bodies.values())


async def test_the_first_byte_deadline_follows_the_prompt_size():
    assert llm.first_byte_deadline(0) == 20  # floor
    assert llm.first_byte_deadline(10_000) == pytest.approx(30)
    assert llm.first_byte_deadline(1_000_000) == 60  # ceiling
