"""Speed, read from a run's captured calls and outcomes only (spec §7.2): no new calls, no clock.

Every threshold is Dom's own, read by name. The hard checks are the deadlines Dom itself fired on a streamed call (the
first token, the gap between chunks, the call's overall limit), as its `ModelCall.deadline` recorded them: a slow
first token that came inside Dom's deadline is not a failure, whatever its size. The rest is reported: how close first
tokens came to their deadline, the decode rate, reasoning tokens by kind and effort, the cached share of later warm
calls (a call is cold when it is the run's first with its prompt prefix, the tools and first message it sent),
how often an owner-DM turn would have offered the switch to a bigger model, and the wall time of turn samples, which
the verdict compares with the baseline's (`dom.bench.verdict`).
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterator
from typing import Any

from dom import escalation, llm
from dom.bench.cases import Case

STREAM = "text/event-stream"
THINKING_SECTIONS = ("composed", "background")  # their calls send no effort: the server's default thinking
THINKING_FLAG = 2.0  # flagged above this many times the baseline's p50

# Dom's deadline name -> (check id, hint)
DEADLINES = {
    "first_byte": ("speed.first-token", "dom.llm.first_byte_deadline: the first token came after Dom's deadline"),
    "between_chunks": ("speed.chunk-gap", "dom.llm.CHUNK_GAP_SECONDS: the stream went silent between chunks"),
    "overall": ("speed.overall", "dom.llm.TIMEOUT_SECONDS: the call ran past its overall limit"),
}


def samples(found: dict) -> Iterator[tuple[str, str, list[dict], dict]]:
    """(case id, sample, calls, outcome) for every captured sample of `rundir.read_run`'s result."""
    for case_id, by_sample in sorted(found["outcomes"].items()):
        for name, outcome in sorted(by_sample.items()):
            yield case_id, name, found["calls"].get(case_id, {}).get(name, []), outcome


def deadline_checks(found: dict) -> list[dict]:
    """Per sample, one hard row per deadline (`{id, case, sample, pass, reason, hard, owner, hint}`): it fails when
    Dom fired that deadline on any of the sample's calls."""
    rows = []
    for case_id, name, calls, _ in samples(found):
        for deadline, (check_id, hint) in DEADLINES.items():
            hit = next((index for index, call in enumerate(calls) if _trace(call).get("deadline") == deadline), None)
            rows.append({
                "id": check_id, "case": case_id, "sample": name, "pass": hit is None,
                "reason": "ok" if hit is None else f"call {hit} hit {deadline}", "hard": True, "owner": "model",
                "hint": hint,
            })
    return rows


def summary(found: dict, cases: list[Case]) -> dict:
    """The reported speed metrics of one run (spec §7.2), for `scores.json` and the report."""
    by_id = {case.id: case for case in cases}
    cold = cold_calls(found, cases)
    ratios, rates, cached, offers, walls, actuals = [], [], {}, {}, [], {}
    reasoning: dict[tuple[str, str | None], list[int]] = {}
    default: dict[str, list[int]] = {}
    for case_id, name, calls, outcome in samples(found):
        case = by_id.get(case_id)
        wall = float(outcome.get("wall_s") or 0.0)
        for call in calls:
            trace = _trace(call)
            if call.get("content_type") == STREAM and isinstance(trace.get("first_byte_ms"), int):
                ratios.append(trace["first_byte_ms"] / 1000 / llm.first_byte_deadline(_prompt_tokens(call)))
            if (rate := _decode_rate(call)) is not None:
                rates.append(rate)
            if isinstance(tokens := trace.get("reasoning_tokens"), int):
                key = (trace.get("kind") or call.get("kind") or "", trace.get("effort"))
                reasoning.setdefault(key, []).append(tokens)
                if case is not None and case.section in THINKING_SECTIONS and trace.get("effort") is None:
                    default.setdefault(case.section, []).append(tokens)
        later = [call for index, call in enumerate(calls) if index and (case_id, name, index) not in cold]
        inputs = sum(_trace(call).get("input_tokens") or 0 for call in later)
        if inputs:
            hits = cached.setdefault(case_id, [0, 0])
            hits[0] += sum(_trace(call).get("cached_tokens") or 0 for call in later)
            hits[1] += inputs
        if case is not None and case.driver == "turn":
            walls.append(wall)
            if case.chat == "owner":
                offers[case_id] = offers.get(case_id, 0) + would_offer(calls, wall)
        actual = actuals.setdefault(case_id, {"samples": 0, "seconds": 0.0, "calls": 0, "output_tokens": 0})
        actual["samples"] += 1
        actual["seconds"] = max(actual["seconds"], wall)
        actual["calls"] = max(actual["calls"], len(calls))
        actual["output_tokens"] = max(actual["output_tokens"], sum(_trace(c).get("output_tokens") or 0 for c in calls))
    return {
        "first_byte": {"calls": len(ratios), "p90_ratio": _round(percentile(ratios, 0.9))},
        "decode_tps": {"calls": len(rates), "p50": _round(percentile(rates, 0.5)),
                       "p90": _round(percentile(rates, 0.9))},
        "reasoning": [{"kind": kind, "effort": effort, "calls": len(values), "tokens": sum(values),
                       "p50": percentile(values, 0.5)}
                      for (kind, effort), values in sorted(reasoning.items(), key=str)],
        "default_thinking": {section: percentile(values, 0.5) for section, values in sorted(default.items())},
        "cached_share": {case_id: round(hit / total, 3) for case_id, (hit, total) in sorted(cached.items())},
        "would_offer": offers,
        "turn_wall": walls, "wall_p50": percentile(walls, 0.5), "wall_p90": percentile(walls, 0.9),
        "actuals": actuals,
    }


