"""The bench's transport passes a home-lab stream through to Dom as it arrives and records it, so Dom's own first-token
and between-chunk deadlines see the real timing. It also refuses foreign hosts and calls over the case's budget, answers
scripted replies, and notes which Dom function made each call. Offline: the "live" side is an in-test transport."""

import asyncio
import inspect
import json
from dataclasses import dataclass

import httpx
import pytest

from dom import llm, turn_log
from dom.bench.transport import BenchTransport, RouteViolation
from dom.config import ModelEndpoint
from dom.llm import ChatClient

HOME = "home:8080"  # a single-label host is on the owner's own network, so the chat call streams
MESSAGES = [{"role": "user", "content": "yo"}]


@dataclass
class Reply:  # the fields of dom.bench.cases.Reply the transport reads
    content: str | None = None
    tool_calls: list | None = None
    stream: bool = False
    delays_ms: list | None = None
    status: int | None = None
    body: object = None


def chunk(delta=None, finish=None):
    return {"choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}]}


def sse(*events, done=True):
    lines = [f"data: {json.dumps(event)}\n\n" for event in events]
    return [*lines, "data: [DONE]\n\n"] if done else lines


class Pieces(httpx.AsyncByteStream):
    """An event stream that waits before each piece (seconds since the piece before it); None waits forever."""

    def __init__(self, pieces, pauses, tail_forever=False):
        self.pieces, self.pauses, self.tail_forever = pieces, pauses, tail_forever
        self.closed = False

    async def __aiter__(self):
        for index, piece in enumerate(self.pieces):
            await asyncio.sleep(self.pauses.get(index, 0))
            yield piece.encode()
        if self.tail_forever:  # a server that keeps the connection open after [DONE]
            await asyncio.Event().wait()

    async def aclose(self):
        self.closed = True


class Server(httpx.AsyncBaseTransport):
    """Stands in for the home lab: answers every request with one event stream."""

    def __init__(self, pieces, pauses=None, tail_forever=False):
        self.stream = Pieces(pieces, pauses or {}, tail_forever)

    async def handle_async_request(self, request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=self.stream)


def chat_client(transport, base_url=f"http://{HOME}/v1"):
    endpoint = ModelEndpoint(base_url=base_url, model="glimmer", api_key_env=None)
    return ChatClient(endpoint, None, httpx.AsyncClient(transport=transport))


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(llm, "FIRST_BYTE_RANGE", (0.3, 0.3))
    monkeypatch.setattr(llm, "CHUNK_GAP_SECONDS", 0.3)


async def traced(make):
    trace = turn_log.TurnTrace()
    with turn_log.track(trace):
        try:
            result = await make()
        except Exception as exc:  # noqa: BLE001  (the test reads it)
            result = exc
    return result, trace


async def test_live_stream_reaches_dom_before_it_ends():
    words = [chunk({"content": f"w{i} "}) for i in range(8)]
    pieces = sse(chunk({"role": "assistant", "content": ""}), *words, chunk(finish="stop"))
    pauses = {0: 0.05, **{i: 0.1 for i in range(1, 9)}}  # first chunk at 0.05 s, then every 0.1 s: 0.85 s in total
    bench = BenchTransport({HOME}, inner=Server(pieces, pauses))
    reply, trace = await traced(lambda: chat_client(bench).complete(MESSAGES, []))
    assert reply["content"].startswith("w0 w1")
    [call] = trace.model_calls
    assert call.first_byte_ms < 300 and call.deadline is None  # buffered, this would miss the 0.3 s first-token deadline
    [record] = bench.calls
    assert record.state == "complete" and record.chunks[0][0] < 300 and record.chunks[-1][0] > 700
    assert record.status == 200 and record.content_type == "text/event-stream"
    assert record.body["stream"] is True and bench.violations == []


async def test_delayed_first_token_fires_dom_first_byte_deadline():
    late = Reply(content='{"bubbles": [{"text": "late"}]}', stream=True, delays_ms=[600])
    bench = BenchTransport.scripted({HOME}, [late])
    result, trace = await traced(lambda: chat_client(bench).complete(MESSAGES, []))
    assert isinstance(result, httpx.ReadTimeout)
    assert trace.model_calls[0].deadline == "first_byte"
    assert bench.calls[0].state == "partial" and bench.calls[0].chunks == []


async def test_stall_between_chunks_fires_dom_gap_deadline():
    pieces = sse(chunk({"content": "hel"}), chunk({"content": "lo"}), chunk(finish="stop"))
    bench = BenchTransport({HOME}, inner=Server(pieces, {0: 0.05, 1: 0.6}))
    result, trace = await traced(lambda: chat_client(bench).complete(MESSAGES, []))
    assert isinstance(result, httpx.ReadTimeout)
    assert trace.model_calls[0].deadline == "between_chunks"
    [record] = bench.calls
    assert record.state == "partial" and len(record.chunks) == 1


async def test_cancelled_call_leaves_a_partial_record():
    pieces = sse(*[chunk({"content": "x"}) for _ in range(10)], chunk(finish="stop"))
    server = Server(pieces, {i: 0.1 for i in range(12)})
    bench = BenchTransport({HOME}, inner=server)
    task = asyncio.create_task(chat_client(bench).complete(MESSAGES, []))
    await asyncio.sleep(0.35)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    [record] = bench.calls
    assert record.state == "partial" and server.stream.closed
    assert 1 <= len(record.chunks) < 12  # what arrived before the cancel is kept


async def test_done_then_close_is_complete():
    pieces = sse(chunk({"content": "hi"}), chunk(finish="stop"))
    server = Server(pieces, tail_forever=True)  # Dom stops at [DONE] and closes without draining
    bench = BenchTransport({HOME}, inner=server)
    reply = await asyncio.wait_for(chat_client(bench).complete(MESSAGES, []), 2)
    assert reply["content"] == "hi"
    assert bench.calls[0].state == "complete" and server.stream.closed


async def test_a_plain_body_is_complete_once_read():
    bench = BenchTransport.scripted({HOME}, [Reply(content="hello")])
    reply = await chat_client(bench).complete(MESSAGES, [])
    assert reply["content"] == "hello"
    [record] = bench.calls
    assert record.state == "complete" and record.content_type == "application/json" and len(record.chunks) == 1


async def test_foreign_host_is_a_violation_even_when_swallowed(make_app):
    from tghelpers import OWNER

    app = make_app()
    bench = BenchTransport.scripted({HOME}, [Reply(content="never sent")])
    app.client = chat_client(bench, base_url="https://llm.test/v1")
    assert await app.dispatch.reminders._in_character(OWNER, "Water the plants", app.dispatch.now().isoformat()) is None
    [violation] = bench.violations
    assert isinstance(violation, RouteViolation) and "llm.test" in str(violation)
    [record] = bench.calls
    assert record.host == "llm.test" and record.status is None and record.error
    assert record.kind == "chat" and record.chat_id == OWNER  # Dom's own attribution of the request
    assert ("dom/reminders.py", "Reminders._in_character") in {(path, name) for path, name, _ in record.frames}


async def test_call_budget_refuses_and_labels():
    bench = BenchTransport.scripted({HOME}, [Reply(content="one"), Reply(content="two")])
    bench.max_calls = 1
    client = chat_client(bench)
    assert (await client.complete(MESSAGES, []))["content"] == "one"
    with pytest.raises(httpx.ConnectError):
        await client.complete(MESSAGES, [])
    assert [record.error for record in bench.calls] == ["", "over-call-budget"]
    assert bench.violations == []  # a runaway tool loop is the model's failure, not a bench bug


async def test_a_status_reply_is_answered_as_such():
    bench = BenchTransport.scripted({HOME}, [Reply(status=400, body={"error": {"message": "effort not supported"}})])
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await chat_client(bench).complete(MESSAGES, [])
    assert caught.value.response.status_code == 400 and "effort" in caught.value.response.text
    assert bench.calls[0].status == 400


async def test_scripted_runs_out_of_replies_and_says_so():
    bench = BenchTransport.scripted({HOME}, [])
    with pytest.raises(httpx.ConnectError):
        await chat_client(bench).complete(MESSAGES, [])
    assert "no scripted reply" in bench.calls[0].error and bench.violations == []


@pytest.mark.parametrize("stream", [False, True])
async def test_scripted_tool_call_round_trips(stream):
    call = {"name": "remind", "arguments": {"action": "create", "text": "Water the cactus", "when": "2026-03-06T10:00"}}
    bench = BenchTransport.scripted({HOME}, [Reply(tool_calls=[call], stream=stream)])
    if not stream:  # a hosted-style client takes one plain body
        bench.routes = {"llm.test"}
    client = chat_client(bench, base_url=f"http://{HOME}/v1" if stream else "https://llm.test/v1")
    reply = await client.complete(MESSAGES, [])
    [made] = reply["tool_calls"]
    assert made["function"]["name"] == "remind" and made["id"]
    assert isinstance(made["function"]["arguments"], str)
    assert json.loads(made["function"]["arguments"]) == call["arguments"]
    assert bench.calls[0].body.get("stream", False) is stream


async def test_frames_name_the_dom_caller():
    bench = BenchTransport.scripted({HOME}, [Reply(content="hi", stream=True)])
    trace = turn_log.TurnTrace(steps=["earlier step"])
    with turn_log.track(trace):
        await chat_client(bench).complete(MESSAGES, [])
    [record] = bench.calls
    assert record.step_index == 1
    frames = {(path, name): line for path, name, line in record.frames}
    source, start = inspect.getsourcelines(llm.ChatClient._stream)
    send_line = start + next(i for i, text in enumerate(source) if "self.http.send(" in text)
    assert frames[("dom/llm.py", "ChatClient._stream.within")] > 0  # `.<locals>` dropped from the nested name
    assert frames[("dom/llm.py", "ChatClient._stream")] == send_line
    assert ("dom/llm.py", "ChatClient.complete") in frames
    assert not any(path.startswith("dom/bench/") for path, _ in frames)  # the bench's own frames are not callers


async def test_request_hash_follows_the_simulator_algorithm():
    from between_chats_sim.transport import hash_request

    bench = BenchTransport.scripted({HOME}, [Reply(content="hi")])
    async with httpx.AsyncClient(transport=bench) as http:
        await http.post(f"http://{HOME}/v1/chat/completions", content=b'{"model":"glimmer"}')
    [record] = bench.calls
    assert record.seq == 0 and record.body == {"model": "glimmer"}
    assert record.request_hash == hash_request("chat", b'{"model":"glimmer"}')


async def test_only_a_complete_tool_selection_can_survive_a_stream_gap():
    partial = Reply(tool_calls=[{"name": "wrong", "arguments": {}}], stream=True, delays_ms=[0, 900])
    lookup = Reply(tool_calls=[{"name": "lookup", "arguments": {}}])
    bench = BenchTransport.scripted({HOME}, [partial, lookup])
    chain = llm.FallbackClient(chat_client(bench), None)
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]
    result, trace = await traced(lambda: chain.complete(MESSAGES, tools))
    assert [c["function"]["name"] for c in result["tool_calls"]] == ["lookup"]
    assert [c.state for c in bench.calls] == ["partial", "complete"]
    assert trace.model_calls[0].deadline == "between_chunks"
    assert bench.sent == 2 and not bench.violations
    assert not bench.calls[1].body.get("stream")
