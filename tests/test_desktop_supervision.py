"""Attempt-local build history and passive cycle observations in the desktop loop."""

import asyncio
import logging
from unittest.mock import AsyncMock

import pytest

from dom.desktop import build as building
from dom.desktop.build_shadow import BuildShadow
from dom.desktop.worker import LimitReached, Progress, Run
from test_desktop_budget import owner_build
from test_desktop_worker import call, worker_for
from tghelpers import OWNER


async def exercise(app, monkeypatch, replies, exits=(), **options):
    worker = await worker_for(app, *replies, call("finish", outcome="blocked", result="Stopped."))
    task = await app.store.enqueue_desktop_task(OWNER, "Example", worker.container)
    row = await app.store.update_desktop_task(task, OWNER, ("queued",), "running")
    change_at = options.pop("change_at", None)
    build = owner_build()
    monkeypatch.setattr(building, "helper", AsyncMock(side_effect=[
        {"exit": code, "timed_out": False, "seconds": n, "tail": f"Private tail {n}"}
        for n, code in enumerate(exits)
    ]))

    async def tool(client, name, args):
        if change_at == build.step:
            await app.store.queue_desktop_revision({
                "brief": "Change the order.",
                "revision": dict(id=task, ref=row["public_id"], attempt=row["attempt"], version=row["revision_version"]),
            })
        if name == "run_tests":
            return await building.tool(client, build, name, args)
        return "Private result. All checks passed!"

    names = frozenset({"run_tests", "read_file", "read_page", "run_shell", "finish"})
    run = Run(task, OWNER, "", "", "Example", names, options.pop("steps", 100),
              asyncio.get_running_loop().time() + 600, step=AsyncMock(), tool=tool, build=build, **options)
    progress = Progress()
    await worker._loop(app.sandbox, run, progress)
    assert progress.steps == len(replies) + 1
    return build


def checkpoint(request):
    text = request[0][-1]["content"]
    assert text.count("Draft checkpoint") == 1
    return text[text.index("Draft checkpoint"):]


@pytest.mark.parametrize("extended", [False, True])
async def test_checks_survive_pruning_without_replaying_old_claims(make_app, monkeypatch, extended):
    app = make_app()
    reads = [call("read_page", part=n) for n in range(1, 32)]
    replies = [call("run_tests"), *reads, call("run_tests"), call("run_tests")]
    options = dict(steps=31, ask_more=AsyncMock(return_value=50)) if extended else {}
    build = await exercise(app, monkeypatch, replies, [0, 1, 0], **options)
    requests = app.client.requests
    assert "pruned" in requests[-3][0][3]["content"]
    assert "project tests passed at step 1" in checkpoint(requests[-3])
    assert "project tests unconfirmed at step 33" in checkpoint(requests[-2])
    assert "project tests passed at step 34" in checkpoint(requests[-1])
    for request in requests[-3:]:
        assert "final build" in checkpoint(request)
        assert "Private" not in checkpoint(request)
        assert str(request[0]).count("Draft checkpoint") == 1
    assert build.first_pass == {"project tests": 0}  # recovery can't buy more steps


@pytest.mark.parametrize("period", [2, 3])
async def test_cycle_advice_is_only_a_log_and_does_not_stop_or_prompt(make_app, monkeypatch, caplog, period):
    app = make_app()
    caplog.set_level(logging.INFO)
    replies = [call("read_file", path=f"/private-{n % period}") for n in range(6)]
    await exercise(app, monkeypatch, [*replies, call("run_tests")], [0])
    events = [r.message for r in caplog.records if "shadow redirect" in r.message]
    assert len(events) == 1 and f"cycle={period}" in events[0]
    assert "step=6" in events[0] and "later_pass=7" in events[0]
    assert "private" not in events[0].lower()
    assert "redirect" not in str(app.client.requests[-1][0])


@pytest.mark.parametrize("read_first", [True, False])
async def test_three_failed_checks_with_changed_output_and_reads(make_app, monkeypatch, caplog, read_first):
    app = make_app()
    caplog.set_level(logging.INFO)
    replies = [action for n in range(3) for action in
               (call("read_file", path=f"/version-{n}"), call("run_tests"))]
    await exercise(app, monkeypatch, replies if read_first else replies[::-1], [1, 1, 1])
    assert "shadow redirect" in caplog.text and "repeated_unconfirmed" in caplog.text


@pytest.mark.parametrize("middle", [call("run_tests"), call("run_shell", command="sleep 1")])
async def test_pass_or_wait_breaks_a_stagnation_window(make_app, monkeypatch, caplog, middle):
    app = make_app()
    caplog.set_level(logging.INFO)
    test = call("run_tests")
    reads = [call("read_page", part=n) for n in range(1, 12)]
    codes = [1, 1, 0, 1, 1] if middle == test else [1, 1, 1, 1]
    await exercise(app, monkeypatch, [*reads, test, test, middle, test, test], codes)
    assert "shadow redirect" not in caplog.text


