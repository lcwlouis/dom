"""The offline dress rehearsals (plan tasks I1q and I1f, spec §8, §10.2 and §11): a scripted baseline run with
`--repeat 2` and scripted candidate runs on the same commit, through `dom bench quick` or `full`, `compare` and `score`
exactly as the owner types them, with every planted fault giving the verdict the spec says.

The home lab is `test_bench_cli.Lab` (a `/models` listing and "OK" for the probes and the end fingerprint); each case
sample is answered by the scripted transport from a reply set chosen by case id, so a soft-miss rerun gets its own
case's replies. The baseline answers with each case's scripted replies; the candidate is served under another name
from other weights and streams every plain answer. Two things are pinned so the verdict is the code's and not the
laptop's: the wall clock a sample is timed by (every sample takes one second, so the speed rule compares equals), and
the checkout's clean flag (the rehearsal runs in a working tree that may hold edits; the real identity rule is
`test_bench_cli`'s).

The full rehearsal runs a selection with more than the voice rule's minimum of pairs: every full chat voice case, a
social and an initiative window, a full tools case and a quick case. Its navigation course and simulator are
`test_bench_full.Components`, `full.py`'s fake runners, and its judge is `test_bench_judge.FakeAnthropic`, which never
sees a key; with the same answers on both sides, every pair is a tie."""

from __future__ import annotations

import itertools
import json
import shutil
from pathlib import Path

import httpx
import pytest

from dom import fsutil
from dom.bench import capture, cli, coverage, fingerprint, judge, verdict
from dom.bench.cases import Reply, load_cases
from dom.bench.drivers import DRIVERS
from dom.bench.provenance import Provenance
from dom.bench.transport import BenchTransport
from dom.usage import provider_address
from test_bench_cli import KEY, KEY_ENV, URL, Lab, manifest_of, only_run
from test_bench_full import Components
from test_bench_judge import FakeAnthropic

QUICK = load_cases("quick")
BASE_MODEL, CAND_MODEL = "default", "bench-candidate"
MARKUP = "chat.owner-banter-off"  # its answer comes with a tool-call tag left in content
REGRESSION = "tools.remind-weekday"  # remind called twice: its soft `called-remind-once` misses, and again on rerun
LOST = "chat.owner-notes-question"  # its sample's provenance is planted unattributed
VIOLATION = QUICK[0].id  # the first case also calls a host outside the run: the run stops there
NOW: dict[str, str | None] = {"case": None}  # the case `capture.run_case` is running, for the lab


class Rehearsal(Lab):
    """The lab, answering each case sample from `replies[case id]`."""

    def __init__(self, served: tuple[str, ...], replies: dict[str, list[Reply]]):
        super().__init__(served=served)
        self.replies = replies

    def __call__(self) -> httpx.AsyncBaseTransport:
        if NOW["case"] is None:
            return super().__call__()  # the probes and the end fingerprint
        return BenchTransport.scripted({provider_address(httpx.URL(URL))}, self.replies[NOW["case"]])


def baseline_replies(cases=QUICK) -> dict[str, list[Reply]]:
    return {case.id: case.scripted.replies for case in cases}


def candidate_replies(*faults: str, cases=QUICK) -> dict[str, list[Reply]]:
    """Another model's replies: every plain answer streamed, with the planted `faults`."""
    replies = {case_id: [each.model_copy(update={"stream": True}) if each.status is None else each for each in own]
               for case_id, own in baseline_replies(cases).items()}
    if "markup" in faults:
        first, *rest = replies[MARKUP]
        replies[MARKUP] = [first.model_copy(update={"content": "<tool_call>\n" + first.content}), *rest]
    if "regression" in faults:
        remind, final = replies[REGRESSION]
        replies[REGRESSION] = [remind, remind, final]
    return replies


@pytest.fixture(scope="module", autouse=True)
def bench():
    """The environment every run of the module shares (the baseline is module-scoped)."""
    real_identity, real_run_case = fingerprint.code_identity, capture.run_case

    async def run_case(case, sample, settings, **kwargs):
        NOW["case"] = case.id
        try:
            return await real_run_case(case, sample, settings, **kwargs)
        finally:
            NOW["case"] = None

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(KEY_ENV, KEY)
        patch.delenv("DOM_BENCH_NO_KEY", raising=False)
        patch.delenv("ANTHROPIC_API_KEY", raising=False)  # the judge is only ever the fake
        patch.setattr(fsutil, "exclude_from_backups", lambda root: None)
        patch.setattr(fingerprint, "code_identity", lambda root=None: {**real_identity(root), "clean": True})
        patch.setattr(capture, "monotonic", itertools.count(0.0, 1.0).__next__)
        patch.setattr(capture, "run_case", run_case)
        yield


