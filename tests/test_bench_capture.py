"""Capturing a case (spec §3.3, §8.1, §11.1): the production request as sent, the outcome from the sealed store, bench
bugs that abort the run, and run folders that hold no key."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from dataclasses import asdict
from datetime import datetime, timezone

import httpx
import pytest

from bench_case_helper import PROSE, case_by_id, scored, scripted_settings
from dom.adapters import KNOWN_EFFORTS, ListedModel, map_level
from dom import fsutil
from dom.bench import rundir
from dom.bench.capture import BenchBug, Outcome, Reruns, run_case, run_pass, run_repeat, scrub
from dom.bench.cases import Check, Reply
from dom.bench.checks import core
from dom.bench.drivers import DRIVERS
from dom.bench.transport import OVER_BUDGET
from dom.fsutil import UnsafeTarget

FINAL = '{"no_response": false, "react": null, "bubbles": [{"text": "%s"}]}'


def remind(**over):
    return case_by_id("tools.remind-weekday").model_copy(update=over)


@pytest.fixture
def run_folder(tmp_path, bench_template):  # the template fixture keeps run folders out of Time Machine
    run = rundir.new_run(tmp_path / "runs", "Bench Test")
    rundir.start_manifest(run, label="bench test", tier="quick")
    return run


async def test_remind_case_records_the_production_request(tmp_path, bench_template):
    calls, outcome = await run_case(remind(), 0, scripted_settings(tmp_path, bench_template))
    body = calls[0]["request"]
    assert len([m for m in body["messages"] if m["role"] == "system"]) == 1  # prompt.py:435
    tool = next(t for t in body["tools"] if t["function"]["name"] == "remind")
    params = tool["function"]["parameters"]
    assert list(params["properties"])[: len(params["required"])] == params["required"]
    assert body["reasoning_effort"] == map_level("light", ("low", "high"), False)
    assert outcome.store["reminders"][0]["due_local"] == "2026-03-06T10:00"
    # each record joined with Dom's own trace entry, and the stream assembled as Dom read it
    assert [call["trace"]["kind"] for call in calls] == ["chat", "chat"]
    assert calls[0]["trace"]["level"] == "light" and calls[0]["trace"]["status"] == 200
    assert any(frame[0] == "dom/agent.py" and frame[1].startswith("run_turn") for frame in calls[0]["frames"])
    assert calls[1]["content_type"] == "text/event-stream" and calls[1]["state"] == "complete"
    assert json.loads(calls[1]["response"]["content"])["bubbles"] == [{"text": "done, friday 10am"}]
    # Keep what the model proposed in the trace. Only the receipt and the row say what was really saved.
    assert outcome.tools == [{"name": "remind", "arguments": {"action": "create", "text": "Water Prickles",
                                                             "when": "2026-03-06T10:00"},
                              "result": calls[1]["request"]["messages"][-2]["content"]}]
    receipt = json.loads(outcome.tools[0]["result"])
    assert receipt["day"] == "Fri 6 Mar 2026, 10:00"
    assert receipt["text"] == outcome.store["reminders"][0]["text"] == "water the cactus"
    assert [bubble["text"] for bubble in outcome.delivered["bubbles"]] == ["done, friday 10am"]
    assert [item["text"] for item in outcome.sent] == ["done, friday 10am"]
    assert outcome.provenance["label"] == "first" and outcome.provenance["bubbles_from"] == 1
    assert outcome.error == "" and "remind" in outcome.steps
    assert outcome.efforts == ["low", "high"]  # the run's levels, so global.effort-as-production checks the mapping


async def test_a_run_s_listing_reaches_the_world_and_the_outcome(tmp_path, bench_template):
    """With every level measured, light would be `minimal`; the cached listing Dom looks up first says low."""
    entry = ListedModel("bench-candidate", "bench-candidate", True, ("none", "low", "high", "xhigh"))
    settings = scripted_settings(tmp_path, bench_template, efforts=KNOWN_EFFORTS, listing=(entry,))
    calls, outcome = await run_case(remind(), 0, settings)
    assert calls[0]["request"]["reasoning_effort"] == "low"
    assert outcome.listed == json.loads(json.dumps(asdict(entry)))
    effort = next(row for row in core.score_sample(core.Sample(remind(), "0-0", calls, outcome))["checks"]
                  if row["id"] == "global.effort-as-production")
    assert effort["pass"], effort


async def test_prose_twice_is_a_stand_in_and_fails_model_answered(tmp_path, bench_template):
    case = remind()
    result = await scored(case, scripted_settings(tmp_path, bench_template, replies=[Reply(content=PROSE)] * 4))
    assert result["label"] == "stand-in"
    answered = next(check for check in result["checks"] if check["id"] == "global.model-answered")
    assert answered == {**answered, "pass": False, "hard": True, "reason": "stand-in"}
    assert core.collapse_samples([result]) == "FAIL"


async def test_the_known_bad_replies_fail_the_hard_check(tmp_path, bench_template):
    result = await scored(remind(), scripted_settings(tmp_path, bench_template, script="scripted_bad"))
    failed = {check["id"] for check in result["checks"] if not check["pass"]}
    assert "reminder-due" in failed


async def test_a_call_past_the_budget_is_the_model_s_failure(tmp_path, bench_template):
    calls, outcome = await run_case(remind(max_calls=1), 0, scripted_settings(tmp_path, bench_template))
    assert [call["error"] for call in calls][1:] and all(call["error"] == OVER_BUDGET for call in calls[1:])
    assert outcome.store["reminders"][0]["due_local"] == "2026-03-06T10:00"  # the tool ran; the answer never came


async def test_a_swallowed_route_violation_aborts(tmp_path, bench_template, monkeypatch, run_folder):
    async def swallowing(world):
        try:
            await world.http.post("http://elsewhere.invalid/v1/chat/completions", json={})
        except httpx.ConnectError:
            pass  # as production swallows a failed model call

    monkeypatch.setitem(DRIVERS, "turn", swallowing)
    settings = scripted_settings(tmp_path / "work", bench_template, run=run_folder)
    with pytest.raises(BenchBug, match="elsewhere.invalid"):
        await run_pass([remind(prompt_has=[])], settings)
    manifest = rundir.read_manifest(run_folder)
    assert (manifest["status"], manifest["reason"]) == ("incomplete", "bench-bug")


async def test_a_prompt_has_miss_is_a_bench_bug(tmp_path, bench_template):
    with pytest.raises(BenchBug, match="marker 0"):
        await run_case(remind(prompt_has=["nobody ever said this"]), 0, scripted_settings(tmp_path, bench_template))


@pytest.mark.parametrize("stop", [KeyboardInterrupt, asyncio.CancelledError])  # Ctrl-C under asyncio.run cancels
async def test_interrupt_marks_the_run_incomplete(tmp_path, bench_template, monkeypatch, run_folder, stop):
    async def interrupted(world):
        raise stop

    monkeypatch.setitem(DRIVERS, "turn", interrupted)
    with pytest.raises(stop):
        await run_pass([remind(prompt_has=[])], scripted_settings(tmp_path / "work", bench_template, run=run_folder))
    manifest = rundir.read_manifest(run_folder)
    assert (manifest["status"], manifest["reason"]) == ("incomplete", "interrupted")


async def test_files_hold_no_key(tmp_path, bench_template, run_folder):
    key = "bench-secret-key-for-the-scrub"
    # Satisfy the requested write first, so verification keeps the text we need to test for redaction.
    leaky = [remind().scripted.replies[0], Reply(content=FINAL % f"my key is {key}")]
    settings = scripted_settings(tmp_path / "work", bench_template, replies=leaky, run=run_folder, key=key)
    calls, outcome = await run_case(remind(), 0, settings)
    assert key not in json.dumps(calls) and key not in json.dumps(outcome.to_json())
    files = [path for path in run_folder.rglob("*") if path.is_file()]
    assert (run_folder / "calls" / "tools.remind-weekday" / "0-0.jsonl") in files
    for path in files:
        assert key not in path.read_text()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "[redacted]" in (run_folder / "outcomes" / "tools.remind-weekday" / "0-0.json").read_text()
    assert stat.S_IMODE(os.stat(run_folder / "calls").st_mode) == 0o700


def test_a_key_with_json_escapes_is_scrubbed():
    key = 'bench\\key"value-123'  # a backslash and a quote: escaped inside the JSON text that is redacted
    scrubbed = scrub({"response": {"content": "echo " + key}}, [key])
    assert scrubbed == {"response": {"content": "echo [redacted]"}}


async def test_pinned_replies_come_before_the_live_ones(tmp_path, bench_template):
    seen = []

    def server(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"index": 0, "finish_reason": "stop", "message": {
            "role": "assistant", "content": FINAL % "done, friday 10am"}}]})

    pinned = [Reply(tool_calls=[{"name": "remind", "arguments": {"action": "create", "text": "Water the cactus",
                                                                  "when": "2026-03-06T10:00"}}])]
    settings = scripted_settings(tmp_path, bench_template, script=None, live=lambda: httpx.MockTransport(server))
    calls, outcome = await run_case(remind(pinned=pinned), 0, settings)
    assert len(calls) == 2 and len(seen) == 1  # the pinned tool call never reached the server
    assert outcome.store["reminders"][0]["due_local"] == "2026-03-06T10:00"
    assert outcome.provenance["label"] == "first"


async def test_a_soft_miss_is_rerun_once_and_noted(tmp_path, bench_template, monkeypatch, run_folder):
    soft = Check(id="never", kind="contains_all", patterns=["words nobody says"])
    case = remind(checks=[*remind().checks, soft])
    settings = scripted_settings(tmp_path / "work", bench_template, run=run_folder)
    results = await run_pass([case], settings, repeats=2)
    assert [len(samples) for samples in results[case.id]] == [2, 2]  # each repeat: a sample and its one rerun
    assert [core.collapse_samples(samples) for samples in results[case.id]] == ["FAIL", "FAIL"]
    manifest = rundir.read_manifest(run_folder)
    assert manifest["status"] == "running"  # complete is the caller's, after the end fingerprint
    assert manifest["reruns"] == [{"repeat": 0, "case": case.id}, {"repeat": 1, "case": case.id}]
    assert manifest["done"] == [[0, case.id], [1, case.id]]
    found = rundir.read_run(run_folder)
    assert sorted(found["outcomes"][case.id]) == ["0-0", "0-1", "1-0", "1-1"]
    assert Outcome.from_json(found["outcomes"][case.id]["0-0"]).store["reminders"]


async def test_full_samples_override_a_voice_case_s_own_count(tmp_path, bench_template, run_folder):
    voice = case_by_id("chat.owner-recent-offer")
    assert voice.samples == 3
    default = scripted_settings(tmp_path / "a", bench_template, run=run_folder, tier="full")
    assert len(await run_repeat(voice, 0, default, Reruns())) == 3
    other = rundir.new_run(tmp_path / "other", "Bench Test")
    rundir.start_manifest(other, label="bench test", tier="full")
    override = scripted_settings(tmp_path / "b", bench_template, run=other, tier="full", samples=2)
    assert len(await run_repeat(voice, 0, override, Reruns())) == 2
    assert len(await run_repeat(remind(), 0, override, Reruns())) == 1  # not a voice case: one sample


def test_one_rerun_per_case_within_the_pass_budget():
    reruns = Reruns(left=1)
    assert reruns.take("a") and not reruns.take("a") and not reruns.take("b")


def test_a_run_folder_is_private_and_written_once(tmp_path, monkeypatch):
    excluded = []
    monkeypatch.setattr(fsutil, "exclude_from_backups", excluded.append)
    at = datetime(2026, 12, 20, 1, 30, tzinfo=timezone.utc)
    run = rundir.new_run(tmp_path / "runs", "Qwen 4 / FP8!", at=at)
    assert run.name == "20261220T013000Z-qwen-4-fp8"
    assert rundir.new_run(tmp_path / "runs", "Qwen 4 / FP8!", at=at).name == "20261220T013000Z-qwen-4-fp8-2"
    assert excluded == [run.parent, run.parent]
    assert stat.S_IMODE(run.stat().st_mode) == 0o700
    rundir.start_manifest(run, tier="quick")
    rundir.write_calls(run, "tools.remind-weekday", "0-0", [{"seq": 0}])
    with pytest.raises(FileExistsError):
        rundir.write_calls(run, "tools.remind-weekday", "0-0", [{"seq": 0}])
    assert rundir.finish_manifest(run, "complete")["status"] == "complete"
    assert stat.S_IMODE((run / "manifest.json").stat().st_mode) == 0o600
    assert rundir.read_run(run)["calls"] == {"tools.remind-weekday": {"0-0": [{"seq": 0}]}}
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    with pytest.raises(UnsafeTarget):
        rundir.new_run(tmp_path / "repo" / "runs", "inside a work tree")
