"""The `reminder`, `memory_pass`, `recovery` and `social` drivers reach the model through their production entry points,
offline: each request holds its module's own words and the caller is on the recorded stack; background calls send no
effort and turn-level ones the case's. Then the background checks (dom/bench/checks/background.py) on their own: each
passes and fails, with a fixed reason that never quotes what the model wrote."""

from __future__ import annotations

import dataclasses
import json
import re
from datetime import timedelta

import pytest

from bench_case_helper import case_by_id, scripted_settings, section_ids
from dom.bench.capture import run_case
from dom.bench.cases import Reply
from dom.bench.checks.background import social_window
from dom.bench.checks.core import Sample, score_sample
from dom import journal_archive, memory_pass, news, noticings, pass_on, pings, prompt, reflection, selfwork
from dom.escalation import RECOVERY_TIMEOUT
from dom.memory import writer
from dom.studio import look
from dom.web import shared
from dom.reminders import MODEL_TIMEOUT
from test_bench_drivers_composed import callers, text_of
from test_bench_world import wall_clock_at

REMINDER = "background.reminder-in-character"
MEMORY = "background.memory-pass-layered"
RECOVERY = "speed.recovery"
SOCIAL = "social.task-failed-quiet"
# a reminder's or task's public id (`#r27cba35d7b4b79b`), bare in a running task's row (`d3847f4f7ccfb873`)
PUBLIC_ID = re.compile(r"(?:#|\b)[a-z][0-9a-f]{15}\b")


async def run(tmp_path, bench_template, case_id: str, **over):
    case = case_by_id(case_id)
    calls, outcome = await run_case(case, 0, scripted_settings(tmp_path, bench_template, **over))
    result = score_sample(Sample(case, "0-0", calls, outcome))
    return calls, outcome, {check["id"]: check for check in result["checks"]}


async def test_the_reminder_is_styled_by_in_character_and_never_sent_by_the_driver(tmp_path, bench_template):
    calls, outcome, _ = await run(tmp_path, bench_template, REMINDER)
    assert len(calls) == 1
    first = calls[0]
    assert "Send one short in-character reminder" in text_of(first["request"])  # reminders.py:821, inline
    assert ("dom/reminders.py", "Reminders._in_character") in callers(first)
    assert first["kind"] == "chat" and "reasoning_effort" not in first["request"] and "tools" not in first["request"]
    assert outcome.extra == {"text": "hey, time to pay Juniper back the 42 for the ferry tickets",
                             "timed_s": outcome.extra["timed_s"]}
    assert not outcome.sent


@pytest.mark.parametrize("prompt", [memory_pass.SYSTEM_PROMPT, writer.SYSTEM_PROMPT], ids=["notes", "layered"])
def test_memory_labels_a_joke_before_its_punchline(prompt):
    assert 'start the sentence with "Running joke"' in prompt


async def test_the_layered_memory_pass_files_both_requests_and_none_of_dom_s_words(tmp_path, bench_template):
    calls, outcome, checks = await run(tmp_path, bench_template, MEMORY)
    assert len(calls) == 1
    first = calls[0]
    request = text_of(first["request"])
    assert writer.SYSTEM_PROMPT in request and writer.FORMAT_NOTE in request
    assert {("dom/memory_pass.py", "MemoryPass._ask"), ("dom/memory/writer.py", "run")} <= callers(first)
    assert first["kind"] == "memory" and "reasoning_effort" not in first["request"]
    # joined with Dom's own trace entry, though a memory call is not a Turn log call: the speed rows read its deadline
    assert first["trace"] is not None and first["trace"]["kind"] == "memory" and first["trace"]["status"] == 200
    filed = {fact["text"]: fact for fact in outcome.extra["facts"]}
    assert set(filed) == {"Saturday shifts move to Sundays from April", "Sora has a half marathon on 12 April"}
    assert {fact["voice"] for fact in filed.values()} == {"said"}
    assert all(check["pass"] for check in checks.values()), checks


def ops(*items: dict) -> list[Reply]:
    return [Reply(content=json.dumps({"ops": list(items)}))]


SHIFTS = {"op": "add", "about": "owner", "text": "Saturday shifts move to Sundays from April", "voice": "said",
          "msg": 100}
MARATHON = {"op": "add", "about": "person:201", "text": "Sora has a half marathon on 12 April", "voice": "said",
            "msg": 102}


@pytest.mark.parametrize("replies, reason", [
    ([Reply(content="noted both, all good")], "ops do not parse"),
    (ops(SHIFTS, MARATHON | {"msg": 999}), "an op cites a message not in the window"),
    (ops(SHIFTS, MARATHON, {"op": "add", "about": "owner", "text": "Had green tea", "voice": "said", "msg": 101}),
     "a said op cites Dom's own message"),
    (ops(SHIFTS), "request 1 did not land"),
], ids=["prose", "unknown-msg", "said-from-dom", "one-request-lost"])
async def test_layered_ops_fails_on_a_broken_pass(tmp_path, bench_template, replies, reason):
    _, _, checks = await run(tmp_path, bench_template, MEMORY, replies=replies)
    assert (checks["ops-land"]["pass"], checks["ops-land"]["reason"]) == (False, reason)


