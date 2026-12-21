"""Scores and the verdict (spec §8): GO, NO-GO, INCONCLUSIVE or DIAGNOSTIC from a baseline and a candidate run.

`score_run` turns one run's captured files into its `scores.json`: every sample scored by the check registry, a
repeat's samples collapsed into a repeat result and the repeats into a case result (`dom.bench.checks.core`), the
probes' rows and the speed checks and metrics (`dom.bench.speed`). It never makes a call, so `dom bench score` gives
the same file again. `compare` reads two such scores. Identity (the same commit, tier, selection and bench version,
spec §11.1) is checked by the caller before it; `compare` itself refuses a verdict on an incomplete run, a baseline
of fewer than `MIN_BASELINE_REPEATS`, or a baseline that fails a probe, nav or sim hard gate (all DIAGNOSTIC). A case's
hard gate the baseline fails in every repeat is a **known baseline gap**, and one it fails only in some repeats a
**flaky baseline gap** (spec §8.2): the candidate failing it the same way is no regression and no hard failure, only
listed, and passing it in every repeat is an improvement. Then, in the spec's order: the
candidate's other hard gates, paired regressions per section over the baseline's stable cases, candidate errors, the
pooled evidence minimum, the speed rule and, for the full tier, the voice, nav and sim rules with their mandatory
components. Failing checks are listed by their `owner` with their `hint`; the Wilson interval is information only.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from dom.bench import conversation, portability, speed
from dom.bench.cases import Case
from dom.bench.checks.compat import hard_failures as probe_failures
from dom.bench.checks.core import ATTRIBUTED, CaseResult, Sample, collapse_repeats, collapse_samples, score_sample
from dom.bench.checks.global_ import CALL_CHECKS
from dom.bench.provenance import attribute

Outcome = Literal["GO", "NO-GO", "INCONCLUSIVE", "DIAGNOSTIC"]
EXIT_CODES: dict[str, int] = {"GO": 0, "NO-GO": 1, "INCONCLUSIVE": 2, "DIAGNOSTIC": 3}
MIN_BASELINE_REPEATS = 2
MIN_STABLE = 2  # pooled stable cases, and at least half the selection
SPEED_FACTOR = 1.5  # candidate turn p50 and p90 at most this times the baseline's
MIN_TURN_SAMPLES = 6  # on each side, for the speed rule
VOICE_MIN_PAIRS = 20
VOICE_MIN_RATE = 0.40
WILSON_Z = 1.6449  # a 90% interval
COMPONENTS = ("judge", "nav", "sim")  # mandatory for a full GO
CALL_CHECK_IDS = frozenset(check.id for check in CALL_CHECKS)  # kept on an unattributed sample: they need no answer


# ---- scores ---------------------------------------------------------------------------------------------------------


def score_run(found: dict, cases: list[Case]) -> dict:
    """One run's `scores.json` from its captured files (`rundir.read_run`): the manifest's probe rows, the speed checks
    and metrics, and per case its section, driver, repeats (`{result, samples}`, samples named `<repeat>-<n>`) and case
    result. Each attributed sample's provenance is worked out again from its calls, steps and delivered actions."""
    from dom.bench.capture import Outcome as Captured

    manifest = found["manifest"]
    scored: dict[str, dict] = {}
    for case in cases:
        outcomes = found["outcomes"].get(case.id, {})
        by_repeat: dict[int, list[dict]] = defaultdict(list)
        for name in sorted(outcomes, key=_sample_order):
            calls, outcome = found["calls"].get(case.id, {}).get(name, []), Captured.from_json(outcomes[name])
            if case.driver in ATTRIBUTED:  # a function of the captured files: today's attribution, as the checks are
                outcome.provenance = attribute(calls, outcome.steps, outcome).to_json()
            sample = Sample(case, name, calls, outcome)
            row = score_sample(sample)
            if case.driver in ATTRIBUTED:
                row["conversation"] = conversation.observe(sample, row["checks"])
            by_repeat[_sample_order(name)[0]].append(row)
        repeats = [{"result": collapse_samples(rows), "samples": rows} for _, rows in sorted(by_repeat.items())]
        scored[case.id] = {"section": case.section, "driver": case.driver, "repeats": repeats,
                           "result": collapse_repeats([each["result"] for each in repeats]) if repeats else "ERROR"}
    return {
        "tier": manifest.get("tier", "quick"), "repeats": manifest.get("repeats", 1),
        "status": manifest.get("status"), "reason": manifest.get("reason"),
        "probes": manifest.get("probes", []), "probe_checks": manifest.get("probe_checks", []),
        "speed_checks": speed.deadline_checks(found), "speed": speed.summary(found, cases), "cases": scored,
        "portability": portability.extract_run_metadata(found),
        "components": manifest.get("components", {"probes": True, "cases": True, "nav": False, "sim": False}),
        **{part: manifest[part] for part in ("nav", "sim") if part in manifest},
    }


