"""scripts/turn_report.py: a read-only report of what turns cost and where their time goes, with no message text."""

import hashlib
import importlib.util
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dom.store.store import migrate_database

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("turn_report", ROOT / "scripts/turn_report.py")
turn_report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(turn_report)

NOW = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
SECRET_CHAT = "424242"
CANARIES = ("PRIVATE-CANARY-TEXT", "CanaryName", SECRET_CHAT, "CANARY-STEP", "canary.example")


def call(kind="chat", model="vendor/cloud-model", *, system="s1", tools="t1", prefix="p1", input=0, cached=0, output=0,
         duration=0, gap=None, host="canary.example", status=200, **extra):
    return {
        "kind": kind, "model": model, "fallback": False, "system_hash": system, "tools_hash": tools, "user_hash": "u",
        "user_prefix_hash": prefix, "duration_ms": duration, "status": status, "input_tokens": input, "output_tokens": output,
        "cached_tokens": cached, "host": host, "gap_ms": gap, **extra,
    }


def seed(path: Path) -> Path:
    migrate_database(path)
    conn = sqlite3.connect(path)

    def turn(ago: timedelta, trace, calls, *, scope="owner_dm", chat=SECRET_CHAT, duration=0, first=None):
        conn.execute(
            "INSERT INTO turns (at, chat_id, scope, calls, trace, model, fallback, duration_ms, outcome, model_calls, first_bubble_ms) "
            "VALUES (?, ?, ?, ?, ?, 'vendor/cloud-model', 0, ?, 'Replied', ?, ?)",
            ((NOW - ago).isoformat(), chat, scope, len(calls), json.dumps(trace), duration, json.dumps(calls), first),
        )

    # A: a reply with a Jev recovery; the model sets the wait (8.9 s of timings against a first bubble at 8.0 s).
    turn(timedelta(hours=2), [
        "triage", "salvaged", "malformed", "guard", "CANARY-STEP", "debounce@1500", "triage@400", "model@4000", "model@3000",
        "typing@300", "send@100", "after_reply@2000",
    ], [
        call("triage", "jev", duration=400, input=500, cached=0),
        call("chat", input=20000, cached=15000, output=200, duration=4000, gap=5000),
        call("chat", input=21000, cached=20500, output=100, duration=3000),
        call("guard", "jev", duration=300),
        call("chat", input=999999, cached=0, output=1, duration=1, after=True),  # work after the reply: not counted
        call("chat", status=429, duration=60000),  # a refusal: no call of the turn
    ], duration=10000, first=8000)
    # B: a reply that was reworded, with a changed system block and a 3 s typing pause after the model.
    turn(timedelta(hours=1), ["Style put back", "Unsupported action claim blocked", "debounce@500", "model@6000", "typing@3000", "send@200", "after_reply@5000"], [
        call("chat", system="s2", input=22000, cached=1000, output=140, duration=6000),
    ], duration=11000, first=9000)
    # C: no reply, on another model.
    turn(timedelta(minutes=30), ["model@2000"], [
        call("chat", "vendor/local-model", input=10000, cached=9000, output=300, duration=2000),
    ], duration=2500)
    # Outside the window, and a friend's chat: both left out by default.
    turn(timedelta(days=10), ["salvaged"], [call("chat", input=7, cached=0)], duration=1, first=1)
    # A friend's call between A and B on the same system block B has: per chat, B's call still follows A's, and the block changed.
    turn(timedelta(minutes=90), ["salvaged"], [call("chat", system="s2", input=7, cached=0)], scope="friend_dm", chat="777", duration=1, first=1)
    for kind, cost in (("chat", 0.0012), ("chat", 0.0008), ("search", 0.0070), ("triage", 0.0010)):
        conn.execute(
            "INSERT INTO usage (at, kind, model, endpoint_host, input_tokens, output_tokens, cost_usd, fallback) VALUES (?, ?, 'm', 'h', 1000, 10, ?, 0)",
            ((NOW - timedelta(hours=1)).isoformat(), kind, cost),
        )
    conn.execute(
        "INSERT INTO usage (at, kind, model, endpoint_host, input_tokens, output_tokens, cost_usd, fallback) VALUES (?, 'chat', 'm', 'h', 5, 5, 99, 0)",
        ((NOW - timedelta(days=30)).isoformat(),),
    )
    for chat, count in ((SECRET_CHAT, 3), ("777", 1)):
        for index in range(count):
            conn.execute(
                "INSERT INTO messages (chat_id, msg_id, sender_name, role, visibility_scope, text, created_at) VALUES (?, ?, 'CanaryName', 'user', 'x', 'PRIVATE-CANARY-TEXT', ?)",
                (chat, index + 1, NOW.isoformat()),
            )
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def report(tmp_path):
    path = seed(tmp_path / "state.db")

    def make(**options) -> str:
        conn = turn_report.open_readonly(path)
        try:
            return turn_report.build_report(conn, days=options.pop("days", 7), now=NOW, **options)
        finally:
            conn.close()

    return make


