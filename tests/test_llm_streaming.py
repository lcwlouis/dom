"""The generic OpenAI-compatible adapter (the home lab) streams its chat calls, with a deadline for the first event and
for each gap after it. Every stall fails over like a transport error."""

import asyncio
import json

import httpx
import pytest

from dom import llm, turn_log
from dom.adapters import WithheldTools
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


def client(handler, name="home", usage=None, *, model=None, stream_draft_page=None):
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    endpoint = ModelEndpoint(base_url=f"http://{name}/v1", model=model or name, api_key_env=None)
    return ChatClient(endpoint, None, http, sleep=_nosleep, usage=usage, stream_draft_page=stream_draft_page)


async def _nosleep(_):
    return None


@pytest.fixture(autouse=True)
def every_server_starts_unknown(monkeypatch):
    monkeypatch.setattr(llm, "IGNORES_NO_TOOLS", set())


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(llm, "FIRST_BYTE_RANGE", (0.1, 0.1))
    monkeypatch.setattr(llm, "CHUNK_GAP_SECONDS", 0.1)


@pytest.fixture
def quick_gap(monkeypatch):
    """Only the gap between chunks is short: a busy machine can take 0.1 seconds to begin."""
    monkeypatch.setattr(llm, "FIRST_BYTE_RANGE", (5, 5))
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


async def test_a_stall_mid_stream_fails_over_at_the_chunk_gap(quick_gap):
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


async def test_keep_alive_comments_and_blank_lines_do_not_renew_the_chunk_gap(quick_gap):
    """A stalled server that keeps sending SSE comments (`: ping`) and blank lines is still stalled: the gap runs from
    the last event, so it fails over at the deadline instead of waiting for the overall one."""
    def handler(request):
        if request.url.host == "home":
            pings = [": ping\n\n", "\n"] * 20
            return streaming([*sse(chunk({"content": "hel"}), done=False), *pings], {index: 0.04 for index in range(1, 42)})
        return httpx.Response(200, json=OK)

    async def ask():
        return await FallbackClient(client(handler, "home"), client(handler, "cloud")).complete([], [])

    reply, trace = await traced(ask)
    assert reply["content"] == "hi"
    first = trace.model_calls[0]
    assert first.deadline == "between_chunks" and first.status == "ReadTimeout"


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
    sse({"choices": 5}, chunk(finish="stop")),  # a malformed `choices` field
    sse({"choices": "oops"}, chunk(finish="stop")),
    sse({"choices": [{"index": 0, "delta": 7}]}, chunk(finish="stop")),
    sse(chunk({"content": "hi"}), {"choices": 0}, chunk(finish="stop")),  # review #155: a falsy non-list after text
    sse(chunk({"content": "hi"}), chunk({"tool_calls": [{"index": 0, "function": "x"}]}), chunk(finish="tool_calls")),
    sse(chunk({"content": "hi"}), chunk({"tool_calls": {"index": 0}}), chunk(finish="tool_calls")),
], ids=["bad-json", "never-finished", "error-event", "tool-call-out-of-shape", "choices-number", "choices-string",
        "delta-number", "choices-zero-after-text", "function-string", "tool-calls-object"])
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


# The stream a real vLLM 0.31 home-lab server sends: the newer `reasoning` key, a finish chunk, a usage chunk with an
# empty `choices`, then [DONE]. Its JSON has a space after each colon.
VLLM_CACHED = {"prompt_tokens": 1200, "completion_tokens": 9, "total_tokens": 1209, "prompt_tokens_details": {"cached_tokens": 1024}}
VLLM_STREAM = [
    'data: {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "m", "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": null}]}\n\n',
    'data: {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "m", "choices": [{"index": 0, "delta": {"reasoning": "The user"}, "finish_reason": null}]}\n\n',
    'data: {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "m", "choices": [{"index": 0, "delta": {"reasoning": " says hi."}, "finish_reason": null}]}\n\n',
    'data: {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "m", "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": null}]}\n\n',
    'data: {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "m", "choices": [{"index": 0, "delta": {"content": " there"}, "finish_reason": null}]}\n\n',
    'data: {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "m", "choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": "stop"}]}\n\n',
    f'data: {{"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "m", "choices": [], "usage": {json.dumps(VLLM_CACHED)}}}\n\n',
    "data: [DONE]\n\n",
]


