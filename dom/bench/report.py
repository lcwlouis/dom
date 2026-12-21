"""What a run and a comparison say, for the owner (spec §8.3, §10.1, §11.1).

`run_report` is a run's `report.md`: the probes, each section's case results, every case's result beside its budget and
what it actually took, the speed table, and the failing checks grouped by owner with their fixed hints. `verdict_report`
is a comparison's `verdict.md`. The terminal gets only `run_lines` and `verdict_lines`: counts, rates, seconds and case
ids, never what the model wrote or where the endpoint is.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from dom.bench import conversation
from dom.bench.cases import Case
from dom.bench.verdict import Verdict, baseline_gates, by_owner, case_result, hard_failures

RESULTS = ("PASS", "FAIL", "FLAKY", "ERROR")


# ---- one run --------------------------------------------------------------------------------------------------------


def run_report(name: str, manifest: dict, scores: dict, cases: list[Case]) -> str:
    git = manifest.get("git") or {}
    lines = [
        f"# dom bench run {name}", "",
        f"- status: {_status(scores)}",
        f"- tier: {scores.get('tier')}, repeats: {scores.get('repeats')}",
        f"- commit: {(git.get('sha') or '')[:12]} ({'clean' if git.get('clean') else 'changes in dom or tests'})",
        f"- started {manifest.get('started')}, ended {manifest.get('ended')}",
    ]
    if pilot := manifest.get("pilot"):
        lines.append(f"- pilot: prefill {_num(pilot.get('prefill'))} tok/s, decode {_num(pilot.get('decode'))} tok/s, "
                     f"quick predicted {_num(pilot.get('quick_minutes'))} min")
    lines += _gaps(*baseline_gates(scores), intro="Hard gates this run failed in every repeat: as the baseline, a "
                   "candidate failing them too is no regression (spec §8.2). Each needs an explanation.",
                   flaky_intro="Hard gates this run failed only in some repeats: the model is unreliable there. As the "
                   "baseline, a candidate failing them the same way is no regression, only listed (spec §8.2). Each "
                   "needs an explanation.")
    lines += ["", "## Probes", "", "| Probe | Outcome | Result |", "|---|---|---|"]
    lines += [f"| {row['id']} | {row['outcome']} | {_pass(row['pass'], row['hard'])} |"
              for row in scores.get("probes", ())]
    lines += _sections(scores)
    lines += _cases(scores, cases)
    lines += _flagged(scores)
    lines += _conversation(conversation.summary(scores))
    lines += _speed(scores.get("speed") or {})
    lines += _portability(scores.get("portability") or {})
    lines += _owners(by_owner(scores))
    return "\n".join(lines) + "\n"


def run_lines(name: str, scores: dict) -> list[str]:
    counts = Counter(case_result(entry) for entry in scores["cases"].values())
    speed = scores.get("speed") or {}
    decode = (speed.get("decode_tps") or {}).get("p50")
    lines = [
        f"run {name}: {_status(scores)}, {scores.get('tier')}, {scores.get('repeats')} repeat(s)",
        "cases: " + ", ".join(f"{counts.get(result, 0)} {result}" for result in RESULTS),
        (f"decode p50 {_num(decode)} tok/s; turn wall p50 {_num(speed.get('wall_p50'))} s, "
         f"p90 {_num(speed.get('wall_p90'))} s"),
    ]
    failed = hard_failures(scores)
    if failed:
        lines.append(f"hard gates failed: {len(failed)} ({', '.join(sorted({row['id'] for row in failed}))})")
    for result in ("FAIL", "FLAKY", "ERROR"):
        ids = [case_id for case_id, entry in scores["cases"].items() if case_result(entry) == result]
        if ids:
            lines.append(f"{result}: {', '.join(ids)}")
    return lines


def _status(scores: dict) -> str:
    return str(scores.get("status")) + (f" ({scores['reason']})" if scores.get("reason") else "")


def _sections(scores: dict) -> list[str]:
    sections: dict[str, Counter] = {}
    for entry in scores["cases"].values():
        sections.setdefault(entry["section"], Counter())[case_result(entry)] += 1
    lines = ["", "## Sections", "", "| Section | " + " | ".join(RESULTS) + " |", "|---|" + "---|" * len(RESULTS)]
    lines += [f"| {name} | " + " | ".join(str(counts.get(result, 0)) for result in RESULTS) + " |"
              for name, counts in sections.items()]
    return lines


def _cases(scores: dict, cases: list[Case]) -> list[str]:
    """Each case's result and repeats, its budget (expected seconds at 20 and 60 tokens a second) beside the most any
    sample took."""
    by_id = {case.id: case for case in cases}
    actuals = (scores.get("speed") or {}).get("actuals") or {}
    lines = ["", "## Cases", "",
             "| Case | Result | Repeats | Budget s (20 / 60 tok/s) | Actual s | Calls | Output tokens |",
             "|---|---|---|---|---|---|---|"]
    for case_id, entry in scores["cases"].items():
        case = by_id.get(case_id)
        budget = case.budget if case is not None else None
        planned = f"{budget.seconds_20:g} / {budget.seconds_60:g}" if budget is not None else "-"
        actual = actuals.get(case_id) or {}
        repeats = " ".join(each["result"] for each in entry.get("repeats", ()))
        lines.append(f"| {case_id} | {case_result(entry)} | {repeats or '-'} | {planned} | "
                     f"{_num(actual.get('seconds'))} | {actual.get('calls', '-')} | "
                     f"{actual.get('output_tokens', '-')} |")
    return lines


def _flagged(scores: dict) -> list[str]:
    """The samples whose provenance carries a reason worth a look: a silence only a malformed retry left (it passes a
    `silent` check by luck), a call Dom cut at its deadline, a turn that ran past its call budget."""
    rows = [f"- {case_id} {sample['sample']}: {sample['label']}, {sample['flag']}"
            for case_id, entry in scores["cases"].items() for each in entry.get("repeats", ())
            for sample in each["samples"]
            if sample.get("flag") and sample.get("label") in ("silent", "call-failed", "over-call-budget")]
    return ["", "## Flagged samples", "", *rows] if rows else []


def _conversation(groups: dict, *, paired: bool = False) -> list[str]:
    if not groups:
        return []
    title = "Matched conversation samples" if paired else "Conversation samples"
    lines = ["", f"## {title}", "",
             "| Group | Samples | Offered | Chose first | Readable | Repair requested | Sent | Effects | Useful ms p50 / p90 (n) |",
             "|---|---|---|---|---|---|---|---|---|"]
    for group, row in groups.items():
        cells = [f"{yes}/{count}" if count else "-" for yes, count in
                 (row[key] for key in ("offered", "requested", "readable", "repair", "sent", "effects"))]
        p50, p90, count = row["useful_ms"]
        timing = f"{p50} / {p90} ({count})" if count else "-"
        lines.append(f"| {group} | {row['samples']} | " + " | ".join(cells) + f" | {timing} |")
    return [*lines, "",
            "Counts use applicable observations only. Offered and Chose first refer to any required tool in the "
            "first request and the first tool named in its response. Readable measures whether Dom parsed the "
            "first non-tool response, including intentional silence. Repair counts requests even when discarded.",
            "", "Sent includes cards, edits and reactions to the simulated chat. Effects counts samples passing "
            "all declared reminder, proposal, draft or build checks. Useful time starts at driver entry and ends "
            "at the first recorded useful response. Comparisons time only samples with both measurements. "
            "Missing observations are excluded. These figures are diagnostic."]


def _speed(speed: dict) -> list[str]:
    first = speed.get("first_byte") or {}
    decode = speed.get("decode_tps") or {}
    lines = ["", "## Speed", "", "| Metric | Value |", "|---|---|",
             f"| first token / deadline, p90 ({first.get('calls', 0)} calls) | {_num(first.get('p90_ratio'))} |",
             (f"| decode tok/s p50 / p90 ({decode.get('calls', 0)} calls) | "
              f"{_num(decode.get('p50'))} / {_num(decode.get('p90'))} |"),
             (f"| turn wall s p50 / p90 ({len(speed.get('turn_wall') or ())} samples) | "
              f"{_num(speed.get('wall_p50'))} / {_num(speed.get('wall_p90'))} |"),
             f"| would offer the switch (owner-DM samples) | {sum((speed.get('would_offer') or {}).values())} |"]
    for row in speed.get("reasoning") or ():
        lines.append(f"| reasoning tokens, {row['kind']} at {row['effort'] or 'server default'} ({row['calls']} calls) "
                     f"| {row['tokens']} (p50 {_num(row['p50'])}) |")
    for case_id, share in (speed.get("cached_share") or {}).items():
        lines.append(f"| cached share of later warm calls, {case_id} | {_num(share)} |")
    return lines


def _gaps(gaps: list[dict], flaky: list[dict], *, intro: str, flaky_intro: str) -> list[str]:
    """The known baseline gaps and the flaky baseline gaps (`verdict.baseline_gates`), under one heading, each once;
    with the candidate's result when the rows carry it (a comparison)."""
    if not gaps and not flaky:
        return []
    lines = ["", "## Known baseline gaps"]
    if gaps:
        lines += ["", intro, ""]
        lines += [_gap(gap) + _GAP_STATES.get(gap.get("candidate"), "") for gap in gaps]
    if flaky:
        lines += ["", flaky_intro, ""]
        lines += [_gap(each) + f"; baseline fails this sometimes ({len(each['failed'])} of {each['of']} repeats)"
                  + _flaky_state(each) for each in flaky]
    return lines