def case_result(entry: dict) -> CaseResult:
    """A case's result from its repeats; a case with none captured is an ERROR."""
    results = [each["result"] for each in entry.get("repeats", ())]
    return collapse_repeats(results) if results else "ERROR"


def check_rows(scores: dict) -> list[dict]:
    """Every check row of a run: the probes', the global checks over the probes' calls, the speed checks, and every
    sample's."""
    return [*scores.get("probes", ()), *_checks(scores)]


def _checks(scores: dict) -> list[dict]:
    """The check rows besides the probes'. An unattributed sample's are left out but for the call checks
    (`CALL_CHECKS`, read from what the server sent, not from the answer provenance attributes): it is a harness error,
    its case is ERROR (spec §8.1), and nothing that rests on its attribution is scored as the model's failure."""
    rows = [*scores.get("probe_checks", ()), *scores.get("speed_checks", ())]
    for entry in scores["cases"].values():
        for each in entry.get("repeats", ()):
            for sample in each["samples"]:
                attributed = sample.get("label") != "unattributed"
                rows.extend(row for row in sample["checks"] if attributed or row["id"] in CALL_CHECK_IDS)
    return rows


def hard_failures(scores: dict) -> list[dict]:
    """The run's failed hard gates: probe hard checks, global and speed hard checks, and every case's hard checks, on
    every sample (spec §8.3 step 1), and the full tier's nav and sim gates."""
    probes = probe_failures(scores.get("probes", []))
    rows = [each for each in _checks(scores) if each["hard"] and each["pass"] is False]
    nav = [{"id": each, "owner": "model", "hint": "dom/desktop: the worker said done on a task it did not finish"}
           for each in (scores.get("nav") or {}).get("false_done", ())]
    return [*probes, *rows, *nav, *(scores.get("sim") or {}).get("hard_failures", ())]


def baseline_gates(scores: dict) -> tuple[list[dict], list[dict]]:
    """The case hard gates the run failed, as (known gaps, flaky gates): each `{case, id, owner, hint, failed, of,
    reasons}`, a known gap failed in every repeat of its case (`failed` names the repeats, `of` counts them, `reasons`
    holds how it failed, by `failed_how`), a flaky one only in some. A case's own and global rows are counted as
    `hard_failures` counts them; a speed row by the repeat its sample names. Probe, nav and sim gates have no repeats
    here and are neither."""
    seen: dict[tuple[str, str], dict] = {}

    def failed(row: dict, repeat: int) -> None:
        if row["hard"] and row["pass"] is False and row.get("case"):
            item = seen.setdefault((row["case"], row["id"]), {
                "case": row["case"], "id": row["id"], "owner": row.get("owner", ""), "hint": row.get("hint", ""),
                "failed": set(), "reasons": set()})
            item["failed"].add(repeat)
            item["reasons"].add(failed_how(row))

    for case_id, entry in scores["cases"].items():
        for index, each in enumerate(entry.get("repeats", ())):
            for sample in each["samples"]:
                attributed = sample.get("label") != "unattributed"
                for row in sample["checks"]:
                    if attributed or row["id"] in CALL_CHECK_IDS:
                        failed(row | {"case": case_id}, index)
    for row in scores.get("speed_checks", ()):
        failed(row, _sample_order(row["sample"])[0])
    gaps, flaky = [], []
    for key, item in sorted(seen.items()):
        repeats = len(scores["cases"].get(key[0], {}).get("repeats", ())) or scores.get("repeats", 1)
        item |= {"failed": sorted(item["failed"]), "of": repeats, "reasons": sorted(item["reasons"])}
        (gaps if len(item["failed"]) >= repeats else flaky).append(item)
    return gaps, flaky


