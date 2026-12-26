"""The offline dress rehearsal of the full tier (plan task I1f), on the lab and replies of `test_bench_rehearsal.py`.

The full rehearsal runs a selection with more than the voice rule's minimum of pairs: every full chat voice case, a
social and an initiative window, a full tools case and a quick case. Its navigation course and simulator are
`test_bench_full.Components`, `full.py`'s fake runners, and its judge is `test_bench_judge.FakeAnthropic`, which never
sees a key; with the same answers on both sides, every pair is a tie."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from dom.bench import cli, judge, verdict
from dom.bench.cases import load_cases
from test_bench_cli import KEY_ENV, URL, manifest_of, only_run
from test_bench_full import Components, compare
from test_bench_judge import FakeAnthropic
from test_bench_rehearsal import (  # noqa: F401 (bench is a fixture every test here uses)
    BASE_MODEL, CAND_MODEL, MARKUP, Rehearsal, baseline_replies, bench, candidate_replies,
)

VOICE_TURNS = [case.id for case in load_cases("full") if case.samples and case.driver == "turn"]
FULL_IDS = [*VOICE_TURNS, "social.closing-quiet", "social.initiative-open-quiet", "tools.goals-move", MARKUP]
FULL = load_cases("full", FULL_IDS)
# The group has moved on. We score all three deliberate silences, but the voice judge needs words on both sides.
SPOKEN = {(case.id, f"0-{i}") for case in FULL if case.id != "chat.group-said-once" for i in range(case.samples or 0)}
PAIRS = len(SPOKEN)
assert PAIRS > verdict.VOICE_MIN_PAIRS and 3 * len(VOICE_TURNS) >= verdict.MIN_TURN_SAMPLES


def tie(prompt: str, model: str) -> str:
    return "tie"


def full(root: Path, label: str, lab: Rehearsal, *extra: str, model: str, repeat: int = 1) -> tuple[int, Path]:
    parts = Components()
    argv = ["bench", "full", "--base-url", URL, "--model", model, "--key-env", KEY_ENV, "--label", label,
            "--out-root", str(root), "--repeat", str(repeat), "--cases", *FULL_IDS, *extra]
    code = cli.main(argv, http_factory=lab, nav_runner=parts.nav, sim_runner=parts.sim)
    assert [name for name, _ in parts.calls] == [part for part in ("nav", "sim") if f"--no-{part}" not in extra]
    return code, only_run(root)


def full_pair(root: Path, *extra: str) -> tuple[Path, Path]:
    """A full baseline of two repeats and a full candidate, both run with `extra`; both complete."""
    code, base = full(root / "base", "base", Rehearsal((BASE_MODEL,), baseline_replies(FULL)), *extra,
                      model=BASE_MODEL, repeat=2)
    assert code == 0 and manifest_of(base)["status"] == "complete"
    code, cand = full(root / "cand", "cand", Rehearsal((CAND_MODEL,), candidate_replies(cases=FULL)), *extra,
                      model=CAND_MODEL)
    assert code == 0 and manifest_of(cand)["status"] == "complete"
    return base, cand


@pytest.fixture(scope="module")
def full_runs(tmp_path_factory) -> tuple[Path, Path]:
    return full_pair(tmp_path_factory.mktemp("full"))


def test_a_clean_full_candidate_is_go_with_the_judge_nav_and_sim(full_runs):
    base, cand = full_runs
    fake = FakeAnthropic(pick=tie)
    code, result = compare(base, cand, judge_factory=fake.client)
    assert (result["outcome"], code) == ("GO", 0), result["reasons"]
    assert result["full"]["missing"] == [] and result["full"]["nav"]["outcome"] == "PASS"
    assert result["full"]["voice"] == {"outcome": "PASS", "reason": "ok", "rate": 0.5}
    assert result["speed"]["outcome"] == "PASS" and not result["hard_failures"]
    assert set(result["cases"]) == set(FULL_IDS) and not result["unstable"] and not result["baseline_gaps"]
    assert sum(body["model"] == judge.MAIN for body in fake.seen) == PAIRS  # every voice pair judged once
    folder = cand.parent / f"compare-{base.name}-vs-{cand.name}"
    pairs = json.loads((folder / judge.KEY).read_text())["pairs"]
    assert len(pairs) == PAIRS
    assert {(p["case"], p["sample"]) for p in pairs} == SPOKEN
    for run in (base, cand):
        manifest = manifest_of(run)
        assert manifest["components"] == {"probes": True, "cases": True, "nav": True, "sim": True}
        assert manifest["sim"]["hard_failures"] == [] and manifest["nav"]["successes"] == 4


def test_compare_no_judge_on_full_runs_is_inconclusive_naming_the_judge(full_runs):
    code, result = compare(*full_runs, "--no-judge")
    assert (result["outcome"], code) == ("INCONCLUSIVE", 2)
    assert result["full"]["missing"] == ["judge"] and "full tier: no GO without judge" in result["reasons"]


@pytest.mark.parametrize("part", ["sim", "nav"])
def test_both_full_runs_skipping_a_component_are_inconclusive_naming_it(tmp_path, part):
    base, cand = full_pair(tmp_path, f"--no-{part}")
    code, result = compare(base, cand, judge_factory=FakeAnthropic(pick=tie).client)
    assert (result["outcome"], code) == ("INCONCLUSIVE", 2)
    assert result["full"]["missing"] == [part] and f"full tier: no GO without {part}" in result["reasons"]


def test_a_judge_pair_failing_twice_is_inconclusive(full_runs, tmp_path):
    base, cand = full_runs
    copy = tmp_path / "copy"
    copy.mkdir(mode=0o700)
    cand = Path(shutil.copytree(cand, copy / cand.name))  # its own comparison folder: no verdicts to reuse
    failed = []

    def fail(prompt: str, model: str) -> bool:  # the first pair's judgment and its retry
        if model == judge.MAIN and len(failed) < judge.TRIES:
            failed.append(prompt)
            return True
        return False

    fake = FakeAnthropic(pick=tie, fail=fail)
    code, result = compare(base, cand, judge_factory=fake.client)
    assert failed[0] == failed[1]  # the same pair, retried once
    assert (result["outcome"], code) == ("INCONCLUSIVE", 2)
    assert result["full"]["voice"]["outcome"] == "INCONCLUSIVE" and result["full"]["missing"] == []
    assert "voice: 1 required judgment(s) missing" in result["reasons"]
