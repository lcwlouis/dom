"""One provider gets one response window, including all its retries. A configured fallback gets its own."""

import asyncio

import httpx
import pytest

from dom import llm
from test_llm_streaming import OK, client


@pytest.mark.parametrize("stream", [True, False])
async def test_backoff_and_transient_failures_spend_the_same_window(monkeypatch, stream):
    now = 1.0
    monkeypatch.setattr(llm, "monotonic", lambda: now)
    delays, sent, allowed = [], [], []

    async def pause(seconds):
        nonlocal now
        now += seconds
        delays.append(seconds)

    async def check():
        allowed.append(now)

    def respond(request):
        nonlocal now
        sent.append((request.url.host, request.extensions["timeout"]["read"]))
        now += 4
        if request.url.host == "home":
            return httpx.Response(429 if len(sent) == 1 else 503)
        return httpx.Response(200, json=OK)

    monkeypatch.setattr(llm, "check_model_allowed", check)
    primary, fallback = client(respond), client(respond, name="backup")
    primary.streams = stream
    primary._sleep = pause
    answer = await llm.FallbackClient(primary, fallback).complete([], [], timeout=10)
    assert answer["content"] == "hi"
    assert sent == [("home", 10), ("home", 5), ("backup", 10)]
    assert delays == [1] and allowed == [1, 6, 10]


async def test_oversleep_cannot_start_a_late_retry(monkeypatch):
    now, sent = 0.0, []
    monkeypatch.setattr(llm, "monotonic", lambda: now)

    async def oversleep(_):
        nonlocal now
        now += 12

    def respond(request):
        sent.append(request.url.host)
        return httpx.Response(503)

    provider = client(respond)
    provider._sleep = oversleep
    with pytest.raises(httpx.HTTPStatusError) as error:
        await provider.complete([], [], timeout=10)
    assert error.value.response.status_code == 503 and sent == ["home"]


async def test_response_without_streaming_has_an_overall_deadline():
    cancelled = asyncio.Event()

    async def no_reply(request):
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    provider = client(no_reply)
    provider.streams = False
    async with asyncio.timeout(2):
        with pytest.raises(httpx.ReadTimeout):
            await provider.complete([], [], timeout=0.05)
    assert cancelled.is_set()


async def test_parent_cancellation_never_triggers_fallback():
    waiting = asyncio.Event()
    sent = []

    async def no_reply(request):
        sent.append(request.url.host)
        waiting.set()
        await asyncio.Future()

    provider = client(no_reply)
    provider.streams = False
    chain = llm.FallbackClient(provider, client(no_reply, name="backup"))
    async with asyncio.timeout(2):
        task = asyncio.create_task(chain.complete([], []))
        await waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert sent == ["home"]


async def test_a_rejected_effort_does_not_restart_the_deadline(monkeypatch):
    from test_adaptive_effort import OPENROUTER, _chat, _refusing, _verdict, effort, listed, turn_effort

    now, limits = 0, []
    monkeypatch.setattr(llm, "monotonic", lambda: now)

    def respond(request):
        nonlocal now
        limits.append(request.extensions["timeout"]["read"])
        now += 7
        return _refusing("reasoning.effort", [])(request)

    entry = listed("x/thinker", efforts=("none", "low", "high"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        provider = _chat(http, OPENROUTER, "x/thinker", entry)
        with turn_effort(effort.settle(_verdict("off"), group=False)):
            assert (await provider.complete([], [], timeout=20))["content"] == "hi"
    assert limits == [20, 13]


async def test_media_description_uses_only_remaining_time(monkeypatch):
    from test_native_media import Attachment, PNG, user_message

    now, limits = 0, []
    monkeypatch.setattr(llm, "monotonic", lambda: now)

    def respond(request):
        nonlocal now
        limits.append(request.extensions["timeout"]["read"])
        if len(limits) == 1:
            now += 5
            return httpx.Response(400, json={"error": "images unsupported"})
        return httpx.Response(200, json=OK)

    async def describe():
        nonlocal now
        now += 2
        return "A fox."

    provider = client(respond)
    provider.inputs = frozenset({"image"})
    messages = [user_message(attachments=[Attachment("image", "image/png", PNG, "photo", describe=describe)])]
    assert (await provider.complete(messages, [], timeout=10))["content"] == "hi"
    assert limits == [10, 3]