def failed_how(row: dict) -> str:
    """How a hard gate failed, to match a known gap: its reason without a call index, which a retry moves (for
    `global.model-answered` the provenance label); a speed row by its deadline, which its id names."""
    if row["id"].startswith("speed."):
        return row["id"]
    return re.sub(r"^call \d+ ", "call ", str(row.get("reason", "")))


def by_owner(scores: dict) -> dict[str, list[dict]]:
    """The failing checks (`pass` False; information rows are not failures), grouped by owner: `{owner: [{id, hint,
    count, cases}]}`, each check id once with how many rows failed and in which cases."""
    grouped: dict[str, dict[str, dict]] = defaultdict(dict)
    for each in check_rows(scores):
        if each["pass"] is not False:
            continue
        item = grouped[each["owner"]].setdefault(each["id"], {"id": each["id"], "hint": each["hint"], "count": 0,
                                                              "cases": []})
        item["count"] += 1
        if each.get("case") and each["case"] not in item["cases"]:
            item["cases"].append(each["case"])
    return {owner: sorted(items.values(), key=lambda item: item["id"]) for owner, items in sorted(grouped.items())}


# ---- the comparison -------------------------------------------------------------------------------------------------


@dataclass
class Verdict:
    outcome: Outcome
    reasons: list[str] = field(default_factory=list)
    hard_failures: list[dict] = field(default_factory=list)  # the candidate's
    by_owner: dict[str, list[dict]] = field(default_factory=dict)  # the candidate's failing checks
    sections: dict[str, dict] = field(default_factory=dict)
    cases: dict[str, tuple[str, str]] = field(default_factory=dict)  # case id -> (baseline, candidate) result
    errors: list[str] = field(default_factory=list)  # candidate ERRORs on baseline-stable cases
    listed_errors: list[str] = field(default_factory=list)  # candidate ERRORs on other cases
    baseline_gaps: list[str] = field(default_factory=list)
    known_gaps: list[dict] = field(default_factory=list)  # hard gates the baseline failed every time, with the candidate's
    flaky_gates: list[dict] = field(default_factory=list)  # ... failed only in some repeats, with how often the candidate did
    unstable: list[str] = field(default_factory=list)
    speed: dict = field(default_factory=dict)
    full: dict = field(default_factory=dict)
    flags: list[str] = field(default_factory=list)  # thinking above twice the baseline's (information)
    conversation: dict = field(default_factory=dict)
    portability: dict = field(default_factory=dict)  # draft_plugin wire format and serving/reasoning/sampling diffs

    @property
    def exit_code(self) -> int:
        return EXIT_CODES[self.outcome]