_GAP_STATES = {"passes": "; candidate passes: an improvement", "fails": "; candidate fails it too",
               "fails differently": "; candidate fails it another way: a hard failure",
               "not run": "; candidate has no result for it"}


def _gap(gap: dict) -> str:
    how = f" (failed: {', '.join(gap['reasons'])})" if gap.get("reasons") else ""
    return f"- `{gap['id']}` ({gap['case']}): {gap['owner']}, {gap['hint'] or 'no hint'}{how}"


def _flaky_state(gate: dict) -> str:
    if "candidate" not in gate:
        return ""
    after = {"passes": "; it passes every repeat: an improvement",
             "fails differently": "; it fails it another way: a hard failure",
             "not run": "; it has no result for it"}.get(gate["candidate"], "")
    if _more_often(gate):
        after = "; more often than the baseline"
    return f"; candidate failed it {gate['candidate_failed']} of {gate['candidate_of']}{after}"


def _more_often(gate: dict) -> bool:
    """The candidate fails a flaky baseline gap the same way at a higher rate: still excused (§8.2), but worse."""
    return (gate.get("candidate") == "fails" and gate["candidate_of"] > 0
            and gate["candidate_failed"] * gate["of"] > len(gate["failed"]) * gate["candidate_of"])


def _owners(grouped: dict[str, list[dict]]) -> list[str]:
    lines = ["", "## Failing checks by owner", ""]
    if not grouped:
        return [*lines, "None."]
    for owner, items in grouped.items():
        lines.append(f"### {owner}")
        lines.append("")
        for item in items:
            where = f" in {', '.join(item['cases'])}" if item["cases"] else ""
            lines.append(f"- `{item['id']}` ({item['count']}){where}: {item['hint'] or 'no hint'}")
        lines.append("")
    return lines