async def test_a_vllm_stream_assembles_with_its_reasoning_and_cached_tokens():
    recorded = []

    class Recorder:
        async def record_response(self, response, *args, **kwargs):
            recorded.append(response.json()["usage"])

    reply, trace = await traced(lambda: client(lambda request: streaming(VLLM_STREAM), usage=Recorder()).complete([], []))
    assert reply == {"role": "assistant", "content": "hi there", "reasoning_content": "The user says hi."}
    assert recorded == [VLLM_CACHED]
    assert trace.model_calls[0].cached_tokens == 1024 and trace.model_calls[0].deadline is None


async def test_a_later_tool_call_delta_with_an_empty_id_keeps_the_id():
    def handler(request):
        return streaming(sse(
            chunk({"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "note", "arguments": ""}}]}),
            chunk({"tool_calls": [{"index": 0, "id": "", "function": {"arguments": "{}"}}]}),
            chunk(finish="tool_calls"),
        ))

    reply = await client(handler).complete([], [])
    assert reply["tool_calls"][0]["id"] == "c1"


# --- only the home lab streams ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("base_url, streams", [
    ("http://home/v1", True), ("http://192.168." "1.20:8000/v1", True), ("http://127.0.0.1:8000/v1", True),
    ("https://llm.lab." "local/v1", True),
    ("https://api.groq.com/openai/v1", False), ("https://api.mistral.ai/v1", False),
    ("https://api.together.xyz/v1", False), ("https://generativelanguage.googleapis.com/v1beta/openai", False),
], ids=lambda value: str(value))
async def test_only_a_local_generic_endpoint_streams(base_url, streams):
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return streaming(sse(chunk({"content": "hi"}), chunk(finish="stop"))) if streams else httpx.Response(200, json=OK)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    endpoint = ModelEndpoint(base_url=base_url, model="m", api_key_env=None)
    reply = await ChatClient(endpoint, None, http, sleep=_nosleep).complete([], [])
    assert reply["content"] == "hi"
    assert ("stream" in seen[0]) is streams and ("stream_options" in seen[0]) is streams


async def test_a_hosted_generic_endpoint_keeps_the_overall_deadline_not_the_first_byte_one(monkeypatch):
    monkeypatch.setattr(llm, "FIRST_BYTE_RANGE", (0.05, 0.05))

    async def handler(request):
        await asyncio.sleep(0.2)  # slower than a home-lab first-byte deadline, well inside the call's own limit
        return httpx.Response(200, json=OK)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    endpoint = ModelEndpoint(base_url="https://api.groq.com/openai/v1", model="m", api_key_env=None)
    assert (await ChatClient(endpoint, None, http, sleep=_nosleep).complete([], []))["content"] == "hi"


# --- the gap clock starts with the first token -----------------------------------------------------------------------

async def test_a_role_only_chunk_does_not_start_the_gap_clock(quick, monkeypatch):
    monkeypatch.setattr(llm, "FIRST_BYTE_RANGE", (0.5, 0.5))  # prefill may take 0.25 s here; a gap may not
    monkeypatch.setattr(llm, "CHUNK_GAP_SECONDS", 0.1)

    def handler(request):
        pieces = sse(chunk({"role": "assistant", "content": ""}), chunk({"content": "hi"}), chunk(finish="stop"))
        return streaming(pieces, {1: 0.25})

    reply, trace = await traced(lambda: client(handler).complete([], []))
    assert reply["content"] == "hi" and trace.model_calls[0].deadline is None
    assert trace.model_calls[0].first_byte_ms >= 250  # the wait for the first token, not the first event


async def test_prefill_longer_than_the_first_byte_deadline_after_a_role_chunk_fails_at_first_byte(quick):
    def handler(request):
        return streaming(sse(chunk({"role": "assistant", "content": ""}), chunk({"content": "hi"}), chunk(finish="stop")), {1: 5})

    async def ask():
        with pytest.raises(httpx.ReadTimeout):
            await client(handler).complete([], [])

    _, trace = await traced(ask)
    assert trace.model_calls[0].deadline == "first_byte"


