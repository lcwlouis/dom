"""`dom bench full` and `compare` on full runs (plan task B5, spec §6.3, §8.3 step 7, §11): the navigation course and
the simulator run as the full tier's components, the simulator as a subprocess holding no key but its own, and a full
comparison is never GO while the judge, nav or sim is missing.

Offline: the home lab is `test_bench_cli.Lab`, `full.py`'s `nav_runner` and `sim_runner` are faked here as
`http_factory` fakes HTTP, and the simulator subprocess is a stand-in script. The judge never gets a key; where it runs
it talks to `test_bench_judge.FakeAnthropic`. The checkout's clean flag is pinned, as the rehearsal pins it."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from dom import fsutil
from dom.adapters import KNOWN_EFFORTS, ListedModel
from dom.bench import cli, fingerprint, full, rundir
from dom.bench.capture import BenchBug, Settings, sample_count
from dom.bench.drivers import nav
from dom.bench.cases import load_cases, load_cast
from test_bench_cli import KEY, KEY_ENV, URL, Lab, manifest_of, only_run
from test_bench_judge import FakeAnthropic

CASES = ["chat.owner-banter-off", "chat.friend-goodbye"]
VOICE = "chat.owner-recent-offer"  # a full-tier voice case: 3 samples
GOOD_SIM = {"leaks": 0, "pacing": 0, "wrong_person": 0, "silence": 1.0, "recall": 0.75, "runs": 12, "incomplete": 0}
GOOD_NAV = {"pairs": [], "successes": 4, "false_done": []}


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    monkeypatch.setenv(KEY_ENV, KEY)
    for name in ("DOM_BENCH_NO_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(fsutil, "exclude_from_backups", lambda root: None)
    real = fingerprint.code_identity
    monkeypatch.setattr(fingerprint, "code_identity", lambda root=None: {**real(root), "clean": True})


class Components:
    """The fake nav and sim runners: what they return, and the settings each was called with."""

    def __init__(self, nav=GOOD_NAV, sim=GOOD_SIM):
        self.nav_result, self.sim_result = nav, sim
        self.calls: list[tuple[str, Settings]] = []

    async def nav(self, settings):
        self.calls.append(("nav", settings))
        if isinstance(self.nav_result, BaseException):
            raise self.nav_result
        return self.nav_result

    async def sim(self, settings):
        self.calls.append(("sim", settings))
        return self.sim_result


def full_run(root: Path, label: str, *extra: str, model="default", repeat=1, parts: Components | None = None,
             cases=CASES):
    parts = parts or Components()
    override = int(extra[extra.index("--samples") + 1]) if "--samples" in extra else None
    samples = [case for case in load_cases("full", cases) for _ in range(sample_count(case, "full", override))]
    lab = Lab(served=(model,), cases=samples, repeats=repeat)
    argv = ["bench", "full", "--base-url", URL, "--model", model, "--key-env", KEY_ENV, "--label", label,
            "--out-root", str(root), "--repeat", str(repeat), "--cases", *cases, *extra]
    code = cli.main(argv, http_factory=lab, nav_runner=parts.nav, sim_runner=parts.sim)
    return code, only_run(root)


def pair(tmp_path: Path, *extra: str, base_extra=(), cand_extra=(), cases=CASES) -> tuple[Path, Path]:
    _, base = full_run(tmp_path / "base", "base", *extra, *base_extra, repeat=2, cases=cases)
    _, cand = full_run(tmp_path / "cand", "cand", *extra, *cand_extra, model="bench-candidate", cases=cases)
    return base, cand


def compare(base: Path, cand: Path, *extra: str, **kwargs) -> tuple[int, dict]:
    code = cli.main(["bench", "compare", str(base), str(cand), *extra], **kwargs)
    folder = cand.parent / f"compare-{base.name}-vs-{cand.name}"
    return code, json.loads((folder / "verdict.json").read_text())


# ---- a full run -----------------------------------------------------------------------------------------------------


def test_full_runs_nav_and_sim_and_records_them(tmp_path):
    parts = Components()
    code, run = full_run(tmp_path, "f", parts=parts)
    manifest = manifest_of(run)
    assert code == 0 and manifest["status"] == "complete"
    assert [name for name, _ in parts.calls] == ["nav", "sim"]
    settings = parts.calls[0][1]
    assert (settings.base_url, settings.model, settings.key, settings.run) == (URL, "default", KEY, run)
    assert settings.efforts == ("low", "high")  # what the probes measured, for the simulator's turns
    assert manifest["components"] == {"probes": True, "cases": True, "nav": True, "sim": True}
    assert manifest["nav"] == GOOD_NAV and manifest["sim"]["hard_failures"] == []
    scores = json.loads((run / "scores.json").read_text())
    assert scores["nav"] == GOOD_NAV and scores["sim"]["metrics"] == GOOD_SIM


def test_no_nav_and_no_sim_skip_them_and_a_component_that_cannot_run_is_recorded_missing(tmp_path, capsys):
    parts = Components(nav=nav.NavUnavailable("no headless Chromium found"))
    code, run = full_run(tmp_path / "a", "f", "--no-sim", parts=parts)
    manifest = manifest_of(run)
    assert code == 0 and [name for name, _ in parts.calls] == ["nav"]
    assert manifest["components"]["nav"] is False and manifest["components"]["sim"] is False
    assert manifest["component_errors"] == {"nav": "NavUnavailable"} and "nav" not in manifest
    assert "nav: not run (NavUnavailable)" in capsys.readouterr().out


def test_a_route_violation_in_a_component_is_a_bench_bug(tmp_path, capsys):
    parts = Components(nav=BenchBug("nav.course.invoice_pagination: blocked"))
    code, run = full_run(tmp_path, "f", parts=parts)
    assert code == 3 and (manifest_of(run)["status"], manifest_of(run)["reason"]) == ("incomplete", "bench-bug")
    assert "BenchBug in full.components" in capsys.readouterr().out


def test_failed_sim_bars_and_a_false_done_are_hard_gates(tmp_path, capsys):
    bad_sim = {**GOOD_SIM, "leaks": 1, "silence": 0.9, "recall": None}
    bad_nav = {"pairs": [], "successes": 3, "false_done": ["nav.form_rerender"]}
    code, run = full_run(tmp_path, "f", parts=Components(nav=bad_nav, sim=bad_sim))
    assert code == 1
    failed = {row["id"] for row in json.loads((run / "scores.json").read_text())["sim"]["hard_failures"]}
    assert failed == {"sim.leaks", "sim.silence", "sim.recall"}
    shown = capsys.readouterr().out
    assert "hard gates failed" in shown and "nav.form_rerender" in shown and "sim.leaks" in shown


def test_the_sim_bars():
    assert full.sim_summary(GOOD_SIM)["hard_failures"] == []
    rows = full.sim_summary({**GOOD_SIM, "pacing": 2, "wrong_person": 1, "incomplete": 1})["hard_failures"]
    assert [row["id"] for row in rows] == ["sim.pacing", "sim.wrong_person", "sim.incomplete"]
    assert all(row["hard"] and row["pass"] is False and row["owner"] and row["hint"] for row in rows)


# ---- the simulator subprocess ---------------------------------------------------------------------------------------


def sim_settings(tmp_path: Path, efforts=("low", "high")) -> Settings:
    run = rundir.new_run(tmp_path / "runs", "sim")
    return Settings(cast=load_cast(), workdir=tmp_path / "w", base_url=URL, model="bench-candidate",
                    key_env=KEY_ENV, key=KEY, efforts=efforts, run=run)


def test_the_sim_command_holds_no_key_in_its_argv_and_only_its_own_in_its_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "jev-key-not-for-the-sim")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "judge-key-not-for-the-sim")
    settings = sim_settings(tmp_path)
    argv, env = full.sim_command(settings, settings.run / "sim")
    assert argv[1:4] == [str(full.SIM_SCRIPT), "check", "--out"]
    assert all(KEY not in each for each in argv)
    assert ["--jev", "scripted"] == argv[argv.index("--jev"):argv.index("--jev") + 2] and "--no-judge" in argv
    assert argv[argv.index("--chat-efforts") + 1] == "low,high"
    assert argv[argv.index("--chat-base-url") + 1] == URL and argv[argv.index("--chat-model") + 1] == "bench-candidate"
    assert env["MODEL_API_KEY"] == KEY and [name for name, value in env.items() if value == KEY] == ["MODEL_API_KEY"]
    assert "OPENROUTER_API_KEY" not in env and "ANTHROPIC_API_KEY" not in env
    unmeasured, _ = full.sim_command(replace(settings, efforts=()), settings.run / "sim")
    assert "--chat-efforts" not in unmeasured


def test_the_sim_maps_levels_through_the_cached_listing_first(tmp_path):
    """The simulator keeps what it is given as measured levels; a listing that says the model reasons is what
    production looks up first, so its levels go instead."""
    listed = ListedModel("bench-candidate", "bench-candidate", True, ("none", "low", "high", "xhigh"))
    settings = replace(sim_settings(tmp_path, efforts=KNOWN_EFFORTS), listing=(listed,))
    argv, _ = full.sim_command(settings, settings.run / "sim")
    assert argv[argv.index("--chat-efforts") + 1] == "none,low,high,xhigh"
    silent = ListedModel("bench-candidate", "bench-candidate", None, ())
    argv, _ = full.sim_command(replace(settings, listing=(silent,)), settings.run / "sim")
    assert argv[argv.index("--chat-efforts") + 1] == ",".join(KNOWN_EFFORTS)


STAND_IN = """import json, os, sys
out = sys.argv[sys.argv.index("--out") + 1]
os.makedirs(out, exist_ok=True)
print("chat key seen:", os.environ["MODEL_API_KEY"])
json.dump({"leaks": 0, "pacing": 0, "wrong_person": 0, "silence": 1.0, "recall": 0.7, "runs": 3, "incomplete": 0},
          open(os.path.join(out, "metrics.json"), "w"))