# ---- a comparison ---------------------------------------------------------------------------------------------------


def verdict_report(base_name: str, cand_name: str, result: Verdict, *, no_judge: bool) -> str:
    lines = [f"# dom bench compare {base_name} vs {cand_name}", "",
             f"**{result.outcome}** (exit {result.exit_code})", ""]
    lines += [f"- {reason}" for reason in result.reasons] or ["- every rule holds"]
    lines += _gaps(result.known_gaps, result.flaky_gates, intro="Hard gates the baseline failed in every repeat: the "
                   "candidate failing them too is no regression; passing them is an improvement.",
                   flaky_intro="Hard gates the baseline failed only in some repeats (flaky baseline gaps): the "
                   "candidate failing them the same way is no regression and no hard failure; passing them in every "
                   "repeat is an improvement.")
    if no_judge:
        lines += ["", "Judged: no (`--no-judge`): a full comparison cannot be GO."]
    if result.sections:
        lines += ["", "## Sections", "",
                  "| Section | Stable | Regressions | Soft regressions | Improvements | Outcome | 90% Wilson |",
                  "|---|---|---|---|---|---|---|"]
        for name, section in result.sections.items():
            wilson = section.get("wilson")
            interval = f"{wilson[0]:.2f}-{wilson[1]:.2f}" if wilson else "-"
            lines.append(f"| {name} | {section['stable']} | {_ids(section['regressions'])} | "
                         f"{_ids(section['soft_regressions'])} | {_ids(section['improvements'])} | "
                         f"{section['outcome']} | {interval} |")
    lines += ["", "## Cases (baseline, candidate)", "", "| Case | Baseline | Candidate |", "|---|---|---|"]
    lines += [f"| {case_id} | {theirs} | {mine} |" for case_id, (theirs, mine) in sorted(result.cases.items())]
    for label, ids in (("Baseline gaps", result.baseline_gaps), ("Unstable on the baseline", result.unstable),
                       ("Candidate errors on other cases", result.listed_errors)):
        if ids:
            lines += ["", f"{label}: {', '.join(ids)}"]
    if result.speed:
        speed = result.speed
        lines += ["", "## Speed", "", f"{speed['outcome']}: {speed['reason']}", "",
                  "| Side | Turn samples | p50 s | p90 s |", "|---|---|---|---|"]
        lines += [f"| {side} | {speed[side]['samples']} | {_num(speed[side]['p50'])} | {_num(speed[side]['p90'])} |"
                  for side in ("baseline", "candidate")]
    if result.flags:
        lines += ["", f"Thinking above twice the baseline's (information): {', '.join(result.flags)}"]
    lines += _conversation(result.conversation, paired=True)
    lines += _portability_diff(result.portability)
    if result.hard_failures:
        lines += ["", "## Hard gates failed", ""]
        lines += [f"- `{row['id']}`{_case(row)}: {row.get('owner', '')}, {row.get('hint', '')}"
                  for row in result.hard_failures]
    lines += _owners(result.by_owner)
    return "\n".join(lines) + "\n"