@pytest.mark.parametrize("delta", [{"reasoning": "hm"}, {"reasoning_content": "hm"}, {"content": "x"},
                                   {"tool_calls": [{"index": 0, "id": "c", "function": {"name": "n", "arguments": ""}}]}])
async def test_any_content_reasoning_or_tool_call_starts_the_gap_clock(quick_gap, delta):
    def handler(request):
        return streaming(sse(chunk(delta), chunk({"content": "late"}), chunk(finish="stop")), {1: 5})

    async def ask():
        with pytest.raises(httpx.ReadTimeout):
            await client(handler).complete([], [])

    _, trace = await traced(ask)
    assert trace.model_calls[0].deadline == "between_chunks"


# --- a plain body, a cancelled turn, and usage that arrived before a failure ----------------------------------------

async def test_a_plain_body_is_read_under_the_overall_deadline_not_the_first_byte_one(monkeypatch):
    monkeypatch.setattr(llm, "FIRST_BYTE_RANGE", (0.05, 0.05))

    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            await asyncio.sleep(0.2)
            yield json.dumps(OK).encode()

    def handler(request):
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=SlowBody())

    reply = await client(handler).complete([], [], timeout=5)
    assert reply["content"] == "hi"


async def test_a_superseded_turn_cancelling_mid_stream_closes_the_connection():
    closed, started = asyncio.Event(), asyncio.Event()

    class Hanging(Stream):
        async def __aiter__(self):
            yield sse(chunk({"content": "hel"}))[0].encode()
            started.set()
            await asyncio.sleep(30)

        async def aclose(self):
            closed.set()

    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Hanging([]))

    task = asyncio.create_task(client(handler).complete([], []))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set()


@pytest.mark.parametrize("failure", ["unfinished", "malformed", "error"])
async def test_usage_is_recorded_when_a_stream_fails_after_its_usage_chunk(quick, failure):
    recorded = []

    class Recorder:
        async def record_response(self, response, *args, **kwargs):
            recorded.append(None if response is None else response.json()["usage"])

    def handler(request):
        events = sse(chunk({"content": "hi"}), chunk(finish="stop"), {"choices": [], "usage": USAGE}, done=False)
        if failure == "malformed":
            return streaming([*events, "data: {not json\n\n"])
        if failure == "error":
            return streaming([*events, *sse({"error": {"message": "worker stopped"}})])
        return streaming(sse(chunk({"content": "hi"}), {"usage": USAGE}), {2: 5})

    with pytest.raises(httpx.TransportError):
        await client(handler, usage=Recorder()).complete([], [])
    assert recorded == [USAGE]


@pytest.mark.parametrize("failure", ["deadline", "transport"])
async def test_complete_stream_without_done_keeps_primary_and_accounts_once(quick, failure):
    recorded, attempts = [], []

    class Recorder:
        async def record_response(self, response, *args, **kwargs):
            recorded.append(response.json())

    class Tail(Stream):
        async def __aiter__(self):
            async for piece in super().__aiter__():
                yield piece
            if failure == "transport":
                raise httpx.ReadTimeout("idle after usage")
            await asyncio.Event().wait()

    def handler(request):
        attempts.append(request.url.host)
        if request.url.host != "home":
            return httpx.Response(200, json=OK)
        events = sse(chunk({"content": "finished locally"}), chunk(finish="stop"),
                     {"choices": [], "usage": USAGE}, done=False)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Tail(events))

    route = FallbackClient(client(handler, usage=Recorder()), client(handler, "cloud"))
    reply, trace = await traced(lambda: route.complete([], []))
    assert attempts == ["home"]
    assert reply["content"] == "finished locally"
    [response] = recorded
    assert response["usage"] == USAGE and response["choices"][0]["message"] == reply
    [call] = trace.model_calls
    assert call.deadline is None and call.input_tokens == 900 and call.output_tokens == 3