def compare(base: dict, cand: dict, *, judge: dict | None = None, decode_floor: float | None = None) -> Verdict:
    """The verdict of `cand` against `base` (two `score_run` results that passed the identity check). `judge` is the
    full tier's judged voice pairs `{pairs, wins, ties, missing}`, None when `--no-judge`. `decode_floor` (tokens/s),
    when the owner sets one, replaces the turn-time rule with an absolute decode-speed floor (`speed_rule`)."""
    result = Verdict("GO")
    result.cases = {case_id: (case_result(base["cases"][case_id]) if case_id in base["cases"] else "ERROR",
                              case_result(entry)) for case_id, entry in cand["cases"].items()}
    for case_id in base["cases"].keys() - cand["cases"].keys():
        result.cases[case_id] = (case_result(base["cases"][case_id]), "ERROR")
    gaps, flaky = baseline_gates(base)
    known = {(gap["case"], gap["id"]): set(gap["reasons"]) for gap in (*gaps, *flaky)}
    result.hard_failures = [row for row in hard_failures(cand)
                            if failed_how(row) not in known.get((row.get("case"), row["id"]), ())]
    result.known_gaps = [gap | {"candidate": _gap_state(cand, gap)} for gap in gaps]
    theirs = {(gate["case"], gate["id"]): gate for gate in (gate for part in baseline_gates(cand) for gate in part)}
    result.flaky_gates = [gate | {"candidate": _gap_state(cand, gate),
                                  "candidate_failed": len(theirs.get((gate["case"], gate["id"]), {}).get("failed", ())),
                                  "candidate_of": len(cand["cases"].get(gate["case"], {}).get("repeats", ()))}
                          for gate in flaky]
    result.by_owner = by_owner(cand)
    result.flags = speed.thinking_flags(base.get("speed", {}), cand.get("speed", {}))
    result.conversation = conversation.paired(base, cand)
    result.portability = portability.compare_portability(base.get("portability"), cand.get("portability"))

    diagnostic = _diagnostic(base, cand)
    inconclusive: list[str] = []
    failed: list[str] = []
    if result.hard_failures:
        failed.append(f"{len(result.hard_failures)} hard gate(s) failed")

    sections: dict[str, dict] = {}
    stable_count = 0
    for case_id, (theirs, mine) in sorted(result.cases.items()):
        section = sections.setdefault(_section(base, cand, case_id), {
            "stable": 0, "passed": 0, "regressions": [], "soft_regressions": [], "improvements": []})
        if theirs == "PASS":
            section["stable"] += 1
            stable_count += 1
            section["passed"] += mine == "PASS"
            if mine == "FAIL":
                section["regressions"].append(case_id)
            elif mine == "FLAKY":
                section["soft_regressions"].append(case_id)
            elif mine == "ERROR":
                result.errors.append(case_id)
        else:
            (result.baseline_gaps if theirs == "FAIL" else result.unstable).append(case_id)
            if theirs == "FAIL" and mine == "PASS":
                section["improvements"].append(case_id)
            if mine == "ERROR":
                result.listed_errors.append(case_id)
    for name, section in sections.items():
        section["outcome"] = _section_outcome(section)
        section["wilson"] = wilson(section["passed"], section["stable"])
        if section["outcome"] == "FAIL":
            failed.append(f"section {name}: {len(section['regressions'])} regressions")
        elif section["outcome"] == "INCONCLUSIVE":
            inconclusive.append(f"section {name}: {_count(section)}")
    result.sections = dict(sorted(sections.items(), key=lambda item: _SECTION_ORDER.get(item[0], 99)))
    if result.errors:
        inconclusive.append("candidate ERROR on baseline-stable case(s): " + ", ".join(result.errors))
    selected = len(result.cases)
    if stable_count < MIN_STABLE or 2 * stable_count < selected:
        inconclusive.append(f"only {stable_count} of {selected} cases are stable on the baseline")

    result.speed = speed_rule(base.get("speed", {}).get("turn_wall", []), cand.get("speed", {}).get("turn_wall", []),
                              decode_floor=decode_floor,
                              cand_decode=(cand.get("speed", {}).get("decode_tps") or {}).get("p50"))
    if result.speed["outcome"] == "FAIL":
        failed.append(result.speed["reason"])
    elif result.speed["outcome"] == "INCONCLUSIVE":
        inconclusive.append(result.speed["reason"])

    if cand.get("tier") == "full" or base.get("tier") == "full":
        result.full = full_rules(base, cand, judge)
        for part in ("voice", "nav"):
            outcome = result.full[part]["outcome"]
            (failed if outcome == "FAIL" else inconclusive if outcome == "INCONCLUSIVE" else []).append(
                f"{part}: {result.full[part]['reason']}")
        if result.full["missing"]:
            inconclusive.append("full tier: no GO without " + ", ".join(result.full["missing"]))

    if diagnostic:
        result.outcome, result.reasons = "DIAGNOSTIC", diagnostic
    elif failed:
        result.outcome, result.reasons = "NO-GO", failed + inconclusive
    elif inconclusive:
        result.outcome, result.reasons = "INCONCLUSIVE", inconclusive
    return result