def test_the_window_and_the_turns_counted(report):
    text = report()
    assert "last 7 days" in text and "owner DM" in text
    assert "3 turns, 2 ended in a reply" in text  # C has no reply; the old turn and the friend's are left out


def test_cost_by_kind_for_every_chat_inside_the_window(report):
    text = report()
    assert "chat" in text and "$0.0020" in text  # the two chat rows; the 30-day-old one is outside
    assert "search" in text and "$0.0070" in text
    assert "total" in text and "$0.0100" in text
    assert "$99" not in text
    assert "70%" in text  # search's share


def test_calls_per_turn_leave_out_work_done_after_the_reply(report):
    text = report()
    assert "chat calls per turn: 1.5" in text
    assert "Jev calls per turn: 1.0" in text


def test_tokens_and_cache_share(report):
    text = report()
    assert "chat calls: 4" in text
    assert "median input 20,500 tokens" in text  # not the 999,999 of the call made after the reply
    assert "62% served from cache" in text
    assert "1 of 4 under 20% cached" in text


def test_time_before_the_first_bubble(report):
    text = report()
    assert "whole turn: median 10.5 s, 9 in 10 under 11.0 s" in text
    assert "first bubble: median 8.5 s, 9 in 10 under 9.0 s" in text
    assert "model time: median 6.5 s, 9 in 10 under 7.0 s" in text
    assert "debounce: median 1.0 s" in text
    # B waited 6.5 s on its model and debounce, typed for 3 s, then did 5 s of work after the reply: it was not model-bound.
    assert "no typing pause was added (the model set the wait): 1 of 2" in text


def test_call_speed_by_model(report):
    text = report()
    assert "vendor/cloud-model" in text and "3 calls" in text and "median 4.0 s" in text and "33 tokens/s" in text
    assert "vendor/local-model" in text and "150 tokens/s" in text


def test_extra_calls_count_the_fixed_step_names(report):
    text = report()
    assert "salvaged by Jev: 1 of 2 turns" in text
    assert "style put back: 1 of 2 turns" in text
    assert "malformed answer, asked again: 1 of 2 turns" in text
    assert "fallback model asked: 0 of 2 turns" in text


def test_answers_that_lost_a_claim_are_counted(report):
    text = report()
    assert "claimed something no tool did: 1 of 2 turns (50%)" in text
    assert "promised media it did not carry: 0 of 2 turns" in text


def test_every_cut_the_report_counts_is_a_step_dom_writes():
    source = "".join((ROOT / "dom" / name).read_text() for name in ("agent.py", "turn_ledger.py"))
    assert all(f'turn_log.step("{step}")' in source for step in turn_report.CUT_STEPS)