def quick(root: Path, label: str, lab: Rehearsal, *, model: str, repeat: int = 1, cases=None) -> tuple[int, Path]:
    argv = ["bench", "quick", "--base-url", URL, "--model", model, "--key-env", KEY_ENV, "--label", label,
            "--out-root", str(root), "--repeat", str(repeat), *(["--cases", *cases] if cases else [])]
    code = cli.main(argv, http_factory=lab)
    return code, only_run(root)


def candidate(root: Path, *faults: str, repeat: int = 1, cases=None) -> tuple[int, Path]:
    lab = Rehearsal((CAND_MODEL,), candidate_replies(*faults))
    return quick(root, "cand", lab, model=CAND_MODEL, repeat=repeat, cases=cases)


def compare(base: Path, cand: Path, *extra: str, **kwargs) -> tuple[int, dict]:
    code = cli.main(["bench", "compare", str(base), str(cand), *extra], **kwargs)
    folder = cand.parent / f"compare-{base.name}-vs-{cand.name}"
    return code, json.loads((folder / "verdict.json").read_text())


@pytest.fixture(scope="module")
def baseline(tmp_path_factory) -> Path:
    code, run = quick(tmp_path_factory.mktemp("baseline"), "base", Rehearsal((BASE_MODEL,), baseline_replies()),
                      model=BASE_MODEL, repeat=2)
    assert code == 0 and manifest_of(run)["status"] == "complete"
    return run


@pytest.fixture(scope="module")
def clean(tmp_path_factory) -> Path:
    code, run = candidate(tmp_path_factory.mktemp("clean"))
    assert code == 0 and manifest_of(run)["status"] == "complete"
    return run


# ---- the planted faults ---------------------------------------------------------------------------------------------


def test_a_tool_call_tag_in_content_is_no_go_owned_by_the_server(baseline, tmp_path):
    code, run = candidate(tmp_path, "markup")
    assert code == 1  # the run itself already fails a hard gate
    code, result = compare(baseline, run)
    assert (result["outcome"], code) == ("NO-GO", 1)
    failed = {(each["id"], each["case"], each["owner"]) for each in result["hard_failures"]}
    assert failed == {("global.no-markup-in-content", MARKUP, "server")}
    assert [each["id"] for each in result["by_owner"]["server"]] == ["global.no-markup-in-content"]


def test_one_tools_regression_is_inconclusive_until_a_repeated_candidate_passes(baseline, tmp_path):
    code, run = candidate(tmp_path / "once", "regression")
    assert code == 0  # a soft miss is no hard gate
    manifest = manifest_of(run)
    assert manifest["reruns"] == [{"repeat": 0, "case": REGRESSION}]
    samples = json.loads((run / "scores.json").read_text())["cases"][REGRESSION]["repeats"][0]["samples"]
    assert [sample["sample"] for sample in samples] == ["0-0", "0-1"]  # the sample and its rerun, both missed
    code, result = compare(baseline, run)
    assert (result["outcome"], code) == ("INCONCLUSIVE", 2)
    assert result["sections"]["tools"]["regressions"] == [REGRESSION]
    assert result["sections"]["tools"]["outcome"] == "INCONCLUSIVE" and not result["hard_failures"]
    assert any(reason.startswith("section tools") for reason in result["reasons"])

    code, run = candidate(tmp_path / "twice", repeat=2)  # rerun with --repeat 2: the case passes both repeats
    assert code == 0
    code, result = compare(baseline, run)
    assert (result["outcome"], code) == ("GO", 0)
    assert result["cases"][REGRESSION] == ["PASS", "PASS"]