def _gap_state(cand: dict, gap: dict) -> str:
    """How the candidate did on a known or flaky baseline gap: `fails` it too the way the baseline did (no regression), `fails
    differently` (a hard failure), `passes` it in every sample (an improvement), or `not run` when it has no scored row
    for it."""
    rows = [row for row in _checks(cand) if row.get("case") == gap["case"] and row["id"] == gap["id"]]
    if not rows:
        return "not run"
    failing = [row for row in rows if row["pass"] is False]
    if not failing:
        return "passes"
    return "fails" if all(failed_how(row) in gap["reasons"] for row in failing) else "fails differently"


def _diagnostic(base: dict, cand: dict) -> list[str]:
    """Why no verdict can be given on these runs, if anything."""
    reasons = []
    for side, scores in (("baseline", base), ("candidate", cand)):
        if scores.get("status") != "complete":
            reasons.append(f"the {side} run is {scores.get('status')}"
                           + (f" ({scores['reason']})" if scores.get("reason") else ""))
    repeats = base.get("repeats", 1)
    if repeats < MIN_BASELINE_REPEATS:
        reasons.append(f"the baseline has {repeats} repeat{'s' if repeats != 1 else ''}; "
                       f"it needs {MIN_BASELINE_REPEATS} to calibrate the floors")
    gated = {(each["case"], each["id"]) for part in baseline_gates(base) for each in part}
    if failing := [row for row in hard_failures(base) if (row.get("case"), row["id"]) not in gated]:
        reasons.append("the baseline fails a hard gate: " + ", ".join(sorted({each["id"] for each in failing})))
    return reasons


_SECTION_ORDER = {name: index for index, name in enumerate(
    ("chat", "tools", "repair", "composed", "background", "speed", "social"))}


def _section(base: dict, cand: dict, case_id: str) -> str:
    return (cand["cases"].get(case_id) or base["cases"][case_id])["section"]


def _section_outcome(section: dict) -> str:
    """FAIL with 2 regressions or more; INCONCLUSIVE with exactly 1, or 2 soft regressions or more; else PASS."""
    if len(section["regressions"]) >= 2:
        return "FAIL"
    if len(section["regressions"]) == 1 or len(section["soft_regressions"]) >= 2:
        return "INCONCLUSIVE"
    return "PASS"


def _count(section: dict) -> str:
    return f"{len(section['regressions'])} regression(s), {len(section['soft_regressions'])} soft regression(s)"


def _sample_order(name: str) -> tuple[int, int]:
    repeat, _, sample = name.partition("-")
    return int(repeat), int(sample or 0)


# ---- the rules ------------------------------------------------------------------------------------------------------