def verdict_lines(result: Verdict) -> list[str]:
    lines = [f"{result.outcome} (exit {result.exit_code})", *result.reasons]
    for name, section in result.sections.items():
        lines.append(f"{name}: {section['stable']} stable, {len(section['regressions'])} regression(s), "
                     f"{len(section['soft_regressions'])} soft, {section['outcome']}")
    if result.hard_failures:
        lines.append("hard gates failed: " + ", ".join(sorted({row["id"] for row in result.hard_failures})))
    if result.known_gaps:
        lines.append("known baseline gaps: " + ", ".join(
            f"{gap['id']} ({gap['case']}, candidate {gap['candidate']})" for gap in result.known_gaps))
    if result.flaky_gates:
        lines.append("flaky baseline gaps: " + ", ".join(
            f"{gate['id']} ({gate['case']}, candidate failed it {gate['candidate_failed']} of {gate['candidate_of']}"
            f"{', more often than the baseline' if _more_often(gate) else ''})"
            for gate in result.flaky_gates))
    for warning in (result.portability or {}).get("warnings") or ():
        lines.append(f"portability: {warning}")
    return lines


def _portability(meta: dict) -> list[str]:
    if not meta:
        return []
    draft = (meta.get("draft_plugin") or {}).get("formats") or ()
    serving = meta.get("serving") or {}
    reasoning = meta.get("reasoning") or {}
    sampling = meta.get("sampling") or {}
    template = meta.get("template") or {}
    if not (draft or serving or reasoning.get("sent_efforts") or reasoning.get("reasoning_keys")
            or sampling.get("params") or template):
        return []
    lines = ["", "## Portability metadata", ""]
    if catalogue := meta.get("catalogue"):
        counts, sizes = catalogue["tools"], catalogue["bytes"]
        lines.append(f"- Captured requests with tools offered {counts[0]} to {counts[1]} tools "
                     f"({sizes[0]:,} to {sizes[1]:,} bytes of minified UTF-8 JSON).")
    if draft:
        parts = [f"{e['format']} (page={e['page_type']}, hash={(e['schema_hash'] or '')[:12]}, calls={e['calls']})"
                 for e in draft]
        lines.append("- draft_plugin wire: " + "; ".join(parts))
    if serving:
        summary = ", ".join(f"{k}={serving[k]}" for k in sorted(serving) if k not in ("chat_template_kwargs",))
        if summary:
            lines.append(f"- serving: {summary}")
    if template:
        lines.append("- template: " + ", ".join(f"{k}={template[k]}" for k in sorted(template)))
    if reasoning.get("sent_efforts") or reasoning.get("reasoning_keys"):
        lines.append(f"- reasoning: efforts={reasoning.get('sent_efforts') or []}, "
                     f"keys={reasoning.get('reasoning_keys') or []}")
    if sampling.get("params") or sampling.get("server_defaults"):
        lines.append(f"- sampling: params={sampling.get('params') or {}}, "
                     f"server_defaults={sampling.get('server_defaults') or []}")
    return lines