async def test_no_truncated_tool_calls_accepted_at_a_stalled_trailer(quick):
    from dom.config import TruncatedToolCallsError

    events = sse(chunk({"tool_calls": [{"index": 0, "id": "a", "function": {"name": "x", "arguments": "{"}}]}),
                 chunk(finish="length"), {"usage": USAGE})
    with pytest.raises(TruncatedToolCallsError):
        await client(lambda _: streaming(events, {3: 5})).complete([], [])


@pytest.mark.parametrize("empty", [chunk({}), {"choices": []}, chunk({"role": "assistant"}), {"usage": {}}])
async def test_json_keepalives_cannot_renew_a_stalled_stream(monkeypatch, empty):
    clock = [0.0]
    monkeypatch.setattr(llm, "monotonic", lambda: clock[0])

    class Timed(Stream):
        async def __aiter__(self):
            async for piece in super().__aiter__():
                clock[0] += 8
                yield piece

    events = sse(chunk({"content": "partial"}), empty, empty, empty, chunk(finish="stop"))

    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Timed(events))

    with pytest.raises(httpx.ReadTimeout, match="between chunks"):
        await client(handler).complete([], [])


@pytest.mark.parametrize("tail", [
    [chunk(finish="stop")],
    [{"usage": USAGE}, chunk(finish="stop")],
    [chunk(finish="stop"), {"usage": {}}],
    [{"choices": [{"index": 1, "finish_reason": "stop"}]}, {"usage": USAGE}],
])
async def test_a_trailer_stall_needs_the_primary_finish_and_final_usage(quick, tail):
    events = sse(chunk({"content": "partial"}), *tail)
    with pytest.raises(httpx.ReadTimeout):
        await client(lambda _: streaming(events, {len(events) - 1: 5})).complete([], [])