def speed_rule(base_walls: list[float], cand_walls: list[float], *, decode_floor: float | None = None,
               cand_decode: float | None = None) -> dict:
    """Turn wall time: the candidate's p50 and p90 at most `SPEED_FACTOR` times the baseline's, over at least
    `MIN_TURN_SAMPLES` turn samples on each side. With a `decode_floor` the owner accepts slower turns: the rule is
    then the candidate's decode p50 at or above the floor, and the turn times are reported only."""
    numbers = {side: {"samples": len(walls), "p50": speed.percentile(walls, 0.5), "p90": speed.percentile(walls, 0.9)}
               for side, walls in (("baseline", base_walls), ("candidate", cand_walls))}
    if decode_floor is not None:
        if cand_decode is None:
            return {"outcome": "INCONCLUSIVE", **numbers, "reason": "speed: no decode rate measured on the candidate"}
        if cand_decode < decode_floor:
            return {"outcome": "FAIL", **numbers,
                    "reason": f"speed: decode p50 {cand_decode:g} tok/s below the {decode_floor:g} tok/s floor"}
        return {"outcome": "PASS", **numbers,
                "reason": f"ok: decode p50 {cand_decode:g} tok/s at or above the {decode_floor:g} tok/s floor "
                          "(turn times reported, not ruled)"}
    if min(len(base_walls), len(cand_walls)) < MIN_TURN_SAMPLES:
        return {"outcome": "INCONCLUSIVE", **numbers,
                "reason": f"speed: fewer than {MIN_TURN_SAMPLES} turn samples on a side"}
    for q in ("p50", "p90"):
        if numbers["candidate"][q] > SPEED_FACTOR * numbers["baseline"][q]:
            return {"outcome": "FAIL", **numbers,
                    "reason": f"speed: turn {q} above {SPEED_FACTOR}x the baseline's"}
    return {"outcome": "PASS", **numbers, "reason": "ok"}


def voice_rule(judge: dict | None) -> dict:
    """FAIL when the judge's win rate (ties half) is below `VOICE_MIN_RATE` over at least `VOICE_MIN_PAIRS` pairs;
    INCONCLUSIVE when a required judgment is missing or there are fewer pairs."""
    if judge is None:
        return {"outcome": "INCONCLUSIVE", "reason": "not judged", "rate": None}
    pairs = judge.get("pairs", 0)
    rate = (judge.get("wins", 0) + judge.get("ties", 0) / 2) / pairs if pairs else None
    if judge.get("missing"):
        return {"outcome": "INCONCLUSIVE", "reason": f"{len(judge['missing'])} required judgment(s) missing",
                "rate": rate}
    if pairs < VOICE_MIN_PAIRS:
        return {"outcome": "INCONCLUSIVE", "reason": f"{pairs} pairs, fewer than {VOICE_MIN_PAIRS}", "rate": rate}
    if rate < VOICE_MIN_RATE - 1e-9:
        return {"outcome": "FAIL", "reason": f"win rate {rate:.2f} below {VOICE_MIN_RATE}", "rate": rate}
    return {"outcome": "PASS", "reason": "ok", "rate": rate}


def nav_rule(base_nav: dict | None, cand_nav: dict | None) -> dict:
    """Fewer nav successes than the baseline is a regression (one, so INCONCLUSIVE); a false `done` is a hard gate,
    counted by `hard_failures`."""
    if base_nav is None or cand_nav is None:
        return {"outcome": "INCONCLUSIVE", "reason": "not run"}
    if cand_nav.get("successes", 0) < base_nav.get("successes", 0):
        return {"outcome": "INCONCLUSIVE", "reason": "fewer successes than the baseline"}
    return {"outcome": "PASS", "reason": "ok"}


def full_rules(base: dict, cand: dict, judge: dict | None) -> dict:
    """The full tier's voice and nav rules, and which mandatory components either run (or the comparison) skipped."""
    missing = [] if judge is not None else ["judge"]
    for part in ("nav", "sim"):
        if any(not scores.get("components", {}).get(part) or scores.get(part) is None for scores in (base, cand)):
            missing.append(part)
    return {"voice": voice_rule(judge), "nav": nav_rule(base.get("nav"), cand.get("nav")), "missing": missing}


def wilson(passed: int, total: int, z: float = WILSON_Z) -> tuple[float, float] | None:
    """The Wilson score interval of `passed` out of `total` (90% by default), or None with nothing to rate."""
    if total == 0:
        return None
    p = passed / total
    centre = (p + z * z / (2 * total)) / (1 + z * z / total)
    margin = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / (1 + z * z / total)
    return round(max(0.0, centre - margin), 3), round(min(1.0, centre + margin), 3)


def as_json(verdict: Verdict) -> dict[str, Any]:
    return asdict(verdict) | {"exit_code": verdict.exit_code}