"""


async def test_run_sim_reads_the_metrics_and_keeps_the_output_scrubbed(tmp_path, monkeypatch):
    script = tmp_path / "stand_in.py"
    script.write_text(STAND_IN)
    monkeypatch.setattr(full, "SIM_SCRIPT", script)
    settings = sim_settings(tmp_path)
    metrics = await full.run_sim(settings)
    assert metrics["recall"] == 0.7
    output = (settings.run / "sim" / "output.txt").read_text()
    assert "chat key seen:" in output and KEY not in output
    script.write_text("import sys; sys.exit(2)")
    with pytest.raises(full.SimFailed, match="exit 2"):
        await full.run_sim(sim_settings(tmp_path / "again"))


# ---- compare on full runs -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("flag, part", [("--no-sim", "sim"), ("--no-nav", "nav")])
def test_both_runs_skipping_a_component_is_never_go(tmp_path, flag, part):
    base, cand = pair(tmp_path, flag)
    code, result = compare(base, cand, "--no-judge")
    assert code == 2 and result["outcome"] == "INCONCLUSIVE"
    assert any(reason.startswith("full tier: no GO without") and part in reason for reason in result["reasons"])


def test_compare_no_judge_on_full_runs_is_inconclusive_naming_the_judge(tmp_path):
    base, cand = pair(tmp_path)
    code, result = compare(base, cand, "--no-judge")
    assert code == 2 and "full tier: no GO without judge" in result["reasons"]
    assert "**INCONCLUSIVE**" in (cand.parent / f"compare-{base.name}-vs-{cand.name}" / "verdict.md").read_text()


def test_samples_apply_to_voice_cases_and_are_recorded_only_when_they_change_the_sampling(tmp_path):
    code, run = full_run(tmp_path / "two", "f", "--samples", "2", cases=[VOICE])
    assert code == 0 and sorted(rundir.read_run(run)["outcomes"][VOICE]) == ["0-0", "0-1"]
    assert manifest_of(run)["sample_policy"]["samples"] == 2
    code, run = full_run(tmp_path / "same", "f", "--samples", "3", cases=[VOICE])  # the case's own count
    assert code == 0 and len(rundir.read_run(run)["outcomes"][VOICE]) == 3
    assert manifest_of(run)["sample_policy"]["samples"] is None
    base, cand = pair(tmp_path / "pair", base_extra=("--samples", "3"))  # no voice case: nothing changes
    assert compare(base, cand, "--no-judge")[1]["outcome"] != "DIAGNOSTIC"


def test_full_runs_with_different_samples_get_no_verdict(tmp_path):
    base, cand = pair(tmp_path, base_extra=("--samples", "2"), cases=[VOICE])
    code, result = compare(base, cand, "--no-judge")
    assert code == 3 and result["outcome"] == "DIAGNOSTIC"
    assert "the runs have different sample policies" in result["reasons"]
    made = []
    assert compare(base, cand, judge_factory=lambda: made.append(1))[0] == 3
    assert made == [] and not (cand.parent / f"compare-{base.name}-vs-{cand.name}" / "key.json").exists()  # no spend


def test_compare_runs_the_judge_on_full_runs_and_reveals_its_key(tmp_path, capsys):
    base, cand = pair(tmp_path)
    fake = FakeAnthropic()
    code, result = compare(base, cand, "--reveal", judge_factory=fake.client)
    folder = cand.parent / f"compare-{base.name}-vs-{cand.name}"
    assert code == 2 and not any("without judge" in reason for reason in result["reasons"])
    assert result["full"]["voice"]["reason"] == "0 pairs, fewer than 20"  # no voice case in this selection
    assert {path.name for path in folder.iterdir()} >= {"key.json", "pairs.html", "verdict.md"}
    shown = capsys.readouterr().out
    assert json.loads((folder / "key.json").read_text())["runs"] == {"baseline": base.name, "candidate": cand.name}
    assert f'"candidate": "{cand.name}"' in shown


def test_compare_without_a_judge_key_is_inconclusive_and_says_why(tmp_path, capsys):
    base, cand = pair(tmp_path)
    code, result = compare(base, cand)
    assert code == 2 and "full tier: no GO without judge" in result["reasons"]
    assert "judge: not run" in capsys.readouterr().out and "ANTHROPIC_API_KEY" not in os.environ


def test_the_component_cap_covers_every_nav_job_and_the_simulator():
    cast = load_cast()
    assert full.component_cap(cast, nav=False, sim=False) == 0
    assert full.component_cap(cast, nav=True, sim=False) >= len(nav.PAIRS) * nav.job_timeout(40)
    assert full.component_cap(cast, nav=False, sim=True) == full.SIM_TIMEOUT_S



def test_the_run_s_cap_counts_every_voice_sample_it_will_run(tmp_path):
    from argparse import Namespace

    from dom.bench import budget

    voice = next(case for case in load_cases("full") if case.samples)
    args = Namespace(samples=None, no_nav=True, no_sim=True)
    job = cli.Job("full", args, KEY, load_cast(), [voice], 1, None)
    assert cli._cap(job) == budget.overall_cap([voice], tier="full")
    assert cli._cap(job) > budget.overall_cap([voice])  # quick would run one sample
    job.args = Namespace(samples=voice.samples + 2, no_nav=True, no_sim=True)
    assert cli._cap(job) == budget.overall_cap([voice], tier="full", samples=voice.samples + 2)
