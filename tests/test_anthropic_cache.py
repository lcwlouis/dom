"""Prompt-cache breakpoints on Anthropic requests, and what an Anthropic call costs."""

import json
import sqlite3
import httpx
import pytest

from dom import anthropic_api
from dom.adapters import ADAPTERS
from dom.config import ProviderEndpoint
from dom.home import Home
from dom.llm import ChatClient
from dom.models import StoredMessage
from dom.prompt import build_messages
from dom.store.store import MIGRATIONS, TARGET_VERSION, migrate_database, render_chat_window
from dom.usage import (
    UNPRICED_INPUT_PER_MILLION, UNPRICED_OUTPUT_PER_MILLION, anthropic_cost, token_counts,
)

MODEL = "claude-sonnet-5-5"
OWNER = 111
GROUP = -1009
FILLER = "A remembered detail about how this chat likes to talk and what happened last week. " * 40
TOOLS = [{"type": "function", "function": {"name": "note", "description": "Save a note.", "parameters": {
    "type": "object", "properties": {"text": {"type": "string"}},
}}}]


@pytest.fixture
def home(tmp_path):
    files = {
        "SOUL.md": "---\nname: Dom\ntraits:\n  humor_level: 0.5\n---\nSoul body text.\n",
        "memory/MEMORY.md": "- world fact\n" + FILLER,
        f"memory/chats/{GROUP}.md": "- running joke\n" + FILLER,
        f"memory/people/{OWNER}.md": "- owner public note",
        "private/USER.md": "- owner private note\n" + FILLER,
    }
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return Home(tmp_path)


def stored(chat_id, count, start=1):
    return [
        StoredMessage(
            chat_id=str(chat_id), msg_id=n, sender_handle="@newbie", sender_name="Friend", role="user",
            visibility_scope=f"chat:{chat_id}", text=f"message number {n} " + "words " * 20,
            created_at=f"2026-11-29T10:{n % 60:02d}:00+00:00",
        )
        for n in range(start, start + count)
    ]


def turn(home, scope, chat_id, messages, note="turn note: mood good"):
    rendered = render_chat_window(str(chat_id), messages)
    return build_messages(
        home, scope, chat_id, [OWNER], rendered.xml, note, window_cuts=rendered.cuts,
    ), rendered


def request(messages, model=MODEL, **kwargs):
    return anthropic_api.build_request(model, messages, TOOLS, **kwargs)


def marked(body):
    """Every block of the request that carries a breakpoint, as (where, text-or-type)."""
    found = []
    for block in body.get("system", []):
        if "cache_control" in block:
            found.append(("system", block["text"]))
    for message in body["messages"]:
        for block in message["content"]:
            if "cache_control" in block:
                found.append((message["role"], block.get("text", block["type"])))
    return found


def user_blocks(body):
    return body["messages"][0]["content"]


def test_group_turn_marks_the_system_the_notes_and_the_end_of_the_window(home):
    messages, rendered = turn(home, "group", GROUP, stored(GROUP, 30))
    body = request(messages)
    blocks = user_blocks(body)
    # The blocks read back as the same prompt every other provider is sent.
    assert "".join(block["text"] for block in blocks) == messages[1]["content"]
    marks = marked(body)
    assert [where for where, _ in marks] == ["system", "user", "user"]
    notes_end, window_end = marks[1][1], marks[2][1]
    assert "running joke" in notes_end and "<chat_window" not in notes_end
    assert window_end.endswith("</msg>") and "message number 30" in window_end
    # The window is one block per message, the closing tag, recent life and the turn note stay after the last mark.
    assert sum("<msg " in block["text"] for block in blocks) == 30
    assert blocks[-1]["text"].endswith("turn note: mood good") and "cache_control" not in blocks[-1]
    assert "</chat_window>" in blocks[-1]["text"]
    assert not any("cache_control" in block for block in body["tools"])


def test_dm_turn_caches_the_private_notes_too(home):
    messages, _ = turn(home, "owner_dm", OWNER, stored(OWNER, 12))
    body = request(messages)
    marks = marked(body)
    assert [where for where, _ in marks] == ["system", "user", "user"]
    assert "owner private note" in marks[1][1]
    assert "".join(block["text"] for block in user_blocks(body)) == messages[1]["content"]