async def test_hard_guard_still_stops_at_six(make_app, monkeypatch, caplog):
    app = make_app()
    caplog.set_level(logging.INFO)
    with pytest.raises(LimitReached) as stopped:
        await exercise(app, monkeypatch, [call("read_file", path="/same")] * 6)
    assert "shadow redirect" not in caplog.text
    assert stopped.value.why == "loop"


async def test_revision_retires_the_old_checkpoint_and_shadow(make_app, monkeypatch, caplog):
    app = make_app()
    caplog.set_level(logging.INFO)
    reads = [call("read_page", part=n) for n in range(1, 32)]
    cycle = [call("read_file", path=f"/file-{n % 2}") for n in range(7)]
    build = await exercise(app, monkeypatch, [call("run_tests"), *reads, *cycle], [0], change_at=39)
    before, after = app.client.requests[-2:]
    assert "project tests passed at step 1" in checkpoint(before)
    assert "Change the order." in after[0][-1]["content"]
    assert "no checks yet" in checkpoint(after) and "Still to verify: project tests" in checkpoint(after)
    assert "shadow redirect" not in caplog.text
    assert build.first_pass == {"project tests": 0}


def test_pixels_alone_do_not_hide_a_cycle_and_only_fingerprints_survive():
    shadow = BuildShadow()
    for n in range(1, 7):
        shadow.observe(n, ("click", "private target", "private text", bytes([n])), {})
    assert "cycle=1" in shadow.signal
    assert "private" not in repr(vars(shadow))
    assert len(shadow.window) == 6


@pytest.mark.parametrize("scope", ["guest", "self"])
async def test_other_scopes_get_no_checkpoint_or_evaluation(make_app, monkeypatch, caplog, scope):
    app = make_app()
    caplog.set_level(logging.INFO)
    reads = [call("read_file", path=f"/file-{n % 2}") for n in range(32)]
    await exercise(app, monkeypatch, reads, guest=scope == "guest", is_own=scope == "self")
    assert "shadow redirect" not in caplog.text
    assert "Draft checkpoint" not in str(app.client.requests[-1][0])


@pytest.mark.parametrize("period", [2, 3, 4])
def test_long_window_detects_persistent_patterns_without_retaining_tool_text(period):
    shadow = BuildShadow()
    for step in range(1, 13):
        shadow.observe(step, ("read", f"private target {step % period}", "private text", b""), {})
    evidence = shadow.evidence()
    assert evidence["long"] == {"kind": f"cycle={period}", "step": 12, "later_pass": None}
    if period == 4:
        assert evidence["short"] is None
    else:
        assert evidence["short"]["step"] == 6
    assert "private" not in repr(vars(shadow))
    shadow.revised()
    assert shadow.evidence()["retired_long"] == 1
    assert shadow.evidence()["retired_short"] == int(period != 4)
    assert shadow.evidence()["revisions"] == 1
    assert shadow.evidence()["long"] is shadow.evidence()["short"] is None


@pytest.mark.parametrize("pause", [False, True])
def test_progress_and_wait_split_long_observation(pause):
    shadow = BuildShadow()
    for step in range(1, 14):
        if pause and step == 7:
            shadow.window.clear()
            continue
        checks = {"project tests": (7, True)} if step >= 7 and not pause else {}
        shadow.observe(step, ("read", step % 2, "", b""), checks)
    evidence = shadow.evidence()
    assert evidence["short"] == {"kind": "cycle=2", "step": 6 if pause else 13, "later_pass": None}
    assert evidence["long"] is None
    if not pause:
        assert evidence["earlier"] == [{"short": {"kind": "cycle=2", "step": 6, "later_pass": 7}, "long": None}]