def _portability_diff(diff: dict) -> list[str]:
    if not diff:
        return []
    lines = ["", "## Portability & fairness", ""]
    draft = diff.get("draft_plugin") or {}
    if draft.get("status") not in (None, "not_offered"):
        b = ", ".join(f"{e['format']}:{e['page_type']}:{(e['schema_hash'] or '')[:12]}" for e in draft.get("baseline") or ())
        c = ", ".join(f"{e['format']}:{e['page_type']}:{(e['schema_hash'] or '')[:12]}" for e in draft.get("candidate") or ())
        lines.append(f"- draft_plugin wire ({draft['status']}): baseline [{b or '-'}] vs candidate [{c or '-'}]")
        if draft.get("differing_cases"):
            lines.append(f"  - differing cases: {', '.join(draft['differing_cases'])}")
    for name in ("serving", "template", "reasoning", "sampling", "catalogue"):
        section = diff.get(name) or {}
        if section.get("status") == "different":
            for each in section.get("differences") or ():
                lines.append(f"- {name}.{each['field']}: baseline `{each['baseline']}` vs candidate `{each['candidate']}`")
    defaults = (diff.get("sampling") or {}).get("server_defaults") or ()
    if defaults:
        lines.append(f"- sampling left to server defaults: {', '.join(defaults)}")
    if len(lines) == 3:
        lines.append("No portability differences observed.")
    return lines


def _case(row: dict) -> str:
    return f" ({row['case']})" if row.get("case") else ""


def _ids(ids: list[str]) -> str:
    return ", ".join(ids) if ids else "-"


def _pass(passed: bool | None, hard: bool) -> str:
    result = "info" if passed is None else "pass" if passed else "FAIL"
    return f"{result} (hard)" if hard else result


def _num(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.2f}".rstrip("0").rstrip(".")
    return str(value)