def test_an_opener_dropped_for_saying_nothing_is_counted_among_quiet_turns(tmp_path):
    """dom/openers.py writes NOTHING_REAL when Jev is sure a composed opener says nothing; the report counts it among
    the turns that sent nothing, by the step name Dom writes."""
    from dom.openers import NOTHING_REAL

    path = tmp_path / "state.db"
    migrate_database(path)
    conn = sqlite3.connect(path)
    for ago, trace in ((1, [NOTHING_REAL]), (2, [])):
        conn.execute(
            "INSERT INTO turns (at, chat_id, scope, calls, trace, model, fallback, duration_ms, outcome, model_calls) "
            "VALUES (?, ?, 'owner_dm', 1, ?, 'm', 0, 1, 'Stayed quiet', '[]')",
            ((NOW - timedelta(hours=ago)).isoformat(), SECRET_CHAT, json.dumps(trace)),
        )
    conn.commit()
    conn.close()
    conn = turn_report.open_readonly(path)
    try:
        text = turn_report.build_report(conn, days=7, now=NOW)
    finally:
        conn.close()
    assert NOTHING_REAL in turn_report.QUIET_STEPS
    assert "opener dropped by Jev: nothing real to say: 1 of 2 turns that sent nothing" in text


def test_cache_misses_are_named_by_what_changed(report):
    text = report()
    assert "system block changed: 1" in text


def test_refused_calls_are_counted_apart_and_left_out_of_the_numbers(report):
    text = report()
    assert "1 model call got no answer" in text
    assert "chat calls per turn: 1.5" in text and "vendor/cloud-model: 3 calls, median 4.0 s" in text  # not the 60 s refusal


def test_the_call_before_is_the_one_in_the_same_chat(report):
    text = report(all_chats=True)
    assert "system block changed: 1" in text and "first call in the window: 1" in text


def test_the_largest_chat_is_a_size_only(report):
    assert "largest chat: 3 messages (4 in all)" in report()


def test_other_chats_are_included_on_request(report):
    text = report(all_chats=True)
    assert "all chats" in text and "4 turns, 3 ended in a reply" in text  # the friend's turn counts; the old one is outside 7 days
    assert "salvaged by Jev: 2 of 3 turns" in text


def test_a_longer_window_takes_in_older_turns(report):
    text = report(days=30)
    assert "last 30 days" in text and "4 turns, 3 ended in a reply" in text and "salvaged by Jev: 2 of 3 turns" in text


def test_the_report_holds_no_message_text_chat_id_or_name(report):
    text = report(all_chats=True)
    for canary in CANARIES:
        assert canary not in text


def test_only_a_plain_identifier_is_printed_as_a_model_name():
    assert turn_report.safe("vendor/model-x:free") == "vendor/model-x:free"
    for odd in ("my private model", "/Users/me/model.gguf extra", "", None, 5, "x" * 200):
        assert turn_report.safe(odd) == "other"


def test_an_empty_database_says_so(tmp_path):
    path = tmp_path / "state.db"
    migrate_database(path)
    conn = turn_report.open_readonly(path)
    text = turn_report.build_report(conn, days=7, now=NOW)
    assert "no turns in the last 7 days" in text


def test_a_database_without_the_per_call_records_says_so(tmp_path):
    path = tmp_path / "state.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE turns (id INTEGER PRIMARY KEY, at TEXT, chat_id TEXT, scope TEXT, calls INTEGER, trace TEXT, model TEXT,"
        " fallback INTEGER, duration_ms INTEGER, outcome TEXT);"
        "INSERT INTO turns (at, chat_id, scope, calls, trace, model, fallback, duration_ms, outcome)"
        f" VALUES ('{NOW.isoformat()}', 'c', 'owner_dm', 1, '[]', 'm', 0, 5, 'Replied');"
    )
    conn.close()
    conn = turn_report.open_readonly(path)
    text = turn_report.build_report(conn, days=7, now=NOW)
    assert "model_calls" in text and "older than" in text
    assert "usage" in text  # the missing table is named too