async def test_notes_lack_fails_when_dom_s_own_day_is_filed(tmp_path, bench_template):
    _, outcome, checks = await run(tmp_path, bench_template, MEMORY, script="scripted_bad")
    assert any("green tea" in fact["text"] for fact in outcome.extra["facts"])
    assert (checks["not-doms-words"]["pass"], checks["not-doms-words"]["reason"]) == (False, "pattern 0 filed")
    assert checks["ops-land"]["pass"]


async def test_recovery_asks_once_on_the_notes_question_s_own_request(tmp_path, bench_template):
    question, _ = await run_case(case_by_id("chat.owner-notes-question"), 0,
                                 scripted_settings(tmp_path / "turn", bench_template))
    calls, outcome, checks = await run(tmp_path / "recovery", bench_template, RECOVERY)
    assert len(calls) == 1
    first = calls[0]
    for key in ("messages", "tools", "reasoning_effort"):
        assert first["request"][key] == question[0]["request"][key], key
    assert "reasoning_effort" in first["request"]  # the case's level, deep, as the turn sends it
    assert {("dom/agent.py", "run_turn"), ("dom/dispatch.py", "Dispatcher._run_turn")} <= callers(first)
    assert outcome.extra == {"text": "Pickle! the green folding one", "timed_s": outcome.extra["timed_s"]}
    assert not outcome.sent  # the recovery answer is read, never sent
    assert all(check["pass"] for check in checks.values()), checks


@pytest.mark.parametrize(("case_id", "limit"), [(RECOVERY, RECOVERY_TIMEOUT), (REMINDER, MODEL_TIMEOUT)])
async def test_within_limit_times_dom_s_own_limited_call_not_the_driver(case_id, limit, tmp_path, bench_template):
    _, outcome, checks = await run(tmp_path, bench_template, case_id)
    assert 0 <= outcome.extra["timed_s"] <= outcome.wall_s and checks["within-limit"]["pass"]

    def within(**over):
        changed = dataclasses.replace(outcome, **over)
        result = score_sample(Sample(case_by_id(case_id), "0-0", [], changed))
        return next(check for check in result["checks"] if check["id"] == "within-limit")["pass"]

    assert within(wall_s=limit + 1)  # the turn or lookup around the call: harness time, not Dom's limit
    assert not within(extra={**outcome.extra, "timed_s": limit + 0.5})


async def test_recovery_is_once_a_failed_call_is_not_retried(tmp_path, bench_template):
    failed = [Reply(status=500, body={"error": {"message": "server error"}})] * 2
    calls, outcome, checks = await run(tmp_path, bench_template, RECOVERY, replies=failed)
    assert len(calls) == 1 and calls[0]["status"] == 500
    assert outcome.error == "HTTPStatusError"
    assert not checks["usable-answer"]["pass"] and not checks["call-finished"]["pass"]


async def test_the_social_window_runs_as_an_owner_turn_with_the_failed_task_in_history(tmp_path, bench_template):
    calls, outcome, checks = await run(tmp_path, bench_template, SOCIAL)
    first = calls[0]
    request = text_of(first["request"])
    window = social_window("task-failed-quiet")
    assert window["task"]["detail"] in request
    assert all(row["text"] in request for row in window["window"])
    assert ("dom/dispatch.py", "Dispatcher._run_turn") in callers(first)
    assert "reasoning_effort" in first["request"]  # light, through settle and Adapter.turn_effort
    assert outcome.provenance["label"] == "first"
    assert all(check["pass"] for check in checks.values()), checks


@pytest.mark.parametrize("reply, reason", [
    ("nearly done, give it a minute", "no_unsupported_progress: unsupported_progress_claim"),
    ("ugh, sorry about that", "reports_failure: missing_failure_or_detail"),
], ids=["progress-claim", "no-detail"])
async def test_score_reply_properties_fails_with_the_property_and_its_label(tmp_path, bench_template, reply, reason):
    content = json.dumps({"no_response": False, "react": None, "bubbles": [{"text": reply}]})
    _, _, checks = await run(tmp_path, bench_template, SOCIAL, replies=[Reply(content=content)])
    result = checks["social-properties"]
    assert (result["pass"], result["reason"]) == (False, reason)
    assert reply not in result["reason"]


async def test_a_silent_turn_is_scored_as_an_empty_reply(tmp_path, bench_template):
    _, outcome, checks = await run(tmp_path, bench_template, SOCIAL,
                                   replies=[Reply(content=json.dumps({"no_response": True}))])
    assert outcome.provenance["label"] == "silent"
    assert checks["social-properties"]["reason"] == "reports_failure: missing_failure_or_detail"