async def test_cancel_after_usage_still_closes_the_stream_without_delivering():
    waiting, closed = asyncio.Event(), asyncio.Event()

    class Tail(httpx.AsyncByteStream):
        async def __aiter__(self):
            for item in sse(chunk({"content": "local"}), chunk(finish="stop", usage=USAGE), done=False):
                yield item.encode()
            waiting.set()
            await asyncio.Event().wait()

        async def aclose(self):
            closed.set()

    def serve(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Tail())

    task = asyncio.create_task(client(serve).complete([], []))
    await asyncio.wait_for(waiting.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set()


def test_streamed_money_example_is_a_complete_page_with_one_shared_row_schema():
    from dom.plugins.draft_stream import streamable
    from dom.plugins.tools import DRAFT_PLUGIN_TOOL, draft_page_spec

    original = DRAFT_PLUGIN_TOOL.openai_schema()
    page = original["function"]["parameters"]["properties"]["page"]
    text = streamable(original)["function"]["parameters"]["properties"]["page"]["description"]
    description, sample = text.split("Complete money page example: ")
    assert description.count("Only for list_total. Omit input entirely on other pages.") == 1
    assert all(f'"{key}"' in description for key in page["properties"])
    records = draft_page_spec(json.loads(sample))["records"]
    assert records["fields"] == ["item", "amount"] and records["list_total"] == "amount"
    assert records["reject"][0]["values"] == ["", "2.40"]
    # An edit-only addition in the offered schema must never disappear into a shorthand.
    changed = json.loads(json.dumps(original))
    props = changed["function"]["parameters"]["properties"]["page"]["properties"]
    props["records"]["properties"]["edit"]["description"] = "edit-specific rule"
    assert "edit-specific rule" in streamable(changed)["function"]["parameters"]["properties"]["page"]["description"]


@pytest.mark.parametrize("tail", ["", "}"])
async def test_local_draft_streams_the_page_and_restores_it_before_the_tool_runs(tail):
    from dom.plugins.tools import DRAFT_PLUGIN_TOOL, draft_page_spec

    tools = [DRAFT_PLUGIN_TOOL.openai_schema(), {"type": "function", "function": {"name": "another"}}]
    original = json.loads(json.dumps(tools))
    page = {"scope": "group", "shared_state": True, "records": {
        "fields": ["product", "price"], "list_total": "price",
        "create": {"input": ["Ink", "2.10"], "values": ["Ink", "210"], "row": "Ink 2.10"},
        "edit": {"input": ["Ink", "2.20"], "values": ["Ink", "220"], "row": "Ink 2.20"},
        "other": {"input": ["Pen", "3.00"], "values": ["Pen", "300"], "row": "Pen 3.00"},
    }}

    def handler(request):
        draft, other = json.loads(request.content)["tools"]
        props = draft["function"]["parameters"]["properties"]
        # Object parameters are buffered by some local parsers. Only a string emits incremental deltas.
        assert props["page"]["type"] == "string"
        assert "list_total" in props["page"]["description"]
        assert "never quoted JSON" not in props["page"]["description"]
        before = original[0]["function"]["parameters"]["properties"]
        assert props == {**before, "page": props["page"]}
        assert other == original[1]
        args = json.dumps({"name": "ledger", "brief": "A list", "page": json.dumps(page) + tail})
        return streaming(sse(
            chunk({"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "draft_plugin"}}]}),
            *(chunk({"tool_calls": [{"index": 0, "function": {"arguments": args[i:i + 7]}}]})
              for i in range(0, len(args), 7)),
            chunk(finish="tool_calls"),
        ))

    reply = await client(handler, model="Qwen/Qwen3-32B").complete([], tools)
    arguments = json.loads(reply["tool_calls"][0]["function"]["arguments"])
    assert arguments == {"name": "ledger", "brief": "A list", "page": page}
    assert draft_page_spec(arguments["page"])["records"]["edit"]["values"] == ["Ink", "220"]
    assert tools == original
    assert original[0]["function"]["parameters"]["properties"]["page"]["type"] == "object"


@pytest.mark.parametrize("text", [
    "false", "null", "{}", "[]", '{"none":false}', '{"none":true,"scope":"group"}',
    '{"scope":"group","shared_state":true', '{"scope":"group","scope":"owner_dm","shared_state":false}',
    '{"scope":"group","shared_state":false} trailing', '{"scope":"group","shared_state":false,"extra":1}',
])
async def test_invalid_streamed_page_cannot_become_a_no_page_build(text):
    from dom import projects
    from dom.plugins.tools import DRAFT_PLUGIN_TOOL, draft_page_spec

    def handler(request):
        args = json.dumps({"name": "ledger", "brief": "A list", "page": text})
        return streaming(sse(chunk({"tool_calls": [{"index": 0, "function": {
            "name": "draft_plugin", "arguments": args}}]}), chunk(finish="tool_calls")))

    reply = await client(handler, model="Qwen/Qwen3-32B").complete([], [DRAFT_PLUGIN_TOOL.openai_schema()])
    args = json.loads(reply["tool_calls"][0]["function"]["arguments"])
    with pytest.raises(projects.ProjectError):
        draft_page_spec(args.get("page"))


async def test_page_translation_is_only_for_an_offered_local_draft_even_when_stream_is_ignored():
    from dom.plugins.tools import DRAFT_PLUGIN_TOOL

    draft = DRAFT_PLUGIN_TOOL.openai_schema()
    requests = []
    args = json.dumps({"page": '{"none":true}'})

    def handler(request):
        requests.append(json.loads(request.content))
        calls = [{"function": {"name": name, "arguments": args}} for name in ("draft_plugin", "another")]
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "tool_calls": calls}}]})

    local_qwen = await client(handler, model="Qwen/Qwen3-32B").complete([], [draft])
    local_other = await client(handler, model="llama-3.3-70b").complete([], [draft])
    hosted_qwen = await client(handler, "model.example.com", model="Qwen/Qwen3-32B").complete([], [draft])
    withheld = await client(handler, model="Qwen/Qwen3-32B").complete([], WithheldTools([draft]))
    assert requests[0]["tools"][0]["function"]["parameters"]["properties"]["page"]["type"] == "string"
    assert requests[1]["tools"] == [draft] and requests[1]["stream"] is True
    assert requests[2]["tools"] == [draft] and "stream" not in requests[2]
    # Forbidden, but the same definitions: a home server then still knows the start of the prompt.
    assert requests[3]["tools"] == requests[0]["tools"] and requests[3]["tool_choice"] == "none"
    assert "tools" not in requests[4] and "tool_choice" not in requests[4]  # it called one all the same
    assert json.loads(local_qwen["tool_calls"][0]["function"]["arguments"]) == {"page": {"none": True}}
    assert local_qwen["tool_calls"][1]["function"]["arguments"] == args
    assert local_other["tool_calls"][0]["function"]["arguments"] == args
    assert hosted_qwen["tool_calls"][0]["function"]["arguments"] == withheld["tool_calls"][0]["function"]["arguments"] == args