def test_the_database_is_opened_read_only_and_never_changed(tmp_path):
    path = seed(tmp_path / "state.db")
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    conn = turn_report.open_readonly(path)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM turns")
    conn.close()
    turn_report.main([str(path)])
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_the_command_takes_a_home_folder_or_the_database_and_prints_the_report(tmp_path):
    seed(tmp_path / "state.db")
    for target in (tmp_path, tmp_path / "state.db"):
        done = subprocess.run([sys.executable, str(ROOT / "scripts/turn_report.py"), str(target), "--days", "30"], capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        assert "Turn report" in done.stdout and "chat calls" in done.stdout
        assert not any(canary in done.stdout for canary in CANARIES)


def test_a_huge_window_is_clamped_not_a_crash(tmp_path):
    seed(tmp_path / "state.db")
    assert turn_report.main([str(tmp_path), "--days", str(10**12)]) == 0


def test_a_missing_database_is_a_clear_error(tmp_path):
    done = subprocess.run([sys.executable, str(ROOT / "scripts/turn_report.py"), str(tmp_path / "nope")], capture_output=True, text=True)
    assert done.returncode == 2 and "no state.db" in done.stderr


def test_reasoning_effort_by_level(tmp_path):
    """Adaptive effort: turns on an auto route grouped by the level they ran at, with the wire effort sent, the first
    bubble, thinking tokens and format faults; a turn on a fixed effort is left out."""
    path = tmp_path / "state.db"
    migrate_database(path)
    conn = sqlite3.connect(path)
    for ago, trace, calls, first in (
        (1, [], [call(level="off", effort="none", reasoning_tokens=0)], 2000),
        (2, ["malformed"], [call(level="off", effort="none", reasoning_tokens=0)], 4000),
        (3, [], [call(level="deep", effort="high", reasoning_tokens=900), call(level="deep", effort="high", reasoning_tokens=100)], 9000),
        (4, [], [call(effort="high", reasoning_tokens=5)], 1000),  # a fixed effort: no level
    ):
        conn.execute(
            "INSERT INTO turns (at, chat_id, scope, calls, trace, model, fallback, duration_ms, outcome, model_calls, first_bubble_ms) "
            "VALUES (?, ?, 'owner_dm', ?, ?, 'm', 0, 1, 'Replied', ?, ?)",
            ((NOW - timedelta(hours=ago)).isoformat(), SECRET_CHAT, len(calls), json.dumps(trace), json.dumps(calls), first),
        )
    conn.commit()
    conn.close()
    conn = turn_report.open_readonly(path)
    try:
        text = turn_report.build_report(conn, days=7, now=NOW)
    finally:
        conn.close()
    section = text.split("Reasoning effort")[1].split("\n\n")[0]
    assert "  off: 2 turns (sent: none 2)" in section
    assert "first bubble: median 3.0 s" in section
    assert "malformed 1 (50%)" in section
    assert "  deep: 1 turn (sent: high 1)" in section
    assert "thinking tokens a turn: median 1000, most 1000" in section
    assert "light" not in section.split("\n", 1)[1]


def test_first_useful_separates_builds_reactions_and_uncounted_turns(tmp_path):
    path = tmp_path / "state.db"
    migrate_database(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    for active, first, bubble in [(1, 300, None), (0, 1200, 1200), (0, None, None), (None, 8000, 8000)]:
        phases = dict(first_useful_response_ms=first, queue_wait_ms=100, generation_ms=200,
                      total_ms=9000, tool_calls=0, store_operations=23, hidden=CANARIES[0])
        conn.execute(
            "INSERT INTO turns (at, chat_id, scope, calls, trace, model, fallback, duration_ms, outcome, "
            "first_bubble_ms, phase_timings, build_active, model_calls) "
            "VALUES (?, ?, 'owner_dm', 1, '[]', '', 0, 9000, '', ?, ?, ?, ?)",
            (NOW.isoformat(), SECRET_CHAT, bubble, json.dumps(phases), active, json.dumps([
                call(fallback=bool(active)), call(kind="guard", model="guard-model"),
            ])),
        )
    conn.execute(
        "INSERT INTO turns (at, chat_id, scope, calls, trace, model, fallback, duration_ms, outcome, "
        "phase_timings, build_active) VALUES (?, ?, 'owner_dm', 0, ?, '', 0, 61000, '', ?, 0)",
        (NOW.isoformat(), SECRET_CHAT, '["away_wait@60000"]', '{"first_useful_response_ms":61000}'),
    )
    result = turn_report.build_report(conn, days=1, now=NOW)
    conn.close()
    assert "Build active (1 of 1 measured): median 0.3 s" in result
    assert "With away wait (1 of 1 measured): median 61.0 s" in result
    assert "No build (1 of 2 measured): median 1.2 s" in result
    assert "Build state unknown (1 of 1 measured): median 8.0 s" in result
    assert "queue wait 0.1 s" in result and "generation 0.2 s" in result
    assert "First useful on vendor/cloud-model (fallback, n=1): median 0.3 s" in result
    assert "First useful on vendor/cloud-model (primary, n=1): median 1.2 s" in result
    assert "First useful on guard-model" not in result
    assert all(item not in result for item in CANARIES)


def test_first_text_separates_chat_calls_from_reactions_media_and_away_waits(tmp_path):
    path = tmp_path / "state.db"
    migrate_database(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    beat = "First beat: reaction"
    for active, outcome, steps, calls, useful, bubble in (
        (0, "Replied in 2 bubbles", [beat], [call(), call()], 300, 8100),
        (0, "Replied in 1 bubble", [], [call(kind="triage"), call(after=True), call(status=429)], 2100, 2100),
        (0, "Sent a GIF", [], [call()], 500, 500),
        (0, CANARIES[0], [], [], 1000, None),
        (0, "Replied in 1 bubble", ["away_wait@60000", beat], [call()], 61000, 68000),
        (1, "Replied in 1 bubble", [], [call(fallback=True)], 800, 3400),
        (1, "Replied in 1 bubble", [], [], 500, None),
        (1, "Stayed quiet", [beat], [], 400, None),
    ):
        conn.execute(
            "INSERT INTO turns (at, chat_id, scope, calls, trace, model, fallback, duration_ms, outcome, "
            "first_bubble_ms, phase_timings, build_active, model_calls) "
            "VALUES (?, ?, 'owner_dm', ?, ?, '', 0, 9000, ?, ?, ?, ?, ?)",
            (NOW.isoformat(), SECRET_CHAT, len(calls), json.dumps(steps), outcome, bubble,
             json.dumps({"first_useful_response_ms": useful}), active, json.dumps(calls)),
        )
    text = turn_report.build_report(conn, days=1, now=NOW)
    conn.close()
    idle, busy = text.split("No build (")[1].split("Build active (")
    assert "First text (2 of 4 turns): median 5.1 s" in idle
    assert "With successful chat call (n=1): median 8.1 s" in idle
    assert "No successful chat call recorded (n=1): median 2.1 s" in idle
    assert "First useful with a first-beat reaction (n=1): median 0.3 s" in idle
    assert "First text (1 of 3 turns): median 3.4 s" in busy
    assert "With successful chat call (n=1): median 3.4 s" in busy
    assert "No successful chat call recorded" not in busy
    assert "First useful with a first-beat reaction (n=1): median 0.4 s" in busy
    assert all(item not in text for item in CANARIES)


def test_every_reason_an_opener_is_dropped_for_is_counted():
    from dom import openers, started

    topics = (f"Opener dropped: {why}" for why in (started.TURNED_DOWN, started.UNCHECKED))
    for step in (*openers.DROPS.values(), openers.NOT_A_PLAN, openers.NOT_WORTH, openers.NOT_CHECKED, openers.ASKED_QUIET,
                 *topics):
        assert step in turn_report.QUIET_STEPS
