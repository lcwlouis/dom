"""Offline latency harness. Run with pytest -rP to print the four measured turns."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace

import httpx
import pytest

from dom import turn_log
from dom.agent import run_turn
from dom.config import ModelEndpoint
from dom.home import Home
from dom.llm import ChatClient, FallbackClient
from dom.store import Store
from dom.telegram.executor import send_text
from dom.tools import Tool, TurnCtx, _turn_timing_summary


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path, owner_id=1)
    yield db
    db.close()


@pytest.mark.parametrize(
    "build,tools,repair,expected",
    [
        (False, 0, False, (20, 40, 0, 0, 10)),
        (True, 0, False, (20, 40, 0, 0, 10)),
        (True, 1, False, (20, 40, 15, 0, 10)),
        (False, 3, True, (20, 40, 45, 25, 10)),
    ],
    ids=["idle greeting", "busy greeting", "busy status", "tool-heavy"],
)
async def test_offline_turn_phases(store, tmp_path, monkeypatch, build, tools, repair, expected):
    at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    if build:
        await store._run(
            store._conn.execute,
            "INSERT INTO desktop_tasks (chat_id, brief, status, created_at, started_at, project) "
            "VALUES ('1', '', 'running', ?, ?, 'sample')",
            (at.isoformat(), at.isoformat()),
        )

    elapsed = 20
    monkeypatch.setattr(turn_log, "monotonic", lambda: elapsed / 1000)
    trace = turn_log.TurnTrace(message_at=at, now=lambda: at + timedelta(milliseconds=elapsed))
    final = {"content": json.dumps({"bubbles": [{"text": "Sample reply"}]})}
    malformed = {"content": '{"unexpected": true}'}
    responses = []
    if tools:
        calls = [
            {"id": str(i), "type": "function", "function": {"name": "sample_tool", "arguments": "{}"}}
            for i in range(tools)
        ]
        responses.append((20, {"content": None, "tool_calls": calls}))
    responses.append((20 if tools else 40, malformed if repair else final))
    if repair:
        responses.extend(((10, malformed), (15, final)))

    def model(request):
        nonlocal elapsed
        latency, message = responses.pop(0)
        elapsed += latency
        model_id = json.loads(request.content)["model"].replace("route", "actual")
        return httpx.Response(200, json={
            "model": model_id, "choices": [{"message": {"role": "assistant", **message}}],
            "usage": {"cost": 0.001},
        })

    async def read_sample(_args, ctx):
        nonlocal elapsed
        await ctx.store.kv_get("sample")
        with turn_log.model_call("sample-nested-model", "guard", [], []):
            elapsed += 5
        elapsed += 10
        return "sample result"

    async def telegram_send(_chat_id, _text, **_kwargs):
        nonlocal elapsed
        elapsed += 10
        return SimpleNamespace(message_id=1)

    tool = Tool("sample_tool", "Read a sample", {"type": "object"}, read_sample, {"owner_dm"})
    ctx = TurnCtx("owner_dm", 1, 1, Home(tmp_path), store, 1)
    bot = SimpleNamespace(send_message=telegram_send)
    async with httpx.AsyncClient(transport=httpx.MockTransport(model)) as http:
        endpoint = ModelEndpoint(base_url="https://model.test/v1", model="sample-route", api_key_env=None)
        client = FallbackClient(ChatClient(endpoint, "", http), ChatClient(
            endpoint.model_copy(update={"model": "backup-route"}), "", http,
        ))
        async with turn_log.capture(store, trace.now(), 1, "owner_dm", trace=trace):
            actions = await run_turn(client, [{"role": "user", "content": "sample request"}], [tool], ctx)
            await send_text(bot, 1, actions.bubbles[0].text)

    result = _turn_timing_summary((await store.recent_turns())[0])
    print(json.dumps(result["phase_timings"], sort_keys=True))
    timing = result["phase_timings"]
    names = ("queue_wait_ms", "generation_ms", "tool_execution_ms", "repair_retry_ms", "delivery_ms")
    assert tuple(timing[name] for name in names) == expected
    assert sum(timing[name] for name in names) + timing["other_ms"] == timing["total_ms"] == elapsed
    assert timing["first_useful_response_ms"] == elapsed
    assert timing["tool_calls"] == timing["store_operations"] == tools
    assert timing["build_active"] is build
    assert result["model"] == ("backup-actual" if repair else "sample-actual")
    assert result["fallback"] is repair
    assert result["model_calls"][0]["cost_usd"] == 0.001
    assert result["cost_usd"] == (0.001 if not tools else "unknown")


async def test_historical_turn_timing_defaults_to_unknown(store):
    await store.record_turn(datetime.now(timezone.utc), 1, "owner_dm", 0, [], "", False, 10, "Stayed quiet")
    result = _turn_timing_summary((await store.recent_turns())[0])
    assert set(result["phase_timings"].values()) == {"unknown"}
    assert result["cost_usd"] == "unknown"

async def test_concurrent_direct_sql_does_not_count_toward_traced_store_work(store, monkeypatch):
    entered_read = Event()
    direct_read_finished = Event()
    original_read = store._kv_get

    def paused_read(key):
        # The worker holds the store lock while another thread uses the same connection directly.
        entered_read.set()
        assert direct_read_finished.wait(timeout=2)
        return original_read(key)

    async def direct_read():
        try:
            assert await asyncio.to_thread(entered_read.wait, 2)
            row = await asyncio.to_thread(lambda: store._conn.execute("SELECT 1 UNION ALL SELECT 2").fetchall())
            assert [item[0] for item in row] == [1, 2]
            await asyncio.to_thread(lambda: store._conn.execute("SELECT 3").fetchone())
        finally:
            direct_read_finished.set()

    async def traced_operations(trace):
        with turn_log.track(trace):
            await store.kv_get("sample")
            await store.kv_set("sample", "value")

    monkeypatch.setattr(store, "_kv_get", paused_read)
    trace = turn_log.TurnTrace()
    await asyncio.wait_for(asyncio.gather(traced_operations(trace), direct_read()), timeout=3)
    assert trace.store_operations == 2  # one read and one write