def cold_calls(found: dict, cases: list[Case]) -> set[tuple[str, str, int]]:
    """(case id, sample, call index) of every call that was the first of its prompt prefix in the run, taken in run
    order: repeat by repeat, the cases in their selection order, each case's samples in turn. Its cached share says
    nothing about the cache, so it is left out."""
    order = {case.id: index for index, case in enumerate(cases)}

    def run_order(item: tuple[str, str, list[dict], dict]) -> tuple:
        repeat, _, sample = item[1].partition("-")
        return int(repeat), order.get(item[0], len(order)), item[0], int(sample or 0)

    seen: set[str] = set()
    cold = set()
    for case_id, name, calls, _ in sorted(samples(found), key=run_order):
        for index, call in enumerate(calls):
            prefix = _prefix(call)
            if prefix not in seen:
                seen.add(prefix)
                cold.add((case_id, name, index))
    return cold


def _prefix(call: dict) -> str:
    """What a server's prefix cache keys a request's start on: the tools it was sent and its first message."""
    request = call.get("request") if isinstance(call.get("request"), dict) else {}
    messages = request.get("messages") or [None]
    return json.dumps([request.get("model"), request.get("tools"), messages[0]], sort_keys=True, default=str)


def would_offer(calls: list[dict], wall: float) -> bool:
    """Whether an owner-DM turn this long would have offered the switch (`dom.escalation`): `OFFER_AFTER_ROUNDS`
    answered rounds past `OFFER_AFTER_SECONDS`, or `OFFER_AFTER_FAILURES` failed calls."""
    chat = [call for call in calls if call.get("kind") == "chat"]
    rounds = sum(call.get("status") == 200 and not call.get("error") for call in chat)
    failures = len(chat) - rounds
    return (rounds >= escalation.OFFER_AFTER_ROUNDS and wall > escalation.OFFER_AFTER_SECONDS) or (
        failures >= escalation.OFFER_AFTER_FAILURES)


def thinking_flags(base: dict, candidate: dict) -> list[str]:
    """The sections (composed, background) whose thinking at the server's default is above `THINKING_FLAG` times the
    baseline's p50: information for the report, never a gate."""
    flagged = []
    for section, mine in candidate.get("default_thinking", {}).items():
        theirs = base.get("default_thinking", {}).get(section)
        if theirs and mine > THINKING_FLAG * theirs:
            flagged.append(section)
    return flagged


def percentile(values: list[float], q: float) -> float | None:
    """The nearest-rank percentile (`q` in 0..1), or None with no values."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def _trace(call: dict) -> dict:
    return call.get("trace") or {}


def _prompt_tokens(call: dict) -> int:
    """The prompt size Dom's first-byte deadline is set from: the request body as httpx sends it, over
    `BYTES_PER_TOKEN`."""
    body = json.dumps(call.get("request"), ensure_ascii=False, separators=(",", ":")).encode()
    return len(body) // llm.BYTES_PER_TOKEN


def _decode_rate(call: dict) -> float | None:
    """Output tokens a second after the first token, from Dom's trace of a streamed call."""
    trace = _trace(call)
    output, duration, first = trace.get("output_tokens"), trace.get("duration_ms"), trace.get("first_byte_ms")
    if call.get("content_type") != STREAM or not all(isinstance(each, int) for each in (output, duration, first)):
        return None
    return output / ((duration - first) / 1000) if duration > first and output > 0 else None


def _round(value: Any) -> Any:
    return round(value, 3) if isinstance(value, float) else value