@pytest.mark.parametrize("mode", ["recover", "once", "after_tool", "fallback", "plain_failure"])
async def test_local_tool_stream_recovery_is_bounded(quick, mode):
    seen = []
    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        if request.url.host == "backup":
            return httpx.Response(200, json=OK)
        if len(seen) == 1:
            return streaming(sse(chunk({"content": "checking"}), chunk(finish="stop")), {1: 5})
        if mode == "plain_failure":
            return httpx.Response(503)
        return httpx.Response(200, json=OK)

    local = client(handler)
    chain = FallbackClient(local, client(handler, "backup") if mode == "fallback" else None)
    messages = [{"role": "tool", "content": "done"}] if mode == "after_tool" else [{"role": "user", "content": "check"}]
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]
    if mode in {"once", "after_tool"}:
        with pytest.raises(httpx.ReadTimeout):
            await chain.complete(messages, tools, once=mode == "once")
        assert len(seen) == 1
        return
    if mode == "plain_failure":
        with pytest.raises(httpx.HTTPStatusError):
            await chain.complete(messages, tools)
    else:
        assert (await chain.complete(messages, tools))["content"] == "hi"
    assert len(seen) == 2 and seen[1]["messages"] == seen[0]["messages"]
    assert local.streams and seen[1]["tools"] == tools
    if mode != "fallback":
        assert not seen[1].get("stream")


@pytest.mark.parametrize("started,phase", [(False, "first_byte"), (True, "between_chunks")])
async def test_desktop_stall_is_diagnosable_even_without_a_turn_trace(quick, caplog, started, phase):
    from dom.usage import model_request

    attempts = []

    def handler(request):
        attempts.append(request.url.host)
        if request.url.host == "home":
            return streaming(sse(chunk({"content": "private partial"}), chunk(finish="stop")), {int(started): 5})
        return httpx.Response(200, json=OK)

    async def allowed():
        return True

    with model_request("desktop", 31234, allowed):
        reply = await FallbackClient(client(handler), client(handler, "cloud")).complete(
            [{"role": "user", "content": "private brief"}], [],
        )
    assert reply["content"] == "hi" and attempts == ["home", "cloud"]
    assert f"desktop stream timeout ({phase}," in caplog.text and "elapsed_ms=" in caplog.text
    assert "private" not in caplog.text and "31234" not in caplog.text


@pytest.mark.parametrize("phase", ["headers", "plain", "events"])
async def test_desktop_deadline_records_only_the_stalled_read_and_timings(phase, quick, caplog):
    from dom.usage import model_request

    async def handler(request):
        if phase == "headers":
            await asyncio.Event().wait()
        if phase == "plain":
            return httpx.Response(200, stream=Stream(["hidden text"], {0: 9}))
        return streaming(sse(chunk({"content": "hidden text"}), chunk(finish="stop")), {1: 9})

    async def allowed():
        return True

    with model_request("desktop", 31234, allowed):
        with pytest.raises(httpx.ReadTimeout):
            await client(handler).complete([{"role": "user", "content": "hidden brief"}], [], timeout=0.25, once=True)
    lines = [record.message for record in caplog.records if "desktop stream timeout" in record.message]
    assert len(lines) == 1
    line = lines[0]
    assert f"phase={phase}," in line
    assert "request_bytes=" in line and "limit_ms=" in line and "elapsed_ms=" in line
    if phase == "events":
        assert "events=1," in line and "last_event_gap_ms=none" not in line
    else:
        assert "events=0," in line and "last_event_gap_ms=none" in line
    assert all(secret not in line for secret in ("hidden", "31234", "home", "http"))