def test_a_tool_loop_continuation_adds_a_rolling_breakpoint_within_the_limit(home):
    messages, _ = turn(home, "group", GROUP, stored(GROUP, 20))
    first = request(messages)
    assert len(marked(first)) == 3  # no rolling breakpoint on the first call: its tail is not reused
    loop = messages + [
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "call_1", "type": "function", "function": {"name": "note", "arguments": '{"text": "x"}'},
        }]},
        {"role": "tool", "tool_call_id": "call_1", "content": "saved"},
    ]
    second = request(loop)
    marks = marked(second)
    assert [where for where, _ in marks] == ["system", "user", "user", "user"]
    assert marks[-1][1] == "tool_result"
    assert second["messages"][-1]["content"][-1].get("cache_control") == {"type": "ephemeral"}
    assert len(marks) <= anthropic_api.MAX_BREAKPOINTS
    # A second step moves the rolling breakpoint to the new last block; the earlier one is dropped, not kept.
    loop += [
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "call_2", "type": "function", "function": {"name": "note", "arguments": '{"text": "y"}'},
        }]},
        {"role": "tool", "tool_call_id": "call_2", "content": "saved again"},
    ]
    third = request(loop)
    assert len(marked(third)) == 4
    results = [b for m in third["messages"] for b in m["content"] if b["type"] == "tool_result"]
    assert [("cache_control" in b) for b in results] == [False, True]


def test_the_next_turn_finds_the_last_turn_window_end_as_a_block_boundary(home):
    first, _ = turn(home, "group", GROUP, stored(GROUP, 30))
    second, _ = turn(home, "group", GROUP, stored(GROUP, 33))  # three new messages
    before, after = request(first), request(second)
    cached_prefix = "".join(block["text"] for block in user_blocks(before)[:-1])  # up to the window's last message
    assert cached_prefix.endswith("message number 30 " + "words " * 20 + "</msg>")
    position, boundaries = "", []
    for block in user_blocks(after):
        position += block["text"]
        boundaries.append(position)
    assert cached_prefix in boundaries  # the same bytes, ending on a block boundary the new request has too
    assert marked(before)[-1][1].endswith("message number 30 " + "words " * 20 + "</msg>")


def test_every_other_provider_gets_the_request_it_got_before(home):
    messages, rendered = turn(home, "group", GROUP, stored(GROUP, 10))
    assert anthropic_api.CACHE_PLAN_KEY in messages[1]
    without_plan = build_messages(home, "group", GROUP, [OWNER], rendered.xml, "turn note: mood good")
    assert messages[1]["content"] == without_plan[1]["content"]  # the text is the same; only the plan is extra
    before = [{key: value for key, value in message.items() if key != anthropic_api.CACHE_PLAN_KEY} for message in messages]
    for adapter in ADAPTERS:
        if adapter.name == "anthropic":
            continue
        request_now = adapter.request("https://example.org/v1", "some-model", None, messages, TOOLS, "key", None)
        request_before = adapter.request("https://example.org/v1", "some-model", None, before, TOOLS, "key", None)
        assert request_now.body == request_before.body, adapter.name
        assert "cache_plan" not in json.dumps(request_now.body) and "cache_control" not in json.dumps(request_now.body)


def test_a_short_prompt_gets_no_user_breakpoints_where_it_would_not_be_cached(home):
    messages = [
        {"role": "system", "content": "You are Dom."},
        {"role": "user", "content": "hello there", anthropic_api.CACHE_PLAN_KEY: {"cuts": [5], "marks": [5, 11]}},
    ]
    body = request(messages, model="claude-haiku-4-5")  # needs 4,096 tokens of prefix
    assert [where for where, _ in marked(body)] == ["system"]
    assert len(user_blocks(body)) == 1
    assert anthropic_api.min_cache_tokens("claude-haiku-4-5-20251001") == 4096
    assert anthropic_api.min_cache_tokens("claude-sonnet-5-5") == 512
    assert anthropic_api.min_cache_tokens("claude-a-model-nobody-listed") == anthropic_api.STRICTEST_MIN_CACHE_TOKENS


def test_a_malformed_plan_is_ignored_and_the_breakpoint_limit_holds():
    text = "x" * 50_000
    for plan in ("nope", {"cuts": "no", "marks": []}, {"cuts": [10], "marks": [True, -3, "7"]}):
        body = request([{"role": "user", "content": text, anthropic_api.CACHE_PLAN_KEY: plan}])
        assert marked(body) == [] and "".join(b["text"] for b in user_blocks(body)) == text
    many = {"cuts": list(range(1000, 9000, 1000)), "marks": list(range(1000, 9000, 1000))}
    messages = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": text, anthropic_api.CACHE_PLAN_KEY: many},
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "c", "type": "function", "function": {"name": "note", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c", "content": "ok"},
    ]
    body = request(messages)
    assert len(marked(body)) == anthropic_api.MAX_BREAKPOINTS
    assert "".join(b["text"] for b in user_blocks(body)) == text


