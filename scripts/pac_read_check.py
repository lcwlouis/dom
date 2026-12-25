"""The full-size read-call check (PAC spec §14.4, N-7), run before shadow mode against the live pinned Jev.

All 14 read questions are asked in one call over the fixture list at its maximum size (12 families, one with 12
specifics), for every canary read case; then each question alone on the same messages. It reports the p95 latency of
the full call and each question's accuracy both ways. Targets: p95 <= 3 s, and each question within 2 points of
asking it alone. If either misses, the read should split into two calls and be measured again.

    uv run python scripts/pac_read_check.py HOME [--runs 3]

It reads the triage key from HOME's config and .env, makes paid calls (about $0.00002 each) and prints counts only.
"""

from __future__ import annotations

import argparse
import asyncio
import statistics
import sys
from pathlib import Path
from time import monotonic

import httpx

from dom.active_context import canary, picker, reading
from dom.config import load_config
from dom.jev import JevClient


def _score(case: dict, answers: dict | None, key: str) -> bool | None:
    expect = (case.get("expect") or {}).get(key)
    avoid = (case.get("expect_not") or {}).get(key)
    top = (case.get("expect_top") or {}).get(key)
    if expect is None and avoid is None and top is None:
        return None
    if answers is None:
        return False
    if top is not None:
        return picker.choice(answers.get(key)) == top
    if expect is not None:
        return picker.accepts(key, answers.get(key), expect)
    return not picker.accepts(key, answers.get(key), avoid)


async def main(home: Path, runs: int) -> int:
    config = load_config(home)
    endpoints = config.providers("triage")
    if not endpoints or not endpoints[0].api_key_env or not config.secret(endpoints[0].api_key_env):
        print("No triage key: nothing to check.")
        return 2
    endpoint = endpoints[0]
    async with httpx.AsyncClient() as http:
        client = JevClient(http, config.secret(endpoint.api_key_env), config.active_context.jev_model, endpoint.base_url)
        questions = reading.read_questions(canary.fixture_families(), 0, 0)
        cases = [case for case in canary.load_cases() if case["kind"] == "read"]
        latencies: list[float] = []
        together: dict[str, list[bool]] = {}
        alone: dict[str, list[bool]] = {}
        full_errors = 0
        alone_errors = 0
        for _ in range(runs):
            for case in cases:
                state = reading.PacInput(texts=[reading.OwnerText(1, case["text"], "")], local_time="Sat 19:00").state()
                started = monotonic()
                try:
                    answers = await client.decide(state, questions)
                except Exception:
                    answers = None
                    full_errors += 1
                else:
                    latencies.append(monotonic() - started)
                for key in questions:
                    if (ok := _score(case, answers, key)) is not None:
                        together.setdefault(key, []).append(ok)
                        try:
                            single = await client.decide(state, {key: questions[key]})
                        except Exception:
                            single = None
                            alone_errors += 1
                        alone.setdefault(key, []).append(bool(_score(case, single, key)))
    p95 = statistics.quantiles(latencies, n=20)[-1] if len(latencies) >= 2 else (latencies or [0])[0]
    print(f"full read call: {len(latencies)} calls, p95 {p95:.2f} s (target <= 3 s)")
    print(f"errors: {full_errors} full, {alone_errors} alone")
    worst = 0.0
    for key in sorted(together):
        a = 100 * sum(together[key]) / len(together[key])
        b = 100 * sum(alone[key]) / len(alone[key])
        worst = max(worst, b - a)
        print(f"  {key:18} together {a:5.1f}%  alone {b:5.1f}%  ({len(together[key])} answers)")
    total_answers = sum(len(values) for values in together.values())
    if full_errors or alone_errors or not latencies or total_answers == 0:
        print(f"FAIL: {full_errors} full and {alone_errors} alone call error(s), {total_answers} scored answers")
        return 1
    ok = p95 <= 3.0 and worst <= 2.0
    print("PASS" if ok else "MISS: split the read into two calls and measure again")
    return 0 if ok else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("home", type=Path)
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.home, args.runs)))