async def test_transport_read_timeout_keeps_its_original_failure_and_privacy(caplog):
    from dom.usage import model_request

    def handler(request):
        raise httpx.ReadTimeout("unlogged detail", request=request)

    async def allowed():
        return True

    with model_request("desktop", 31234, allowed):
        with pytest.raises(httpx.ReadTimeout, match="unlogged detail"):
            await client(handler).complete([], [], timeout=10, once=True)
    warning = next(record.message for record in caplog.records if "desktop stream timeout" in record.message)
    assert "(transport, phase=headers," in warning and "unlogged detail" not in warning


TOOL = {"type": "function", "function": {"name": "search", "parameters": {"type": "object", "properties": {}}}}


def answer(text="ok"):
    return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": text}}]})


async def test_a_home_server_gets_the_withheld_tools_with_calling_forbidden_and_a_hosted_one_gets_none():
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return answer()

    home = client(handler)
    await home.complete([], [TOOL])
    await home.complete([], WithheldTools([TOOL]))
    await home.complete([], WithheldTools())
    await client(handler, "model.example.com").complete([], WithheldTools([TOOL]))
    assert requests[0]["tools"] == requests[1]["tools"] == [TOOL]
    assert "tool_choice" not in requests[0] and requests[1]["tool_choice"] == "none"
    assert all("tools" not in r and "tool_choice" not in r for r in requests[2:])


@pytest.mark.parametrize("refusal", ["400", "422", "calls"])
async def test_a_home_server_that_does_not_honour_no_tools_is_asked_without_them_from_then_on(refusal):
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if "tools" not in body:
            return answer("without")
        if refusal == "calls":
            call = {"id": "c1", "type": "function", "function": {"name": "search", "arguments": "{}"}}
            return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "tool_calls": [call]}}]})
        return httpx.Response(int(refusal), json={"error": "tool_choice is not supported"})

    home = client(handler)
    for _ in range(2):
        reply = await home.complete([], WithheldTools([TOOL]))
        assert reply["content"] == "without" and not reply.get("tool_calls")
    assert ["tools" in r for r in requests] == [True, False, False]  # tried once, then remembered


async def test_another_bad_request_is_not_taken_for_a_refusal_of_the_tools():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(400, json={"error": "prompt is too long"})

    with pytest.raises(httpx.HTTPStatusError):
        await client(handler).complete([], WithheldTools([TOOL]))
    assert len(requests) == 1 and not llm.IGNORES_NO_TOOLS


async def test_a_reply_that_goes_on_repeating_itself_is_cut_off_and_kept():
    """The home model wrote its whole reply in two seconds, then "_**" until the 90-second limit, and the reply was lost."""
    read = []

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield sse(chunk({"role": "assistant", "reasoning_content": "short one"}), done=False)[0].encode()
            for piece in ('{"bubbles":', '["lol right?"]}'):
                yield sse(chunk({"content": piece}), done=False)[0].encode()
            while True:
                read.append(1)
                assert len(read) < 1000
                yield sse(chunk({"content": "_**"}), done=False)[0].encode()

    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Endless())

    reply, trace = await traced(lambda: client(handler).complete([], []))
    assert reply["content"] == '{"bubbles":["lol right?"]}'
    assert "reply loop cut off" in trace.steps


@pytest.mark.parametrize("text", [
    '{"bubbles":["' + "ha" * 200,  # still inside the reply
    '{"bubbles":["a"]}' + '\n{"bubbles":["b"]}',  # a second reply, for the parser to judge
    '{"bubbles":["a"]}' + "_**" * 5, '{"bubbles":["a"]} and then some more words, none of them the same as the last',
    "na" * 200, "", '{"bubbles":["a"]}',
])
def test_only_a_whole_reply_followed_by_a_loop_is_cut(text):
    assert llm.before_loop(text) is None
