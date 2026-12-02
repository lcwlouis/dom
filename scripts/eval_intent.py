"""Evaluate Dom's Jev intent classifier against synthetic owner-DM cases.

Run with `uv run python scripts/eval_intent.py` and OPENROUTER_API_KEY set in the
environment. Sends only synthetic cases to OpenRouter.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from dom.actions import REQUESTED_ACTIONS
from dom.intent import ASKED_MIN, DECLINED_MAX, QUESTIONS, p_asked, state
from dom.jev import JevClient, JevUnavailable
from dom.models import StoredMessage
from dom.store import UnreadText
from dom.usage import response_usage

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "intent_eval" / "cases.jsonl"
KINDS = tuple(action.kind for action in REQUESTED_ACTIONS)
TARGET_ACCURACY = 0.95
MAX_UNSURE_RATE = 0.15


@dataclass(frozen=True)
class Case:
    earlier: tuple[dict[str, Any], ...]
    new: tuple[dict[str, Any], ...]
    expect: dict[str, bool]
    reminders: int
    category: str = ""


class _CostTracker:
    def __init__(self) -> None:
        self.costs: list[float] = []

    async def record_response(self, response: httpx.Response | None, *args: Any, **kwargs: Any) -> None:
        if response is None:
            return
        try:
            payload = response.json()
        except ValueError:
            return
        cost = response_usage(payload).get("cost")
        if type(cost) in (int, float):
            self.costs.append(float(cost))


def parse_cases(text: str) -> list[Case]:
    cases: list[Case] = []
    for line_no, raw in enumerate(text.splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            item = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"line {line_no}: invalid JSON") from exc
        if not isinstance(item, dict):
            raise ValueError(f"line {line_no}: expected JSON object")
        earlier = item.get("earlier", [])
        new = item.get("new")
        expect_raw = item.get("expect")
        if not isinstance(earlier, list) or not isinstance(new, list) or not new or not isinstance(expect_raw, dict):
            raise ValueError(f"line {line_no}: expected earlier list, non-empty new list, and expect dict")
        expect: dict[str, bool] = {}
        for kind in KINDS:
            val = expect_raw.get(kind, False)
            if type(val) is not bool:
                raise ValueError(f"line {line_no}: expect.{kind} must be a boolean")
            expect[kind] = val
        reminders = expect_raw.get("reminders", 1 if expect["reminder"] else 0)
        if type(reminders) is not int or reminders not in (0, 1, 2):
            raise ValueError(f"line {line_no}: expect.reminders must be 0, 1, or 2")
        if expect["reminder"] and reminders == 0:
            raise ValueError(f"line {line_no}: expect.reminders must be > 0 when expect.reminder is true")
        category = item.get("category", "")
        if not isinstance(category, str):
            raise ValueError(f"line {line_no}: category must be a string")
        cases.append(Case(tuple(earlier), tuple(new), expect, reminders, category))
    if not cases:
        raise ValueError("no evaluation cases")
    return cases


def case_state(case: Case) -> str:
    """Build Jev state XML for a synthetic case via `dom.intent.state`."""
    window: list[StoredMessage] = []
    msg_id = 1
    for entry in case.earlier:
        sender = entry.get("from", "owner")
        role = "assistant" if sender == "dom" else "user"
        authored = not entry.get("forwarded", False) if role == "user" else True
        text = entry.get("text", "forwarded") if authored else (entry.get("text") or "forwarded")
        window.append(StoredMessage(
            chat_id="100",
            msg_id=msg_id,
            role=role,
            visibility_scope="chat:100",
            text=text,
            authored=authored,
            created_at="2026-12-01T10:00:00+00:00",
        ))
        msg_id += 1
    unread: list[UnreadText] = []
    for entry in case.new:
        authored = bool(entry.get("authored", True))
        text = entry.get("text", "forwarded")
        unread.append(UnreadText(text=text, authored=authored, msg_id=msg_id))
        msg_id += 1
    return state(unread, window)


def score_answers(case: Case, answers: dict[str, dict | None] | None) -> dict[str, tuple[str, bool]]:
    """Per-kind evaluation: returns `{kind: (status, correct)}` where status is `yes`/`no`/`unsure`."""
    out: dict[str, tuple[str, bool]] = {}
    for kind in KINDS:
        answer = answers.get(kind) if isinstance(answers, dict) else None
        prob = p_asked(answer, QUESTIONS[kind]["criteria"])
        if prob is not None and prob >= ASKED_MIN:
            pred = True
            correct = pred is case.expect[kind]
            if correct and kind == "reminder":
                count = 2 if isinstance(answer, dict) and answer.get("choice") == "several" else 1
                correct = count == case.reminders
            out[kind] = ("yes", correct)
        elif prob is not None and prob <= DECLINED_MAX:
            out[kind] = ("no", False is case.expect[kind])
        else:
            out[kind] = ("unsure", False)
    return out


def report(results: list[tuple[Case, dict[str, tuple[str, bool]]]], costs: list[float]) -> int:
    total_preds = len(results) * len(KINDS)
    confident = 0
    correct = 0
    unsure_by_kind = dict.fromkeys(KINDS, 0)
    wrong_by_kind = dict.fromkeys(KINDS, 0)
    for _, scored in results:
        for kind, (status, ok) in scored.items():
            if status == "unsure":
                unsure_by_kind[kind] += 1
            else:
                confident += 1
                if ok:
                    correct += 1
                else:
                    wrong_by_kind[kind] += 1
    unsure_total = sum(unsure_by_kind.values())
    accuracy = correct / confident if confident else 0.0
    unsure_rate = unsure_total / total_preds if total_preds else 1.0
    print(f"\nCases: {len(results)} | Confident accuracy: {correct}/{confident} ({accuracy:.1%}) | Unsure: {unsure_total}/{total_preds} ({unsure_rate:.1%})")
    per_kind = ", ".join(
        f"{k}: unsure {unsure_by_kind[k]}/{len(results)} wrong {wrong_by_kind[k]}"
        for k in KINDS
    )
    print(f"Per kind: {per_kind}")
    if costs:
        print(f"Cost: avg ${sum(costs) / len(costs):.6f}/call | total ${sum(costs):.6f} ({len(costs)} calls)")
    else:
        print("Cost: unavailable")
    return 0 if confident > 0 and accuracy >= TARGET_ACCURACY and unsure_rate < MAX_UNSURE_RATE else 1


async def evaluate(cases: list[Case], key: str, model: str, *, base_url: str | None = None, http: httpx.AsyncClient | None = None) -> int:
    tracker = _CostTracker()
    results: list[tuple[Case, dict[str, tuple[str, bool]]]] = []

    async def _run(client: httpx.AsyncClient) -> int:
        kwargs: dict[str, Any] = {"usage": tracker}
        if base_url is not None:
            kwargs["base_url"] = base_url
        jev = JevClient(client, key, model, **kwargs)
        for index, case in enumerate(cases, start=1):
            try:
                answers = await jev.decide(case_state(case), QUESTIONS)
            except JevUnavailable:
                answers = None
            scored = score_answers(case, answers)
            results.append((case, scored))
            issues = [f"{k}={st}" for k, (st, ok) in scored.items() if st == "unsure" or not ok]
            tag = case.category or f"case-{index:02d}"
            status = "ok" if not issues else ", ".join(issues)
            preview = " | ".join(entry.get("text", "<forwarded>") if entry.get("authored", True) else "<forwarded>" for entry in case.new)
            print(f"{index:02d} [{tag}] {status}  {preview[:70]}")
        return report(results, tracker.costs)

    if http is not None:
        return await _run(http)
    async with httpx.AsyncClient() as owned_http:
        return await _run(owned_http)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="~typesafe/jev-latest")
    parser.add_argument("--cases", type=Path, default=FIXTURES, help="Path to JSONL evaluation cases.")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        parser.error("set OPENROUTER_API_KEY in the environment")
    try:
        cases = parse_cases(args.cases.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return asyncio.run(evaluate(cases, key, args.model))


if __name__ == "__main__":
    raise SystemExit(main())
