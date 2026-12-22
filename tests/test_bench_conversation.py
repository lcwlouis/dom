"""The outcome of a turn, its first attempt and its side effects can disagree."""

from copy import deepcopy

import pytest

from bench_case_helper import case_by_id, scripted_settings
from dom.bench import conversation, report, verdict
from dom.bench.capture import run_case
from dom.bench.drivers.tool_fit import answer
from dom.bench.cases import Reply


async def capture(case_id, workdir, template, script="scripted"):
    case = case_by_id(case_id)
    calls, outcome = await run_case(case, 0, scripted_settings(workdir, template, script=script))
    return case, {"manifest": {"status": "complete"}, "calls": {case.id: {"0-0": calls}},
                  "outcomes": {case.id: {"0-0": outcome.to_json()}}}


def scored(case, found):
    scores = verdict.score_run(found, [case])
    return scores["cases"][case.id]["repeats"][0]["samples"][0]["conversation"]


async def test_discovery_and_attempt_are_independent_of_effect(tmp_path, bench_template):
    case, found = await capture("tools.remind-weekday", tmp_path, bench_template)
    row = scored(case, found)
    assert row["offered"] and row["requested"] and row["effects"]
    assert row["sent"] and row["readable"] and not row["repair"]
    assert 0 <= row["useful_ms"] <= 1000 * found["outcomes"][case.id]["0-0"]["wall_s"] + 1
    call = found["calls"][case.id]["0-0"][0]
    call["request"]["tools"] = []
    row = scored(case, found)
    assert row["offered"] is False and row["requested"] and row["effects"]


async def test_wrong_private_text_and_right_tool(tmp_path, bench_template):
    case, found = await capture("tools.private-draft", tmp_path, bench_template, "scripted_bad")
    scores = verdict.score_run(found, [case])
    row = scored(case, found)
    assert row["requested"] and row["sent"] and row["effects"] is False
    rendered = report.run_report("private", found["manifest"], scores, [case])
    assert "Conversation samples" in rendered and "Bring two cups" not in rendered
    assert scores["cases"][case.id]["result"] == "FAIL"


@pytest.mark.parametrize("name,readable,repair", [
    ("repair.malformed", False, True),
    ("repair.style-keeps-times", True, True),
    ("social.task-interruption-quiet", True, False),
    ("chat.friend-goodbye", True, False),
    ("chat.owner-long-window", True, False),
])
async def test_reply_stages(name, readable, repair, tmp_path, bench_template):
    case, found = await capture(name, tmp_path, bench_template)
    row = scored(case, found)
    assert row["readable"] is readable and row["repair"] is repair
    assert row["requested"] is None and row["effects"] is None
    if name == "repair.malformed":
        assert row["sent"] and found["outcomes"][case.id]["0-0"]["provenance"]["label"] == "first"


async def test_match_exact_samples_and_rescore_old_capture(tmp_path, bench_template):
    case, found = await capture("tools.remind-weekday", tmp_path, bench_template)
    base = verdict.score_run(found, [case])
    found["outcomes"][case.id]["0-0"]["extra"] = {}
    cand = verdict.score_run(found, [case])
    rows = cand["cases"][case.id]["repeats"][0]["samples"]
    rows.append(deepcopy(rows[0]) | {"sample": "0-1"})
    diff = verdict.compare(base, cand)
    assert diff.conversation["baseline"]["samples"] == diff.conversation["candidate"]["samples"] == 1
    assert diff.conversation["candidate"]["sent"] == (0, 0)
    assert diff.conversation["baseline"]["useful_ms"] == diff.conversation["candidate"]["useful_ms"] == (None, None, 0)
    assert conversation.summary(base)["tools"]["useful_ms"][2] == 1
    rows[0]["conversation"]["useful_ms"] = 0
    matched = conversation.paired(base, cand)
    assert matched["candidate"]["useful_ms"] == (0, 0, 1)
    assert "Matched conversation samples" in report.verdict_report("A", "B", diff, no_judge=True)
    rows.pop(0)
    assert conversation.paired(base, cand) == {}


@pytest.mark.parametrize("name,failed", [
    ("chat.owner-banter-off", "one-bubble"),
    ("chat.owner-active-build", "global.model-answered"),
    ("tools.remind-weekday", "reminder-due"),
    ("tools.task-mode", "task-mode-start"),
    ("tools.search-history", "names-the-code"),
    ("tools.fit.start-desktop-task", "fit-arguments"),
    ("tools.fit.request-guest-desktop", "fit-arguments"),
    ("tools.fit.web-search", "fit-arguments"),
])
async def test_bad_control_reaches_a_real_verdict(name, failed, tmp_path, bench_template):
    case, found = await capture(name, tmp_path, bench_template, "scripted_bad")
    assert all(not call["error"] for call in found["calls"][name]["0-0"])
    case_score = verdict.score_run(found, [case])["cases"][name]
    assert case_score["result"] == "FAIL"
    row = case_score["repeats"][0]["samples"][0]
    assert row["conversation"]["repair"] and row["conversation"]["sent"]
    assert failed in {c["id"] for c in row["checks"] if not c["pass"]}
    if name == "chat.owner-active-build":
        assert row["label"] == "stand-in" and row["flag"] == "queue receipt"
    if name == "tools.fit.start-desktop-task":
        assert row["label"] == "stand-in" and row["flag"] == "desktop status receipt"


async def test_unrecorded_edit_receipt_is_not_a_model_success(tmp_path, bench_template):
    case = case_by_id("chat.owner-active-build")
    settings = scripted_settings(tmp_path, bench_template, replies=[Reply(content=answer("I'll make the dates bold later."))])
    _, outcome = await run_case(case, 0, settings)
    assert outcome.provenance["label"] == "stand-in"
    assert outcome.provenance["reason"] == "revision clarification"
    assert not outcome.tools and not outcome.store["proposals"]


async def test_a_true_status_beside_an_unrecorded_edit_is_attributed(tmp_path, bench_template):
    case = case_by_id("chat.owner-active-build")
    settings = scripted_settings(
        tmp_path, bench_template, replies=[Reply(content=answer("not yet, it is still queued. i'll make the dates bold later."))])
    _, outcome = await run_case(case, 0, settings)
    assert outcome.provenance["label"] == "edited"
    assert [b["text"].splitlines()[0] for b in outcome.delivered["bubbles"]] == ["not yet, it is still queued."]
    assert not outcome.tools and not outcome.store["proposals"]