def test_cost_of_a_call_with_cache_reads_and_writes():
    usage = {
        "input_tokens": 1_000, "cache_creation_input_tokens": 2_000, "cache_read_input_tokens": 10_000,
        "output_tokens": 500,
    }
    # Sonnet 5.5: $2 in, $2.50 cache write, $0.10 cache read, $10 out per million tokens.
    assert anthropic_cost("claude-sonnet-5-5", usage) == (pytest.approx((1000 * 2 + 2000 * 2.5 + 10_000 * 0.10 + 500 * 10) / 1e6), False)
    assert anthropic_cost("claude-sonnet-5-5-20261101", usage) == anthropic_cost("claude-sonnet-5-5", usage)
    assert anthropic_cost("claude-opus-5-5", usage) == (pytest.approx((1000 * 4 + 2000 * 5 + 10_000 * 0.20 + 500 * 20) / 1e6), False)
    # The prompt count includes the cache: 13,000, while the stored input_tokens is the fresh 1,000.
    assert token_counts(usage) == (13_000, 500, 10_000)
    # Haiku 5.5 prices a whole prompt over 100,000 tokens at the higher rates.
    big = {"input_tokens": 1000, "cache_read_input_tokens": 100_000, "output_tokens": 1000}
    assert anthropic_cost("claude-haiku-5-5", big)[0] == pytest.approx((1000 * 0.50 + 100_000 * 0.05 + 1000 * 2.50) / 1e6)
    small = {"input_tokens": 1000, "cache_read_input_tokens": 90_000, "output_tokens": 1000}
    assert anthropic_cost("claude-haiku-5-5", small)[0] == pytest.approx((1000 * 0.10 + 90_000 * 0.01 + 1000 * 0.50) / 1e6)
    assert anthropic_cost("claude-future-9", {}) == (0.0, False)  # no tokens, nothing to price
    # A model with no price is counted at the dearest known rate, every prompt token as input, and flagged as a guess.
    guessed, estimated = anthropic_cost("claude-future-9", usage)
    assert estimated and guessed == pytest.approx((13_000 * UNPRICED_INPUT_PER_MILLION + 500 * UNPRICED_OUTPUT_PER_MILLION) / 1e6)


def anthropic_client(http, app, model):
    endpoint = ProviderEndpoint(base_url="https://api.anthropic.com/v1", model=model, api_key_env="ANTHROPIC_API_KEY")
    return ChatClient(endpoint, "fictional-key", http, usage=app.dispatch.usage)


def reply(usage):
    return httpx.Response(200, json={
        "id": "m", "type": "message", "role": "assistant", "content": [{"type": "text", "text": "hi"}], "usage": usage,
    })


def rows(app):
    with sqlite3.connect(app.store.db_path) as conn:
        return conn.execute("SELECT model, endpoint_host, input_tokens, output_tokens, cost_usd, cost_estimated FROM usage ORDER BY id").fetchall()


async def test_an_anthropic_call_is_priced_from_its_usage_and_stores_the_whole_prompt(make_app):
    app = make_app()
    usage = {"input_tokens": 1_000, "cache_creation_input_tokens": 2_000, "cache_read_input_tokens": 10_000, "output_tokens": 500}
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: reply(usage))) as http:
        await anthropic_client(http, app, MODEL).complete([{"role": "user", "content": "hi"}], [])
    [(model, host, input_tokens, output_tokens, cost, estimated)] = rows(app)
    assert (model, host, input_tokens, output_tokens, estimated) == (MODEL, "api.anthropic.com", 13_000, 500, 0)
    assert cost == pytest.approx(0.013)  # a price from the table is not an estimate