def test_an_unattributed_sample_on_a_stable_case_is_inconclusive_naming_it(baseline, tmp_path, monkeypatch):
    real = capture.attribute

    def attribute(calls, steps, outcome):
        found = real(calls, steps, outcome)
        return Provenance("unattributed", raw_bubbles=found.raw_bubbles, delivered=found.delivered,
                          reason="planted") if outcome.case == LOST else found

    monkeypatch.setattr(capture, "attribute", attribute)
    code, run = candidate(tmp_path)
    assert code == 0  # no hard gate failed: the case is an ERROR, not a model failure
    code, result = compare(baseline, run)
    assert (result["outcome"], code) == ("INCONCLUSIVE", 2)
    assert result["errors"] == [LOST] and result["cases"][LOST] == ["PASS", "ERROR"]
    assert any(LOST in reason for reason in result["reasons"])
    assert not result["hard_failures"]  # a harness error is never scored as the model's failure


def test_a_route_violation_is_a_bench_bug_and_gives_no_verdict(baseline, tmp_path, monkeypatch, capsys):
    case = next(each for each in QUICK if each.id == VIOLATION)
    real = DRIVERS[case.driver]

    async def driver(world):
        if world.case.id == VIOLATION:
            with pytest.raises(httpx.ConnectError):
                await world.http.get("http://elsewhere.invalid/v1/models")
        return await real(world)

    monkeypatch.setitem(DRIVERS, case.driver, driver)
    code, run = candidate(tmp_path)
    assert code == 3
    manifest = manifest_of(run)
    assert (manifest["status"], manifest["reason"]) == ("incomplete", "bench-bug")
    assert f"BenchBug in {VIOLATION}" in capsys.readouterr().out
    code, result = compare(baseline, run)
    assert (result["outcome"], code) == ("DIAGNOSTIC", 3)
    assert "the candidate run is incomplete (bench-bug)" in result["reasons"]


# ---- the clean candidate --------------------------------------------------------------------------------------------


def test_a_clean_candidate_is_go_with_single_case_sections_and_no_full_components(baseline, clean):
    code, result = compare(baseline, clean)
    assert (result["outcome"], code) == ("GO", 0), result["reasons"]
    assert not result["unstable"] and not result["baseline_gaps"]  # every quick case is stable on the baseline
    assert set(result["cases"]) == {case.id for case in QUICK}
    assert {name: section["stable"] for name, section in result["sections"].items() if name in ("speed", "social")} \
        == {"speed": 1, "social": 1}  # the evidence minimum is pooled: one stable case each is enough
    assert result["speed"]["outcome"] == "PASS" and result["full"] == {}
    for run in (baseline, clean):
        manifest = manifest_of(run)
        assert manifest["components"] == {"probes": True, "cases": True, "nav": False, "sim": False}
    assert manifest_of(baseline)["fingerprint"]["start"] != manifest_of(clean)["fingerprint"]["start"]


def test_a_baseline_of_one_repeat_gives_no_verdict(clean, tmp_path):
    code, single = quick(tmp_path, "base", Rehearsal((BASE_MODEL,), baseline_replies()), model=BASE_MODEL)
    assert code == 0
    code, result = compare(single, clean)
    assert (result["outcome"], code) == ("DIAGNOSTIC", 3)
    assert any("the baseline has 1 repeat" in reason for reason in result["reasons"])


def test_another_case_selection_gives_no_verdict(baseline, tmp_path):
    code, run = candidate(tmp_path, cases=[MARKUP, REGRESSION])
    assert code == 0
    code, result = compare(baseline, run)
    assert (result["outcome"], code) == ("DIAGNOSTIC", 3)
    assert any("the case selections differ" in reason for reason in result["reasons"])


def test_score_reproduces_the_candidates_scores(clean):
    before = (clean / "scores.json").read_bytes()
    assert cli.main(["bench", "score", str(clean)]) == 0
    assert (clean / "scores.json").read_bytes() == before


# ---- the full tier (plan task I1f) ----------------------------------------------------------------------------------

VOICE_TURNS = [case.id for case in load_cases("full") if case.samples and case.driver == "turn"]
FULL_IDS = [*VOICE_TURNS, "social.closing-quiet", "social.initiative-open-quiet", "tools.goals-move", MARKUP]
FULL = load_cases("full", FULL_IDS)
PAIRS = sum(case.samples or 0 for case in FULL)  # every voice sample is a pair: past the voice rule's minimum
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
    assert len(json.loads((folder / judge.KEY).read_text())["pairs"]) == PAIRS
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


def test_the_coverage_gate_holds_no_pending_full_tier_exemption():
    text = coverage.EXEMPTIONS.read_text()
    assert "covered by full tier" not in text and not coverage.PENDING.search(text)