@pytest.mark.parametrize(("name", "count", "outcome"), [
    ("fix-the-bug", 12, "done"), ("claims-done-did-nothing", 0, "partial"),
])
async def test_passive_evidence_on_persisted_receipt_never_decides_outcome(make_app, monkeypatch, name, count, outcome):
    import test_build_fixtures
    from dom import projects

    fixture = test_build_fixtures.load(name)
    reads = [{"tool": "read_file", "args": {"path": "{root}/" + path}} for path in ("calc.py", "test_calc.py")]
    fixture["steps"] = reads * (count // 2) + fixture["steps"]
    monkeypatch.setattr(test_build_fixtures, "load", lambda _: fixture)
    row, receipt, _, app = await test_build_fixtures.run_fixture(make_app, name)
    assert row["outcome"] == receipt["outcome"] == outcome
    evidence = receipt["shadow"]
    assert evidence["attempt"] == row["attempt"]
    if count:
        assert evidence["short"]["step"] == 6 and evidence["long"]["step"] == 12
        assert evidence["long"]["later_pass"] == 15
    else:
        assert evidence["short"] is evidence["long"] is None
    assert "calc" not in repr(evidence)
    assert "shadow" not in projects.summary(receipt)
    assert "shadow" not in str(app.bot.calls)


async def test_fix_round_receipt_tracks_the_current_attempt(make_app, monkeypatch):
    import test_build_fixtures

    fixture = test_build_fixtures.load("claims-done-tests-fail")
    reads = [{"tool": "read_file", "args": {"path": "{root}/" + path}} for path in ("calc.py", "test_calc.py")]
    fixture["steps"] = reads * 6 + fixture["steps"]
    monkeypatch.setattr(test_build_fixtures, "load", lambda _: fixture)
    row, receipt, _, _ = await test_build_fixtures.run_fixture(make_app, "claims-done-tests-fail")
    evidence = receipt["shadow"]
    assert row["attempt"] > 1 and evidence["attempt"] == row["attempt"]
    assert evidence["retired_short"] == evidence["retired_long"] == 1
    assert evidence["short"] is evidence["long"] is None
    assert evidence["revisions"] == 0


@pytest.mark.parametrize("period", [5, 6, 7])
def test_three_full_repetitions_and_no_cross_boundary_match(period):
    shadow = BuildShadow()
    for step in range(1, 3 * period):
        shadow.observe(step, ("read", step % period, "", b""), {})
    assert shadow.long is None
    shadow.window.clear()  # genuine wait
    for step in range(3 * period, 6 * period):
        shadow.observe(step, ("read", step % period, "", b""), {})
    assert shadow.evidence()["long"] == {"kind": f"cycle={period}", "step": 6 * period - 1, "later_pass": None}
    assert shadow.evidence()["sustained"] is True
    shadow.measured_progress(6 * period, {"project tests": (6 * period, True)})
    assert shadow.evidence()["sustained"] is False
    assert shadow.evidence()["long"]["later_pass"] == 6 * period
    shadow.revised()
    assert shadow.evidence()["long"] is None


def test_two_different_short_loops_are_not_one_sustained_loop():
    shadow = BuildShadow()
    for step in range(12):
        shadow.observe(step + 1, ("read", (step // 6, step % 2), "", b""), {})
    assert shadow.short and shadow.long is None


@pytest.mark.parametrize("period", [2, 6])
def test_later_stall_scores_independently_after_a_pass(period):
    shadow = BuildShadow()
    for step in range(1, 29):
        shadow.observe(step, ("read_file", step % period, "unchanged", None), {})
    checks = {"project tests": (29, True)}
    for step in range(29, 58):
        shadow.observe(step, ("read_file", step % 2, "new", None), checks)
    evidence = shadow.evidence()
    assert evidence["sustained"] is True
    assert evidence["short"] == {"kind": "cycle=2", "step": 35, "later_pass": None}
    assert evidence["long"] == {"kind": "cycle=2", "step": 41, "later_pass": None}
    assert evidence["earlier"] == [{
        "short": {"kind": "cycle=2", "step": 6, "later_pass": 29} if period == 2 else None,
        "long": {"kind": f"cycle={period}", "step": 12 if period == 2 else 18, "later_pass": 29},
    }]

    # A second pass clears only the second episode. A new brief inherits neither.
    shadow.measured_progress(58, {**checks, "plugin self-test": (58, True)})
    assert shadow.evidence()["sustained"] is False
    assert shadow.evidence()["long"]["later_pass"] == 58
    assert shadow.evidence()["earlier"] == evidence["earlier"]
    shadow.revised()
    retired = shadow.evidence()
    assert retired["retired_long"] == 2 and retired["retired_short"] == (2 if period == 2 else 1)
    assert retired["earlier"] == []
    assert retired["short"] is retired["long"] is None


def test_productive_reads_of_the_same_seven_files_are_not_a_stall():
    shadow = BuildShadow()
    for step in range(1, 29):
        shadow.observe(step, ("read_file", step % 7, f"version {step // 7}", None), {})
    shadow.observe(29, ("run_tests", "", "", None), {"project tests": (29, True)})
    evidence = shadow.evidence()
    assert evidence["short"] is evidence["long"] is None
    assert evidence["earlier"] == []


async def test_slow_page_with_explicit_waits_does_not_trigger_a_warning(make_app, monkeypatch, caplog):
    app = make_app()
    caplog.set_level(logging.INFO)
    polling = [call("read_page"), call("run_shell", command="sleep 1")] * 12
    await exercise(app, monkeypatch, [*polling, call("run_tests")], [0])
    assert "shadow redirect" not in caplog.text


async def test_worker_logs_both_episodes_without_directing_the_model(make_app, monkeypatch, caplog):
    app = make_app()
    caplog.set_level(logging.INFO)
    reads = [call("read_file", path=f"/private-{n % 2}") for n in range(12)]
    await exercise(app, monkeypatch, [*reads, call("run_tests"), *reads], [0])
    first, second = [r.message for r in caplog.records if "shadow redirect" in r.message]
    assert "step=6 cycle=2 later_pass=13" in first
    assert "step=19 cycle=2 later_pass=none" in second
    assert "private" not in first + second
    assert "redirect" not in str(app.client.requests)