async def test_an_unpriced_model_stores_an_estimate_with_the_flag_and_counts_toward_the_cap(make_app, caplog):
    from dom.usage import _anthropic_prices
    from tghelpers import no_sleep

    _anthropic_prices.cache_clear()  # the warning comes once per model, and an earlier test priced this one
    app = make_app()
    usage = {"input_tokens": 4_000, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 1_000}
    estimate = (4_000 * UNPRICED_INPUT_PER_MILLION + 1_000 * UNPRICED_OUTPUT_PER_MILLION) / 1e6
    assert estimate > 0.09
    app.config = app.config.model_copy(update={"daily_spend_cap_usd": estimate * 1.5})
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: reply(usage))) as http:
        client = anthropic_client(http, app, "claude-future-9")
        await client.complete([{"role": "user", "content": "hi"}], [])
        assert not await app.dispatch.usage.over_cap(app.config, app.bot, sleep=no_sleep)
        await client.complete([{"role": "user", "content": "hi"}], [])
    assert [row[4:] for row in rows(app)] == [(pytest.approx(estimate), 1)] * 2  # an estimate, flagged, not $0
    assert caplog.text.count("No USD price is configured for Anthropic model claude-future-9") == 1
    _, spent = await app.store.usage_totals("2000-01-01T00:00:00+00:00", "2100-01-01T00:00:00+00:00")
    assert spent == pytest.approx(2 * estimate)
    assert await app.dispatch.usage.over_cap(app.config, app.bot, sleep=no_sleep)


async def test_the_api_reports_the_estimate_flag_of_a_day_a_model_and_a_turn(make_app):
    from dom.web.shared import _usage

    app = make_app()
    usage = {"input_tokens": 1_000, "output_tokens": 100}
    estimate = (1_000 * UNPRICED_INPUT_PER_MILLION + 100 * UNPRICED_OUTPUT_PER_MILLION) / 1e6
    table = anthropic_cost(MODEL, usage)[0]
    start = app.dispatch.now()
    turn = await app.store.record_turn(start, 5, "owner_dm", 1, [], MODEL, False, 5000, "Replied")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: reply(usage))) as http:
        await anthropic_client(http, app, MODEL).complete([{"role": "user", "content": "hi"}], [])
        priced = (await app.store.last_usage_id())
        await anthropic_client(http, app, "claude-future-9").complete([{"role": "user", "content": "hi"}], [])
    guessed = await app.store.last_usage_id()
    assert await app.store.usage_cost("chat", 0, "2000-01-01", 0.0) == 0.0  # a chat that made no call
    by_kind = await app.store.usage_cost_by_kind("2000-01-01T00:00:00+00:00", "2100-01-01T00:00:00+00:00")
    assert by_kind["chat"] == pytest.approx(estimate + table)  # the table's price plus the estimate
    shown = await _usage(app)
    assert shown["estimated"] and shown["bars"][-1]["estimated"] and not shown["bars"][-2]["estimated"]
    models = {name: (spend, flag) for name, _, spend, flag in shown["today_models"]}
    assert models[MODEL][1] is False and models["claude-future-9"] == (pytest.approx(estimate), True)
    [part] = shown["bars"][-1]["parts"]
    assert part["estimated"] and {m["model"]: m["estimated"] for m in part["models"]} == {MODEL: False, "claude-future-9": True}
    # A turn's cost carries the flag when any call linked to it was a guess.
    await app.store.link_usage_to_turn(turn, [priced])
    [only_priced] = await app.store.turns_for_messages(5, [start.isoformat()])
    assert only_priced["cost_estimated"] is False
    await app.store.link_usage_to_turn(turn, [priced, guessed])
    [mixed] = await app.store.turns_for_messages(5, [start.isoformat()])
    assert mixed["cost_estimated"] is True and mixed["cost_usd"] == pytest.approx(estimate + table)
    # A cost the provider settles later replaces the guess.
    await app.store.set_usage_cost(guessed, 0.5)
    [settled] = await app.store.turns_for_messages(5, [start.isoformat()])
    assert settled["cost_estimated"] is False


def test_the_migration_adds_the_flag_keeps_every_row_and_runs_twice(tmp_path, monkeypatch):
    db = tmp_path / "dom.db"
    before = [(version, name) for version, name in MIGRATIONS if version < 44]  # 0043_usage_unpriced is version 44
    with monkeypatch.context() as patch:  # a real database as it was before this migration, later ones not yet run
        patch.setattr("dom.store.store.MIGRATIONS", before)
        assert migrate_database(db) == before[-1][0]
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO usage (at, kind, model, endpoint_host, chat_id, input_tokens, output_tokens, cost_usd, fallback, "
            "settled, turn_id) VALUES ('t', 'chat', 'm', 'h', 5, 10, 2, 0.25, 0, 1, 7)"
        )
    assert migrate_database(db) == TARGET_VERSION
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT cost_usd, settled, turn_id, chat_id, cost_estimated FROM usage").fetchall() == [(0.25, 1, 7, 5, 0)]
        conn.execute("UPDATE usage SET cost_estimated = 1")
    assert migrate_database(db) == TARGET_VERSION  # nothing to do the second time, and nothing reset
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT cost_usd, cost_estimated FROM usage").fetchall() == [(0.25, 1)]