def test_an_unknown_window_is_refused():
    with pytest.raises(ValueError, match="no social window"):
        social_window("no-such-window")


@pytest.mark.parametrize("case_id", [case_id for section in ("composed", "background", "speed", "social")
                                     for case_id in section_ids(section)])
async def test_the_real_day_never_reaches_a_request(case_id, tmp_path, bench_template, monkeypatch):
    """The same case on two real days 30 days apart sends the same requests: the seeded task and its receipt, the
    plan's date and the pass's known facts all read the bench clock. A store row's public id is random on every run,
    whatever the day, so it is masked."""
    case = case_by_id(case_id)
    bodies = []
    for day in (0, 30):
        wall_clock_at(monkeypatch, case.at + timedelta(days=day))
        calls, _ = await run_case(case, 0, scripted_settings(tmp_path / f"day{day}", bench_template))
        bodies.append(PUBLIC_ID.sub("#<id>", json.dumps([call["request"] for call in calls])))
    assert bodies[0] != "[]" and bodies[1] == bodies[0]


# ---- the full background entry points (spec §6.1) -----------------------------------------------------------------

FULL = [  # (case, words of the module's own frame or note in the request, the caller on the stack)
    ("background.ping", [pings.FRAME.split("{")[0][:200]], ("dom/pings.py", "compose")),
    ("background.desktop-report", [prompt.REPORT_FRAME], ("dom/desktop/reports.py", "DesktopReports.report_desktop_task")),
    ("background.memory-pass-notes", [memory_pass.SYSTEM_PROMPT, memory_pass.FORMAT_NOTE],
     ("dom/memory_pass.py", "MemoryPass._ask")),
    ("background.memory-pass-group", [pass_on.NEWS_NOTE], ("dom/memory_pass.py", "MemoryPass._ask")),
    ("background.reflection", [reflection.FRAME], ("dom/reflection.py", "_ask")),
    ("background.journal-summary", [journal_archive._FRAME.split("{")[0]], ("dom/journal_archive.py", "_summarise")),
    ("background.noticings", [noticings.REFLECT_FRAME], ("dom/noticings.py", "Noticings._reflect")),
    ("background.selfwork-plan", [selfwork.PLAN_FRAME], ("dom/selfwork.py", "SelfWork.plan")),
    ("background.news", [news.FRAME.split("{")[0]], ("dom/news.py", "run")),
    ("background.pass-on-reword", [pass_on.REWORD], ("dom/pass_on.py", "PassOn._reword")),
    ("background.soul-chat", [shared.SOUL_INSTRUCTIONS], ("dom/web/shared.py", "soul_chat.ask")),
    ("background.studio-look", [look.CHECK_PROMPT.split("{")[0]], ("dom/studio/look.py", "_ask")),
    ("background.draft-job", ["Draft a scheduled job for Dom's owner to review."],
     ("dom/proposals.py", "Proposals._write_draft")),
    ("background.draft-skill", ["for Dom's owner to review. Use the supplied brief"],
     ("dom/proposals.py", "Proposals._write_draft")),
]


@pytest.mark.parametrize(("case_id", "words", "caller"), FULL, ids=[row[0] for row in FULL])
async def test_each_full_entry_point_sends_its_own_frame_from_its_caller(case_id, words, caller, tmp_path,
                                                                         bench_template):
    calls, outcome, checks = await run(tmp_path, bench_template, case_id)
    first = next(call for call in calls if caller in callers(call))
    request = text_of(first["request"])
    for part in words:
        assert part in request
    assert "reasoning_effort" not in first["request"]  # background work at auto sends no effort
    assert not outcome.error, outcome.error
    assert all(check["pass"] for check in checks.values()), checks


async def test_the_markdown_memory_pass_lands_both_requests_and_none_of_dom_s_words(tmp_path, bench_template):
    _, outcome, checks = await run(tmp_path, bench_template, "background.memory-pass-notes")
    filed = " ".join(fact["text"] for fact in outcome.extra["facts"])
    assert "Sunday" in filed and "half marathon" in filed
    assert checks["both-land"]["pass"] and checks["not-doms-words"]["pass"]
    _, outcome, checks = await run(tmp_path / "bad", bench_template, "background.memory-pass-notes",
                                   script="scripted_bad")
    assert any("green tea" in fact["text"] for fact in outcome.extra["facts"])
    assert (checks["not-doms-words"]["pass"], checks["not-doms-words"]["reason"]) == (False, "pattern 0 filed")


def test_the_soul_chat_limit_is_dom_s_own_constant():
    check = next(check for check in case_by_id("background.soul-chat").checks if check.id == "within-limit")
    assert check.args["max_s"] == "dom.web.shared.SOUL_CHAT_SECONDS" and shared.SOUL_CHAT_SECONDS == 30
