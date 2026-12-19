"""Work before first text, and the evidence left for the turn report."""

import json
from datetime import timezone

import pytest

from dom import notes
from dom.home import Home
from dom.prompt import PromptCache
from test_turn_report import call, turn_report
from tghelpers import FRIEND, GROUP, OWNER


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
