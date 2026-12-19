"""The verdict (spec §8): case results over repeats, the baseline's stable set, hard gates, paired regressions per
section, candidate errors, the pooled evidence minimum, the speed rule and the full-tier rules. Hand-made scores; one
test scores captured files with the real check registry."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from dom.bench import verdict
from dom.bench.report import run_report, verdict_lines, verdict_report
from dom.bench.cases import Case, Check
from dom.bench.checks.global_ import NO_MARKUP

AT = datetime(2026, 3, 6, 9, 0, tzinfo=timezone.utc)
WALLS = [10.0] * 6


def row(check_id="ok", *, ok=True, hard=False, owner="model", hint="a fixed hint", case="", sample="0-0"):
    return {"id": check_id, "case": case, "sample": sample, "pass": ok, "reason": "ok" if ok else "missed",
            "hard": hard, "owner": owner, "hint": hint}


def repeat(result, *extra):
    """One repeat with one sample whose checks give `result`."""
    checks = [row("soft", ok=result not in ("FAIL", "FLAKY")), *extra]
    label = "unattributed" if result == "ERROR" else "first"
    return {"result": result, "samples": [{"sample": "0-0", "label": label, "checks": checks}]}


def entry(*results, section="chat", driver="turn", hard_fail=None):
    repeats = [repeat(result) for result in results]
    if hard_fail is not None:
        repeats[0]["samples"][0]["checks"].append(hard_fail)
    return {"section": section, "driver": driver, "repeats": repeats}


def scores(cases, *, repeats=2, status="complete", reason=None, probes=(), walls=WALLS, tier="quick", **extra):
    return {
        "tier": tier, "repeats": repeats, "status": status, "reason": reason, "probes": list(probes),
        "probe_checks": [], "speed_checks": [], "cases": cases,
        "speed": {"turn_wall": list(walls), "wall_p50": None, "wall_p90": None},
        "components": {"probes": True, "cases": True, "nav": tier == "full", "sim": tier == "full"}, **extra,
    }


def stable(n=6, section="chat"):
    return {f"{section}.case-{i}": entry("PASS", "PASS", section=section) for i in range(n)}


def compare(base_cases, cand_cases, **kwargs):
    cand_kwargs = {key[5:]: value for key, value in kwargs.items() if key.startswith("cand_")}
    base_kwargs = {key[5:]: value for key, value in kwargs.items() if key.startswith("base_")}
    return verdict.compare(scores(base_cases, **base_kwargs), scores(cand_cases, repeats=1, **cand_kwargs))


def test_all_stable_cases_passing_is_go():
    result = compare(stable(), {key: entry("PASS") for key in stable()})
    assert result.outcome == "GO" and result.exit_code == 0
    section = result.sections["chat"]
    assert (section["stable"], section["regressions"], section["outcome"]) == (6, [], "PASS")
    low, high = section["wilson"]
    assert 0.6 < low < 1.0 and high == pytest.approx(1.0)


def test_one_hard_failure_is_no_go_with_its_owner_and_hint():
    failing = row("tools.remind-two.two-rows", ok=False, hard=True, owner="model", hint="two reminders",
                  case="chat.case-0")
    cand = {key: entry("PASS") for key in stable()}
    cand["chat.case-0"] = entry("PASS", hard_fail=failing)
    result = compare(stable(), cand)
    assert result.outcome == "NO-GO" and result.exit_code == 1
    assert [each["id"] for each in result.hard_failures] == ["tools.remind-two.two-rows"]
    assert result.by_owner["model"][0] | {"cases": []} == {"id": "tools.remind-two.two-rows", "hint": "two reminders",
                                                           "count": 1, "cases": []}


def test_no_markup_in_content_failing_is_no_go_owned_by_the_server():
    failing = row(NO_MARKUP.id, ok=False, hard=True, owner=NO_MARKUP.owner, hint=NO_MARKUP.hint, case="chat.case-1")
    cand = {key: entry("PASS") for key in stable()}
    cand["chat.case-1"] = entry("PASS", hard_fail=failing)
    result = compare(stable(), cand)
    assert result.outcome == "NO-GO"
    assert [each["id"] for each in result.by_owner["server"]] == [NO_MARKUP.id]
    assert "--tool-call-parser" in result.by_owner["server"][0]["hint"]


def test_a_failing_probe_hard_gate_is_no_go():
    probe = {"id": "compat.settings-test.cold", "probe": "compat.settings-test", "state": "cold", "outcome": "timeout",
             "pass": False, "hard": True, "owner": "dom", "hint": "TEST_TIMEOUT", "detail": {}}
    info = probe | {"id": "compat.image-probe", "pass": None, "hard": False}
    result = compare(stable(), {key: entry("PASS") for key in stable()}, cand_probes=[probe, info])
    assert result.outcome == "NO-GO" and [each["id"] for each in result.hard_failures] == ["compat.settings-test.cold"]
    # information rows neither pass nor fail
    assert compare(stable(), {key: entry("PASS") for key in stable()}, cand_probes=[info]).outcome == "GO"


def test_one_regression_in_a_section_is_inconclusive_and_two_are_no_go():
    cand = {key: entry("PASS") for key in stable()}
    cand["chat.case-0"] = entry("FAIL")
    one = compare(stable(), cand)
    assert one.outcome == "INCONCLUSIVE" and one.exit_code == 2
    assert one.sections["chat"]["regressions"] == ["chat.case-0"] and one.sections["chat"]["outcome"] == "INCONCLUSIVE"
    cand["chat.case-1"] = entry("FAIL")
    two = compare(stable(), cand)
    assert two.outcome == "NO-GO" and two.sections["chat"]["outcome"] == "FAIL"


def test_a_flaky_baseline_case_is_excluded():
    base = stable() | {"chat.wobbly": entry("PASS", "FAIL")}
    cand = {key: entry("PASS") for key in stable()} | {"chat.wobbly": entry("FAIL")}
    result = compare(base, cand)
    assert result.outcome == "GO" and result.unstable == ["chat.wobbly"]
    assert result.sections["chat"]["stable"] == 6


def test_soft_regressions_one_passes_two_are_inconclusive():
    cand = {key: entry("PASS") for key in stable()}
    cand["chat.case-0"] = entry("FLAKY")
    one = compare(stable(), cand)
    assert one.outcome == "GO" and one.sections["chat"]["soft_regressions"] == ["chat.case-0"]
    cand["chat.case-1"] = entry("FLAKY")
    assert compare(stable(), cand).outcome == "INCONCLUSIVE"


def test_a_candidate_repeat_two_collapses_before_pairing():
    cand = {key: entry("PASS") for key in stable()}
    cand["chat.case-0"] = entry("PASS", "FAIL")  # PASS then FAIL: FLAKY, a soft regression, not a regression
    cand["chat.case-1"] = entry("FAIL", "FAIL")  # FAIL twice: a regression
    result = verdict.compare(scores(stable()), scores(cand, repeats=2))
    assert result.sections["chat"]["soft_regressions"] == ["chat.case-0"]
    assert result.sections["chat"]["regressions"] == ["chat.case-1"]
    assert result.outcome == "INCONCLUSIVE"


def test_a_candidate_error_on_a_stable_case_is_inconclusive_naming_it():
    cand = {key: entry("PASS") for key in stable()}
    cand["chat.case-3"] = entry("ERROR")
    result = compare(stable(), cand)
    assert result.outcome == "INCONCLUSIVE" and result.errors == ["chat.case-3"]
    assert any("chat.case-3" in reason for reason in result.reasons)
    # an error on a case the baseline never passed is listed only
    base = stable() | {"chat.gap": entry("FAIL", "FAIL")}
    other = compare(base, {key: entry("PASS") for key in stable()} | {"chat.gap": entry("ERROR")})
    assert other.outcome == "GO" and other.errors == [] and other.listed_errors == ["chat.gap"]
    assert other.baseline_gaps == ["chat.gap"]


def test_an_unattributed_sample_fails_no_hard_gate():
    cand = {key: entry("PASS") for key in stable()}
    cand["chat.case-3"] = entry("ERROR", hard_fail=row("global.model-answered", ok=False, hard=True))
    result = compare(stable(), cand)
    assert result.outcome == "INCONCLUSIVE" and result.errors == ["chat.case-3"]
    assert result.hard_failures == [] and "model" not in result.by_owner


def test_a_server_leak_in_an_unattributed_sample_still_fails_its_hard_gate():
    leak = row(NO_MARKUP.id, ok=False, hard=True, owner="server", hint=NO_MARKUP.hint, case="chat.gap")
    base = stable() | {"chat.gap": entry("FAIL", "FAIL")}  # a baseline gap: the case itself is only listed
    cand = {key: entry("PASS") for key in stable()}
    cand["chat.gap"] = entry("ERROR", hard_fail=leak)  # what the call's content held needs no provenance
    result = compare(base, cand)
    assert result.outcome == "NO-GO" and [each["id"] for each in result.hard_failures] == [NO_MARKUP.id]
    assert result.by_owner["server"][0]["id"] == NO_MARKUP.id


def test_an_improvement_is_listed():
    base = stable() | {"chat.gap": entry("FAIL", "FAIL")}
    result = compare(base, {key: entry("PASS") for key in base})
    assert result.outcome == "GO" and result.sections["chat"]["improvements"] == ["chat.gap"]


@pytest.mark.parametrize("part", [{"nav": {"false_done": ["nav.settings-toggle"]}},
                                  {"sim": {"hard_failures": [row("sim.leak", ok=False, hard=True)]}}])
def test_a_baseline_failing_a_nav_or_sim_hard_gate_is_diagnostic(part):
    result = compare(stable(), {key: entry("PASS") for key in stable()}, **{f"base_{key}": value
                                                                            for key, value in part.items()})
    assert result.outcome == "DIAGNOSTIC" and result.exit_code == 3
    assert any("baseline" in reason and "hard" in reason for reason in result.reasons)


GAP = "tools.gap"


def gated(*failed: bool, extra=(), case=GAP) -> dict:
    """A case whose repeats each failed the hard gate `build` (True) or passed it, besides `extra` rows on repeat 0."""
    repeats = []
    for index, fails in enumerate(failed):
        checks = [row("build", ok=not fails, hard=True, owner="server", hint="the tool parser", case=case,
                      sample=f"{index}-0")]
        if index == 0:
            checks += list(extra)
        result = "FAIL" if not all(each["pass"] for each in checks) else "PASS"
        repeats.append({"result": result, "samples": [{"sample": f"{index}-0", "label": "first", "checks": checks}]})
    return {"section": "tools", "driver": "turn", "repeats": repeats}


def test_a_hard_gate_the_baseline_fails_in_every_repeat_is_a_known_gap():
    """The baseline cannot pass it either, so it is no regression for the candidate to fail it the same way."""
    base = stable() | {GAP: gated(True, True)}
    result = compare(base, {key: entry("PASS") for key in stable()} | {GAP: gated(True)})
    assert result.outcome == "GO" and result.hard_failures == []
    assert [(each["case"], each["id"], each["candidate"]) for each in result.known_gaps] == [(GAP, "build", "fails")]
    assert result.baseline_gaps == [GAP]
    assert f"build ({GAP}, candidate fails)" in "\n".join(verdict_lines(result))
    report = verdict_report("base", "cand", result, no_judge=False)
    assert report.index("Known baseline gaps") < report.index("## Sections")
    assert f"`build` ({GAP})" in report


def test_a_candidate_that_passes_a_known_gap_is_an_improvement():
    base = stable() | {GAP: gated(True, True)}
    result = compare(base, {key: entry("PASS") for key in stable()} | {GAP: gated(False)})
    assert result.outcome == "GO"
    assert [each["candidate"] for each in result.known_gaps] == ["passes"]
    assert result.sections["tools"]["improvements"] == [GAP]
    assert "passes: an improvement" in verdict_report("base", "cand", result, no_judge=False)


def test_a_candidate_that_fails_a_known_gap_another_way_is_no_go():
    """A baseline that stalled on the server excuses no stand-in reply: the gate must fail the same way."""
    def answered(index, label):
        failing = row("global.model-answered", ok=False, hard=True, case=GAP, sample=f"{index}-0") | {"reason": label}
        return {"result": "FAIL", "samples": [{"sample": f"{index}-0", "label": label, "checks": [failing]}]}

    def case(*labels):
        repeats = [answered(index, label) for index, label in enumerate(labels)]
        return {"section": "tools", "driver": "turn", "repeats": repeats}

    base = stable() | {GAP: case("call-failed", "call-failed")}
    result = compare(base, {key: entry("PASS") for key in stable()} | {GAP: case("stand-in")})
    assert result.outcome == "NO-GO"
    assert [(each["id"], each["reason"]) for each in result.hard_failures] == [("global.model-answered", "stand-in")]
    assert [each["candidate"] for each in result.known_gaps] == ["fails differently"]
    assert "(failed: call-failed); candidate fails it another way" in verdict_report("base", "cand", result,
                                                                                   no_judge=False)
    assert verdict.baseline_gates(scores(base))[0][0]["reasons"] == ["call-failed"]
    same = compare(base, {key: entry("PASS") for key in stable()} | {GAP: case("call-failed")})
    assert same.outcome == "GO" and [each["candidate"] for each in same.known_gaps] == ["fails"]


def test_a_known_speed_gap_matches_on_its_deadline_not_the_call_index():
    def first_token(sample, call):
        return row("speed.first-token", ok=False, hard=True, case="chat.case-0", sample=sample) | {
            "reason": f"call {call} hit first_byte"}

    base = scores(stable(), speed_checks=[first_token("0-0", 0), first_token("1-0", 2)])
    cand = scores({key: entry("PASS") for key in stable()}, repeats=1, speed_checks=[first_token("0-0", 1)])
    result = verdict.compare(base, cand)
    assert result.hard_failures == [] and [each["candidate"] for each in result.known_gaps] == ["fails"]


def test_another_hard_gate_on_a_gap_case_is_still_no_go():
    base = stable() | {GAP: gated(True, True)}
    other = row("records", ok=False, hard=True, case=GAP, sample="0-0")
    result = compare(base, {key: entry("PASS") for key in stable()} | {GAP: gated(True, extra=[other])})
    assert result.outcome == "NO-GO" and [each["id"] for each in result.hard_failures] == ["records"]


def test_a_hard_gate_the_baseline_fails_only_sometimes_is_a_flaky_baseline_gap():
    """The production model itself is unreliable there (the live Qwen4 repair.style-keeps-times, 1 of 2): no verdict
    could ever be reached if it blocked one, so the candidate failing it is no regression and no hard failure, only
    listed, and passing it in every repeat is an improvement."""
    base = stable() | {GAP: gated(True, False)}
    cand = {key: entry("PASS") for key in stable()}
    result = verdict.compare(scores(base), scores(cand | {GAP: gated(True, False)}))
    assert result.outcome == "GO" and result.hard_failures == [] and result.reasons == []
    assert [(each["case"], each["id"], each["failed"], each["of"], each["candidate"], each["candidate_failed"],
             each["candidate_of"]) for each in result.flaky_gates] == [(GAP, "build", [0], 2, "fails", 1, 2)]
    report = verdict_report("base", "cand", result, no_judge=False)
    assert "`build` (tools.gap): server, the tool parser (failed: missed); baseline fails this sometimes (1 of 2 " \
           "repeats); candidate failed it 1 of 2" in report
    assert f"flaky baseline gaps: build ({GAP}, candidate failed it 1 of 2)" in "\n".join(verdict_lines(result))

    improved = verdict.compare(scores(base), scores(cand | {GAP: gated(False, False)}))
    assert improved.outcome == "GO" and [each["candidate"] for each in improved.flaky_gates] == ["passes"]
    assert "candidate failed it 0 of 2; it passes every repeat: an improvement" in verdict_report(
        "base", "cand", improved, no_judge=False)


def test_a_candidate_failing_a_flaky_baseline_gap_more_often_is_called_out():
    """Excused as §8.2 says (any number of its repeats), but not silently: the report says it got worse there."""
    base = stable() | {GAP: gated(True, False)}
    result = compare(base, {key: entry("PASS") for key in stable()} | {GAP: gated(True, True)})
    assert result.outcome == "GO" and result.hard_failures == []
    assert "candidate failed it 2 of 2; more often than the baseline" in verdict_report("base", "cand", result,
                                                                                       no_judge=False)
    assert f"flaky baseline gaps: build ({GAP}, candidate failed it 2 of 2, more often than the baseline)" in \
        "\n".join(verdict_lines(result))


def test_a_candidate_that_fails_a_flaky_baseline_gap_another_way_is_no_go():
    base = stable() | {GAP: gated(True, False)}
    other = gated(True)
    other["repeats"][0]["samples"][0]["checks"][0]["reason"] = "another way"
    result = compare(base, {key: entry("PASS") for key in stable()} | {GAP: other})
    assert result.outcome == "NO-GO" and [each["id"] for each in result.hard_failures] == ["build"]
    assert [each["candidate"] for each in result.flaky_gates] == ["fails differently"]


def test_a_speed_gate_counts_by_the_repeat_its_sample_names():
    def chunk_gap(sample, ok):
        return row("speed.chunk-gap", ok=ok, hard=True, owner="model", case="chat.case-0", sample=sample)

    base = stable()
    always = scores(base, speed_checks=[chunk_gap("0-0", False), chunk_gap("1-0", False)])
    gaps, flaky = verdict.baseline_gates(always)
    assert [(each["case"], each["id"]) for each in gaps] == [("chat.case-0", "speed.chunk-gap")] and flaky == []
    once = scores(base, speed_checks=[chunk_gap("0-0", False), chunk_gap("1-0", True)])
    assert [each["id"] for each in verdict.baseline_gates(once)[1]] == ["speed.chunk-gap"]


def test_a_probe_hard_gate_the_baseline_fails_is_still_diagnostic():
    probe = {"id": "compat.settings-test.cold", "probe": "compat.settings-test", "state": "cold", "outcome": "timeout",
             "pass": False, "hard": True, "owner": "dom", "hint": "TEST_TIMEOUT", "detail": {}}
    result = compare(stable(), {key: entry("PASS") for key in stable()}, base_probes=[probe])
    assert result.outcome == "DIAGNOSTIC" and any("compat.settings-test.cold" in reason for reason in result.reasons)


def test_the_run_report_flags_a_silence_only_a_malformed_retry_left():
    lucky = entry("PASS", "PASS")
    lucky["repeats"][0]["samples"][0] |= {"label": "silent", "flag": "emptied by a malformed retry"}
    text = run_report("base", {"git": {}}, scores(stable() | {"chat.lucky": lucky}), [])
    assert "## Flagged samples" in text and "- chat.lucky 0-0: silent, emptied by a malformed retry" in text
    assert "## Flagged samples" not in run_report("base", {"git": {}}, scores(stable()), [])
    runaway = entry("FAIL", "FAIL")
    runaway["repeats"][1]["samples"][0] |= {"label": "over-call-budget", "flag": "past max_calls"}
    text = run_report("base", {"git": {}}, scores(stable() | {"tools.loop": runaway}), [])
    assert "- tools.loop 0-0: over-call-budget, past max_calls" in text


def test_the_run_report_lists_its_known_gaps_first():
    base = scores(stable() | {GAP: gated(True, True), "tools.wobbly": gated(True, False, case="tools.wobbly")})
    text = run_report("base", {"git": {}}, base, [])
    top = text.index("## Known baseline gaps")
    assert top < text.index("## Probes")
    assert f"`build` ({GAP})" in text[top:text.index("## Probes")]
    assert "baseline fails this sometimes (1 of 2 repeats)" in text[top:text.index("## Probes")]
    assert "tools.wobbly" in text


def test_each_gap_is_printed_once():
    """One heading, each intro once, and each gap line once, in the run report and in the verdict."""
    wobbly = "tools.wobbly"
    base = scores(stable() | {GAP: gated(True, True), wobbly: gated(True, False, case=wobbly)})
    cand = scores({key: entry("PASS") for key in stable()} | {GAP: gated(True), wobbly: gated(True, case=wobbly)},
                  repeats=1)
    for text in (run_report("base", {"git": {}}, base, []),
                 verdict_report("base", "cand", verdict.compare(base, cand), no_judge=False)):
        lines = text.splitlines()
        assert lines.count("## Known baseline gaps") == 1
        gap_lines = [line for line in lines if line.startswith(("- `build` (tools.", "Hard gates"))]
        assert len(gap_lines) == len(set(gap_lines)) == 4, gap_lines


@pytest.mark.parametrize("side", ["base", "cand"])
def test_a_run_finalised_incomplete_by_a_bench_bug_is_diagnostic(side):
    result = compare(stable(), {key: entry("PASS") for key in stable()},
                     **{f"{side}_status": "incomplete", f"{side}_reason": "bench-bug"})
    assert result.outcome == "DIAGNOSTIC" and any("bench-bug" in reason for reason in result.reasons)


def test_a_baseline_with_one_repeat_is_diagnostic():
    base = {key: entry("PASS", section="chat") for key in stable()}
    result = compare(base, {key: entry("PASS") for key in stable()}, base_repeats=1)
    assert result.outcome == "DIAGNOSTIC" and any("1 repeat" in reason for reason in result.reasons)


def test_single_case_sections_are_judged_on_their_own_case():
    base = stable() | {"speed.recovery": entry("PASS", "PASS", section="speed", driver="recovery"),
                       "social.task-failed-quiet": entry("PASS", "PASS", section="social", driver="social")}
    cand = {key: entry("PASS", section=value["section"], driver=value["driver"]) for key, value in base.items()}
    result = compare(base, cand)
    assert result.outcome == "GO"
    assert result.sections["speed"]["outcome"] == "PASS" and result.sections["speed"]["stable"] == 1
    assert result.sections["social"]["outcome"] == "PASS"


def test_too_little_stable_evidence_is_inconclusive():
    one = {"chat.only": entry("PASS", "PASS")}
    assert compare(one, {"chat.only": entry("PASS")}).outcome == "INCONCLUSIVE"
    # three stable of eight: fewer than half the selection
    base = stable(3) | {f"chat.gap-{i}": entry("FAIL", "FAIL") for i in range(5)}
    result = compare(base, {key: entry("PASS") for key in base})
    assert result.outcome == "INCONCLUSIVE" and any("stable" in reason for reason in result.reasons)


def test_the_speed_rule():
    cand = {key: entry("PASS") for key in stable()}
    slow = compare(stable(), cand, cand_walls=[10.0] * 5 + [16.0])  # p90 1.6x the baseline's
    assert slow.outcome == "NO-GO" and slow.speed["outcome"] == "FAIL"
    assert compare(stable(), cand, cand_walls=[15.0] * 6).outcome == "GO"  # 1.5x is allowed
    few = compare(stable(), cand, cand_walls=[10.0] * 5)
    assert few.outcome == "INCONCLUSIVE" and few.speed["outcome"] == "INCONCLUSIVE"



def test_a_decode_floor_replaces_the_turn_time_rule():
    cand_scores = scores({key: entry("PASS") for key in stable()}, repeats=1, walls=[30.0] * 6)
    cand_scores["speed"]["decode_tps"] = {"p50": 114.5}
    base_scores = scores(stable())
    assert verdict.compare(base_scores, cand_scores).speed["outcome"] == "FAIL"  # 3x the turn time
    floored = verdict.compare(base_scores, cand_scores, decode_floor=100)
    assert floored.outcome == "GO" and floored.speed["outcome"] == "PASS"
    under = verdict.compare(base_scores, cand_scores, decode_floor=120)
    assert under.outcome == "NO-GO" and "below the 120 tok/s floor" in under.speed["reason"]
    del cand_scores["speed"]["decode_tps"]
    assert verdict.compare(base_scores, cand_scores, decode_floor=100).speed["outcome"] == "INCONCLUSIVE"

# ---- the full tier ---------------------------------------------------------------------------------------------------

FULL = {"nav": {"successes": 3, "false_done": []}, "sim": {"hard_failures": []}}
JUDGED = {"pairs": 24, "wins": 12, "ties": 2, "missing": []}


def full(base_extra=FULL, cand_extra=FULL, judge=JUDGED, base_components=None, cand_components=None):
    def run(extra, components, repeats):
        made = scores(stable(), tier="full", repeats=repeats, **extra)
        made["components"] |= components or {}
        return made
    return verdict.compare(run(base_extra, base_components, 2), run(cand_extra, cand_components, 1), judge=judge)


def test_a_full_comparison_with_every_component_is_go():
    assert full().outcome == "GO"


def test_a_missing_required_judgment_rules_out_a_full_go():
    result = full(judge=JUDGED | {"missing": ["chat.owner-banter-off/0-0"]})
    assert result.outcome == "INCONCLUSIVE" and result.full["voice"]["outcome"] == "INCONCLUSIVE"
    assert full(judge=JUDGED | {"pairs": 19}).outcome == "INCONCLUSIVE"  # fewer than 20 pairs


def test_a_voice_win_rate_below_040_fails():
    result = full(judge={"pairs": 20, "wins": 6, "ties": 3, "missing": []})  # (6 + 1.5) / 20 = 0.375
    assert result.outcome == "NO-GO" and result.full["voice"]["outcome"] == "FAIL"
    assert full(judge={"pairs": 20, "wins": 7, "ties": 2, "missing": []}).outcome == "GO"  # 0.40


@pytest.mark.parametrize(("kwargs", "missing"), [
    ({"judge": None}, ["judge"]),
    ({"cand_components": {"nav": False}}, ["nav"]),
    ({"base_components": {"sim": False}}, ["sim"]),
    ({"base_components": {"nav": False, "sim": False}, "cand_components": {"nav": False, "sim": False},
      "judge": None}, ["judge", "nav", "sim"]),
])
def test_a_full_comparison_missing_a_component_is_at_best_inconclusive(kwargs, missing):
    result = full(**kwargs)
    assert result.outcome == "INCONCLUSIVE" and result.full["missing"] == missing
    assert any(", ".join(missing) in reason for reason in result.reasons)


def test_nav_and_sim_gates():
    false_done = full(cand_extra=FULL | {"nav": {"successes": 3, "false_done": ["nav.open-settings"]}})
    assert false_done.outcome == "NO-GO" and "nav.open-settings" in {each["id"] for each in false_done.hard_failures}
    fewer = full(cand_extra=FULL | {"nav": {"successes": 2, "false_done": []}})
    assert fewer.outcome == "INCONCLUSIVE" and fewer.full["nav"]["outcome"] == "INCONCLUSIVE"
    bars = [{"id": "sim.no-leak", "owner": "dom", "hint": "between_chats"}]
    sim = full(cand_extra=FULL | {"sim": {"hard_failures": bars}})
    assert sim.outcome == "NO-GO" and "sim.no-leak" in {each["id"] for each in sim.hard_failures}


def test_a_quick_comparison_needs_no_full_component():
    result = verdict.compare(scores(stable()), scores({key: entry("PASS") for key in stable()}, repeats=1))
    assert result.outcome == "GO" and result.full == {}


# ---- scoring captured files ------------------------------------------------------------------------------------------


def test_score_run_collapses_samples_and_repeats_from_captured_files():
    tool_case = Case.model_construct(
        id="background.reminder-in-character", section="background", tier="quick", driver="reminder", chat="owner",
        at=AT, checks=[Check(id="set", kind="tool_called", name="set_reminder", hard=False)], pinned=[],
    )

    def outcome(name, tools):
        return {"case": tool_case.id, "sample": name, "delivered": None, "performed": [], "sent": [], "tools": tools,
                "store": {}, "fleet": [], "steps": [], "wall_s": 1.0, "error": "", "extra": {},
                "provenance": {"label": "first"}}

    called = [{"name": "set_reminder", "arguments": {}, "result": "ok"}]
    found = {
        "manifest": {"tier": "quick", "repeats": 2, "status": "complete", "reason": None,
                     "probes": [], "probe_checks": [], "components": {"probes": True, "cases": True}},
        "calls": {tool_case.id: {"0-0": [], "1-0": []}},
        "outcomes": {tool_case.id: {"0-0": outcome("0-0", called), "1-0": outcome("1-0", [])}},
    }
    scored = verdict.score_run(found, [tool_case])
    case = scored["cases"][tool_case.id]
    assert [each["result"] for each in case["repeats"]] == ["PASS", "FAIL"]
    assert case["result"] == "FLAKY" and case["section"] == "background"
    assert scored["repeats"] == 2 and scored["status"] == "complete"
    assert {each["id"] for each in scored["speed_checks"]} == {"speed.first-token", "speed.chunk-gap", "speed.overall"}


def test_score_run_attributes_each_sample_again_from_its_captured_calls():
    """Provenance is a function of the captured calls, steps and delivered actions, so `dom bench score` applies a
    fixed attribution to an old run: here a call Dom cut at its chunk-gap deadline, stored as `unattributed` before
    `call-failed` existed, scores as a FAIL, not an ERROR."""
    turn = Case.model_construct(id="tools.stalled", section="tools", tier="quick", driver="turn", chat="owner", at=AT,
                                checks=[], pinned=[])
    stalled = {"kind": "chat", "step_index": 1, "state": "partial", "error": "ReadTimeout: ", "response": None,
               "trace": {"kind": "chat", "deadline": "between_chunks", "status": "ReadTimeout"}}
    stored = {"case": turn.id, "sample": "0-0", "delivered": None, "performed": [], "sent": [], "tools": [],
              "store": {}, "fleet": [], "steps": ["effort=light (jev 1.00)"], "wall_s": 33.0, "error": "ReadTimeout",
              "extra": {}, "provenance": {"label": "unattributed", "reason": "no candidate"}}
    found = {"manifest": {"tier": "quick", "repeats": 1, "status": "complete"},
             "calls": {turn.id: {"0-0": [stalled]}}, "outcomes": {turn.id: {"0-0": stored}}}
    scored = verdict.score_run(found, [turn])["cases"][turn.id]
    sample = scored["repeats"][0]["samples"][0]
    assert (sample["label"], sample["flag"]) == ("call-failed", "between_chunks")
    assert scored["result"] == "FAIL"
    answered = next(row for row in sample["checks"] if row["id"] == "global.model-answered")
    assert (answered["pass"], answered["reason"]) == (False, "call-failed")
