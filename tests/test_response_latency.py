"""Work before first text, and the evidence left for the turn report."""

import asyncio
import json
import threading
from datetime import timedelta, timezone

import pytest

from dom import notes
from dom.home import Home
from dom.presence import parse_habits
from dom.prompt import PromptCache
from test_turn_report import call, turn_report
from tghelpers import FINAL, FRIEND, GROUP, OWNER


@pytest.mark.parametrize("source", ["chat", "reminder"])
async def test_legacy_memory_reads_stay_off_the_event_loop(make_app, monkeypatch, source):
    app = make_app(contents=(FINAL,))
    event_thread = threading.get_ident()
    threads = []
    original = Home.read

    def read(home, rel):
        if rel in ("memory/MEMORY.md", "private/NOTES.md", "private/USER.md"):
            threads.append(threading.get_ident())
        return original(home, rel)

    monkeypatch.setattr(Home, "read", read)
    now = app.dispatch.now()
    if source == "chat":
        await app.dispatch._compose_turn(
            OWNER, "owner_dm", None, None, [], now + timedelta(minutes=5), 0, False, parse_habits(""),
        )
    else:
        await app.dispatch.reminders._in_character(OWNER, "Open the window", now.isoformat())
    assert threads and event_thread not in threads


async def test_an_earlier_slow_read_cannot_restore_memory_removed_by_another_turn(make_app, monkeypatch):
    app, cache = make_app(), PromptCache()
    path = app.home.root / "memory/MEMORY.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text("- no longer visible")
    now = app.dispatch.now()
    started, release = asyncio.Event(), threading.Event()
    loop, original = asyncio.get_running_loop(), Home.read

    def delayed(home, rel):
        body = original(home, rel)
        if rel == "memory/MEMORY.md" and "no longer visible" in body:
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
        return body

    monkeypatch.setattr(Home, "read", delayed)
    slow = asyncio.create_task(cache.for_turn(app.home, "group", GROUP, [], now))
    try:
        await asyncio.wait_for(started.wait(), 5)
        path.write_text("- current")
        fresh = await cache.for_turn(app.home, "owner_dm", OWNER, [], now)
    finally:
        release.set()
    assert (await slow).memory_text == fresh.memory_text == "- current"
    assert cache.loaded(GROUP, "group")[0] == "- current"


async def test_a_reminder_never_repeats_a_deleted_line_from_a_warm_prefix(make_app):
    app, cache = make_app(), PromptCache()
    path = app.home.root / "memory/MEMORY.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text("- old line")
    now = app.dispatch.now()
    assert (await cache.for_turn(app.home, "group", GROUP, [], now)).memory_text == "- old line"
    path.write_text("- current")
    assert await cache.memory_text(app.home, now) == "- current"
    assert cache.loaded(GROUP, "group")[0] == "- current"


async def test_a_cache_clear_during_a_first_read_does_not_repopulate_the_chat(make_app, monkeypatch):
    app, cache = make_app(), PromptCache()
    loop, original = asyncio.get_running_loop(), Home.read
    started, release = asyncio.Event(), threading.Event()

    def delayed(home, rel):
        if rel == "memory/MEMORY.md":
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
        return original(home, rel)

    monkeypatch.setattr(Home, "read", delayed)
    slow = asyncio.create_task(cache.for_turn(app.home, "group", GROUP, [], app.dispatch.now()))
    try:
        await asyncio.wait_for(started.wait(), 5)
        cache.clear_chat(GROUP)
    finally:
        release.set()
    await slow
    assert cache.loaded(GROUP, "group") == (None, {}, None)


@pytest.mark.parametrize("scope, chat", [("owner_dm", OWNER), ("group", GROUP), ("friend_dm", FRIEND)])
def test_one_memory_read_and_parse_per_snapshot(make_app, monkeypatch, scope, chat):
    app, cache = make_app(), PromptCache()
    path = app.home.root / "memory/MEMORY.md"
    path.parent.mkdir(exist_ok=True)
    lines = ["- general", "- public {any}", f"- group {{chat {GROUP}}}", f"- friend {{chat {FRIEND}}}"]
    path.write_text("\n".join(lines))
    reads, parsed = [], []
    read, parse = Home.read, notes.parse_line

    def count_read(home, rel):
        if rel == "memory/MEMORY.md":
            reads.append(rel)
        return read(home, rel)

    def count_parse(raw):
        if raw in lines:
            parsed.append(raw)
        return parse(raw)

    monkeypatch.setattr(Home, "read", count_read)
    monkeypatch.setattr(notes, "parse_line", count_parse)
    snap = cache.snapshot(app.home, scope, chat, [], app.dispatch.now())
    assert snap.memory_text == "- general\n- public"
    blocks = "\n".join(snap.notes_blocks)
    assert ("- group" in blocks) == (chat in (OWNER, GROUP))
    assert ("- friend" in blocks) == (chat in (OWNER, FRIEND))
    assert "{chat" not in blocks
    assert len(reads) == 1
    assert parsed == lines

    # A new turn must see the file again, including a line that just changed audience.
    path.write_text(f"- general {{chat {OWNER}}}\n- public {{any}}")
    snap = cache.snapshot(app.home, scope, chat, [], app.dispatch.now())
    assert len(reads) == 2
    assert snap.memory_text == "- public"
    visible = "\n".join([*snap.notes_blocks, snap.changed_block(timezone.utc)])
    assert ("- general" in visible) == (chat == OWNER)
    assert "- group" not in visible and "- friend" not in visible


def test_dropped_rewordings_count_each_replied_turn_once():
    steps = ["Style rewording dropped: " + reason for reason in ("promise", "time change", "claim check")]
    replied = [turn_report.Turn({"trace": json.dumps(trace), "first_bubble_ms": 1})
               for trace in ([steps[0]], [steps[1]], [steps[2]], steps, ["Style rewording dropped: private"])]
    lines = turn_report._extra_calls(replied)
    assert [line for line in lines if "style rewording dropped" in line] == [
        "  style rewording dropped: 4 of 5 turns (80%)",
    ]


def test_slow_text_separates_failed_retried_and_after_reply_calls():
    def turn(ms, calls):
        return turn_report.Turn({
            "text_reply": True, "first_bubble_ms": ms, "model_calls": json.dumps(calls), "build_active": 0,
            "phase_timings": json.dumps({"generation_ms": 21000, "queue_wait_ms": 700}),
        })

    turns = [
        turn(31000, [call(status=429), call(fallback=True), call(), call(after=True)]),
        turn(41000, [call(status=503), call("triage")]),
        turn(30000, [call(), call()]),
    ]
    lines = turn_report._first_useful(turns, has_calls=True)
    assert "      Over 30 s to first text (n=2): 4 chat attempts, 2 failed, 1 successful fallback" in lines
    assert "        Whole-turn medians: queue wait 0.7 s, generation 21.0 s" in lines
    assert "Over 30 s" not in "\n".join(turn_report._first_useful(turns, has_calls=False))
