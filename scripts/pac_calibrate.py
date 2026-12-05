"""Measure PAC's pinned Jev on labelled synthetic data, with no Dom runtime or fallback.

Capture: uv run python scripts/pac_calibrate.py --env-file PATH --output PATH
Compare: uv run python scripts/pac_calibrate.py --score PATH
Canary:  uv run python scripts/pac_calibrate.py --env-file PATH --canary-runs 3

Labels are fixed before capture. A null label means the classifier should abstain.
Precision is correct accepted choices over accepted choices. Recall is correct
accepted choices over cases with a gold choice. Abstain rate uses all cases.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from collections import Counter
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import httpx

from dom.active_context import canary, picker, reading
from dom.config import PAC_DEFAULT_JEV, _read_dotenv
from dom.jev import JevClient, JevUnavailable
from dom.usage import response_usage

LABELS = Path(__file__).with_name("pac_calibration.json")
NOW = datetime.fromisoformat("2026-11-28T19:00:00+08:00")
CHATS = [(1, "Hiking Club"), (2, "Flatmates")]
# Conservative reservation for each in-flight request and estimate when cost is absent.
CALL_ESTIMATE = Decimal("0.00012")
BUDGET = Decimal("0.05")


class Spend:
    def __init__(self) -> None:
        self.calls = 0
        self.reported = Decimal(0)
        self.estimated_calls = 0
        self.pending = 0

    @property
    def total(self) -> Decimal:
        return self.reported + CALL_ESTIMATE * self.estimated_calls

    async def request(self, request: httpx.Request) -> None:
        if self.total + CALL_ESTIMATE * (self.pending + 1) > BUDGET:
            raise RuntimeError("Jev spend limit reached")
        self.calls += 1
        self.pending += 1

    async def response(self, response: httpx.Response) -> None:
        await response.aread()
        try:
            cost = response_usage(response.json()).get("cost")
        except ValueError:
            cost = None
        if type(cost) in (int, float) and cost >= 0:
            self.reported += Decimal(str(cost))
        else:
            self.estimated_calls += 1
        self.pending -= 1

    def summary(self) -> dict:
        return {"calls": self.calls, "reported_usd": str(self.reported),
                "estimated_calls": self.estimated_calls + self.pending,
                "estimated_total_usd": str(self.total + CALL_ESTIMATE * self.pending)}


class Probe:
    def __init__(self, client: JevClient) -> None:
        self.client = client

    async def _decide(self, state: str, questions: dict) -> dict | None:
        try:
            return await self.client.decide(state, questions)
        except JevUnavailable:
            return None


def observations(case: dict, answers: dict) -> list[dict]:
    rows = []
    for question, expected in case["expect"].items():
        answer = answers.get(question) or {}
        top = picker.choice(answer)
        probabilities = answer.get("probabilities") or {}
        runner_up = max(((key, p) for key, p in probabilities.items() if key != top),
                        key=lambda item: item[1], default=(None, None))
        rows.append({"id": case["id"], "question": question, "expected": expected, "split": case["split"],
                     "choice": top, "confidence": answer.get("confidence"), "top_probability": probabilities.get(top),
                     "runner_up": runner_up[0], "runner_up_probability": runner_up[1]})
    return rows


async def capture(probe: Probe) -> list[dict]:
    cases = json.loads(LABELS.read_text(encoding="utf-8"))["cases"]
    canary_probe = canary.Canary(probe)
    limit = asyncio.Semaphore(3)

    async def ask(case: dict) -> list[dict]:
        async with limit:
            if case["kind"] == "read":
                text = case["text"]
                times = reading.time_candidates(text, NOW, NOW.tzinfo)
                chats = reading.chat_candidates(text, CHATS)
                state = reading.PacInput([reading.OwnerText(1, text, "")], times=times, chats=chats,
                                         local_time=NOW.strftime("%a %Y-%m-%d %H:%M")).state()
                questions = reading.read_questions(canary.fixture_families(), len(times), len(chats))
                answers = await probe._decide(state, questions)
            else:
                answers = await canary_probe.ask(case)
        return observations(case, answers or {})

    return [row for rows in await asyncio.gather(*(ask(case) for case in cases)) for row in rows]


def write_capture(path: Path, rows: list[dict], spend: Spend) -> None:
    # Round the public snapshot to microdollars; stdout retains the provider-reported precision.
    summary = spend.summary()
    for field in ("reported_usd", "estimated_total_usd"):
        summary[field] = f"{Decimal(summary[field]):.6f}"
    entries = ",\n".join("    " + json.dumps(row) for row in rows)
    path.write_text(
        f'{{\n  "model": {json.dumps(PAC_DEFAULT_JEV)},\n  "spend": {json.dumps(summary)},'
        f'\n  "answers": [\n{entries}\n  ]\n}}\n',
        encoding="utf-8",
    )


def score(rows: list[dict]) -> None:
    for group in ("all", *sorted({row["split"] for row in rows})):
        selected = [row for row in rows if group == "all" or row["split"] == group]
        print(f"{group} ({len(selected)} labelled answers)")
        for rule in ("old", "new"):
            counts = Counter()
            for row in selected:
                question, top = row["question"], row["choice"]
                answer = {"choice": top, "confidence": row["confidence"],
                          "probabilities": {top: row["top_probability"],
                                            row["runner_up"]: row["runner_up_probability"]}}
                # The live no_change branch and reply screen already used a separate 0.5 floor.
                floor = 0.5 if question == "beyond" or (question == "family" and top == "no_change") else 0.8
                accepted = top is not None and (picker.confident(answer, floor=floor) if rule == "old" else
                                                picker.accepts(question, answer))
                expected = row["expected"]
                counts["gold"] += expected is not None
                counts["accepted"] += accepted
                counts["correct"] += accepted and top == expected
            precision = counts["correct"] / counts["accepted"] if counts["accepted"] else 0
            recall = counts["correct"] / counts["gold"] if counts["gold"] else 0
            abstain = 1 - counts["accepted"] / len(selected)
            print(f"  {rule}  precision {precision:.1%} ({counts['correct']}/{counts['accepted']})"
                  f"  recall {recall:.1%} ({counts['correct']}/{counts['gold']})  abstain {abstain:.1%}"
                  f" ({len(selected) - counts['accepted']}/{len(selected)})")


async def run(args: argparse.Namespace, key: str) -> int:
    spend = Spend()
    hooks = {"request": [spend.request], "response": [spend.response]}
    async with httpx.AsyncClient(event_hooks=hooks) as http:
        probe = Probe(JevClient(http, key, PAC_DEFAULT_JEV))
        if args.output:
            if args.output.exists():
                raise SystemExit(f"Output already exists: {args.output}")
            rows = await capture(probe)
            write_capture(args.output, rows, spend)
            # A question with one offered choice (for example, no possible until time) has no runner-up.
            missing = [row["id"] for row in rows if row["choice"] is None or row["top_probability"] is None]
            print(f"{len(rows)} labelled answers, incomplete: {missing or 'none'}")
        else:
            checker = canary.Canary(probe)
            cases = canary.load_cases()
            passed = True
            for index in range(1, args.canary_runs + 1):
                before = spend.calls
                missed, reached = await checker.check(cases)
                clean = reached and not missed
                print(f"Run {index}: {len(cases) - len(missed)}/{len(cases)}, "
                      f"{'PASS' if clean else 'FAIL'}, {spend.calls - before} calls"
                      f"{f', missed {missed}' if missed else ''}", flush=True)
                passed &= clean
    print(json.dumps(spend.summary()))
    return int(bool(missing) if args.output else not passed)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path)
    mode.add_argument("--score", type=Path)
    mode.add_argument("--canary-runs", type=int, choices=range(1, 4))
    parser.add_argument("--env-file", type=Path)
    args = parser.parse_args()
    if args.score:
        score(json.loads(args.score.read_text(encoding="utf-8"))["answers"])
        return 0
    env = _read_dotenv(args.env_file) if args.env_file else os.environ
    key = env.get("OPENROUTER_API_KEY")
    if not key:
        parser.error("set OPENROUTER_API_KEY or provide an --env-file containing it")
    return asyncio.run(run(args, key))


if __name__ == "__main__":
    raise SystemExit(main())
