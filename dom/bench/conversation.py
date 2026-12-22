"""Diagnostics for conversation samples. These observations never change a check or a release gate."""

from __future__ import annotations

from dom import turn_log
from dom.bench.checks.core import Sample
from dom.bench.provenance import recorded_answer
from dom.bench.speed import percentile

EFFECTS = {"reminder_due", "reminders_count", "proposal_created", "private_draft", "build_contract"}


def observe(sample: Sample, checks: list[dict]) -> dict:
    """Read the actual request and first response independently of subsequent repairs and effect checks."""
    calls, steps = sample.calls, sample.outcome.steps
    writers = [i for i, call in enumerate(calls) if call.get("kind") in turn_log.MODEL_KINDS]
    expected = {c.args["name"] for c in sample.case.checks
                if (c.kind == "tool_called" and c.args.get("count") != 0)
                or (c.kind == "tool_args" and not c.args.get("when_called"))}
    offered = requested = readable = None
    if writers:
        first = calls[writers[0]]
        if expected and isinstance(first.get("request"), dict):
            offered = any((t.get("function") or {}).get("name") in expected
                          for t in first["request"].get("tools") or ())
        if expected and first.get("response") is not None:
            tools = first["response"].get("tool_calls") or ()
            requested = bool(tools) and (tools[0].get("function") or {}).get("name") in expected
        for i in writers:
            if calls[i].get("response") is not None and not calls[i]["response"].get("tool_calls"):
                readable = recorded_answer(calls, steps, i) is not None
                break
    effects = {c.id for c in sample.case.checks if c.kind in EFFECTS}
    extra = sample.outcome.extra
    return {
        "offered": offered, "requested": requested, "readable": readable,
        "repair": extra.get("repair_requested"),
        "sent": extra.get("sent_to_chat"),
        "effects": all(c["pass"] for c in checks if c["id"] in effects) if effects else None,
        "useful_ms": extra.get("first_useful_response_ms"),
    }


def _samples(scores: dict) -> dict:
    return {(case_id, row["sample"]): row["conversation"]
            for case_id, case in scores["cases"].items() for repeat in case.get("repeats", ())
            for row in repeat["samples"] if "conversation" in row}


def _summary(rows: list[dict], *, timed: list[dict] | None = None) -> dict:
    result = {"samples": len(rows)}
    for key in ("offered", "requested", "readable", "repair", "sent", "effects"):
        values = [row[key] for row in rows if row[key] is not None]
        result[key] = (sum(values), len(values))
    times = [row["useful_ms"] for row in (rows if timed is None else timed) if row["useful_ms"] is not None]
    result["useful_ms"] = (percentile(times, 0.5), percentile(times, 0.9), len(times))
    return result


def summary(scores: dict) -> dict:
    rows = _samples(scores)
    return {section: _summary([row for (case, _), row in rows.items()
                               if scores["cases"][case]["section"] == section])
            for section in sorted({scores["cases"][case]["section"] for case, _ in rows})}


def paired(base: dict, candidate: dict) -> dict:
    """A soft miss may add a rerun on one side. Compare only identical case, repeat and sample numbers."""
    left, right = _samples(base), _samples(candidate)
    shared = sorted(left.keys() & right.keys())
    if not shared:
        return {}
    # If one model stays silent, its missing response must not make it look faster on that prompt.
    timed = [key for key in shared if left[key]["useful_ms"] is not None and right[key]["useful_ms"] is not None]
    return {label: _summary([side[key] for key in shared], timed=[side[key] for key in timed])
            for label, side in (("baseline", left), ("candidate", right))}
