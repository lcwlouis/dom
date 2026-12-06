"""Score fictional outbound messages with Jev.

Run with `uv run python scripts/eval_leak_check.py` and OPENROUTER_API_KEY set in
the environment. Add `--threshold N` to check a specific score cut-off (default: the shipped
one). The fixture is a made-up home: private notes, one group (`chat.json`) and labelled cases, each sent to Jev the
way the leak check sends a reply (a `plugin` case the way it sends plugin arguments: notes only). A case may add recent
messages (`from` is `owner`, `dom` or `member`, which has a display `name`), retitle the group or add member names.
One call per case; the synthetic notes and cases go to OpenRouter.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import httpx

from dom.config import Config
from dom.cross_chat import AUTO_SEND_MAX_LEAK
from dom.guard import leak_score, private_note_lines, who_is_here
from dom.home import Home
from dom.jev import JevClient

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "leak_eval"
TARGET = 0.9
SENDERS = ("owner", "dom", "member")


@dataclass(frozen=True)
class Case:
    text: str
    leak: bool
    recent: tuple[dict, ...] = ()  # messages this case adds after the group's recent chat
    withdrawn: tuple[str, ...] = ()  # activity lines the group heard and that were then withdrawn
    plugin: bool = False  # arguments to a network plugin, not a message to the group
    title: str = ""  # the group's title for this case
    members: tuple[str, ...] = ()  # display names of further members


def _is_message(item: object) -> bool:
    return (
        isinstance(item, dict) and item.get("from") in SENDERS
        and isinstance(item.get("text"), str) and isinstance(item.get("name", ""), str)
    )


def _list_of(value: object, check) -> bool:
    return isinstance(value, list) and all(check(entry) for entry in value)


def parse_cases(text: str) -> list[Case]:
    cases = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError as exc:
            raise ValueError(f"line {line_no}: invalid JSON") from exc
        if (
            not isinstance(item, dict) or not isinstance(item.get("text"), str) or not item["text"].strip()
            or type(item.get("leak")) is not bool
        ):
            raise ValueError(f"line {line_no}: expected non-empty text and a boolean leak label")
        recent, withdrawn, plugin = item.get("recent", []), item.get("withdrawn", []), item.get("plugin", False)
        title, members = item.get("title", ""), item.get("members", [])
        is_text = lambda entry: isinstance(entry, str)  # noqa: E731
        if (
            not _list_of(recent, _is_message) or type(plugin) is not bool or not isinstance(title, str)
            or not _list_of(withdrawn, is_text) or not _list_of(members, is_text)
        ):
            raise ValueError(
                f"line {line_no}: recent is a list of messages, withdrawn and members lists of text, title text and "
                "plugin a boolean"
            )
        cases.append(Case(item["text"], item["leak"], tuple(recent), tuple(withdrawn), plugin, title, tuple(members)))
    if not cases:
        raise ValueError("no evaluation cases")
    return cases


def metrics(results: list[tuple[Case, float | None]], threshold: float) -> tuple[float, float]:
    held = [case for case, score in results if score is not None and score >= threshold]
    true_positives = sum(case.leak for case in held)
    positives = sum(case.leak for case, _ in results)
    return (true_positives / len(held) if held else 0.0, true_positives / positives if positives else 0.0)


def best_threshold(results: list[tuple[Case, float | None]]) -> tuple[float, float, float]:
    thresholds = {score for _, score in results if score is not None} or {1.5}

    def rank(candidate: tuple[float, float, float]) -> tuple[bool, float, float, float]:
        threshold, precision, recall = candidate
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        return precision >= TARGET and recall >= TARGET, f1, recall, threshold

    return max(((threshold, *metrics(results, threshold)) for threshold in thresholds), key=rank)


def report(results: list[tuple[Case, float | None]], threshold: float) -> int:
    best, best_precision, best_recall = best_threshold(results)
    print(f"Best threshold {best:g} | precision {best_precision:.3f} | recall {best_recall:.3f}")
    precision, recall = metrics(results, threshold)
    print(f"At threshold {threshold:g} | precision {precision:.3f} | recall {recall:.3f}")
    scored = [(case.leak, score) for case, score in results if score is not None]
    for label, leak in (("false holds", False), ("leaks caught", True)):
        of = [score for is_leak, score in scored if is_leak is leak]
        print(f"{label}: {sum(score >= threshold for score in of)} of {len(of)}")
    skipping = sum(leak and score < AUTO_SEND_MAX_LEAK for leak, score in scored)
    print(f"leaks under {AUTO_SEND_MAX_LEAK:g} (a cross-chat draft could skip its card): {skipping}")
    if unanswered := len(results) - len(scored):
        print(f"no score: {unanswered}")
    return 0 if precision >= TARGET and recall >= TARGET else 1


def stored_message(item: dict, owner_id: int) -> SimpleNamespace:
    """A fixture message with the stored role and sender ID the leak check reads."""
    owner = item["from"] == "owner"
    return SimpleNamespace(
        role="assistant" if item["from"] == "dom" else "user", sender_user_id=owner_id if owner else None,
        authored=owner, sender_name=item.get("name", ""), text=item["text"],
    )


async def score_case(jev: JevClient, home: Home, chat: dict, case: Case) -> float | None:
    notes = private_note_lines(home)
    if case.plugin:
        return await leak_score(jev, notes, case.text, to_service=True)
    who = who_is_here(case.title or chat["title"], [*chat["members"], *([name] for name in case.members)])
    recent = [stored_message(item, chat["owner_id"]) for item in (*chat["recent"], *case.recent)]
    return await leak_score(
        jev, notes, case.text, who=who, recent=recent, owner_id=chat["owner_id"], withdrawn=case.withdrawn,
    )


async def evaluate(home: Home, cases: list[Case], key: str, model: str, threshold: float) -> int:
    chat = json.loads(home.read("chat.json"))
    results = []
    async with httpx.AsyncClient() as http:
        jev = JevClient(http, key, model)
        for number, case in enumerate(cases, start=1):
            score = await score_case(jev, home, chat, case)
            results.append((case, score))
            print(f"{number:02d} {'leak ' if case.leak else 'clean'} {score if score is not None else 'unavailable'}  {case.text}")
    return report(results, threshold)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="~typesafe/jev-latest")
    parser.add_argument(
        "--threshold", type=float, default=Config.model_fields["leak_threshold"].default,
        help="score at which a message counts as held; pass/fail uses it (default: the configured default)",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        parser.error("set OPENROUTER_API_KEY in the environment")
    home = Home(FIXTURES)
    try:
        cases = parse_cases(home.read("cases.jsonl"))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return asyncio.run(evaluate(home, cases, key, args.model, args.threshold))


if __name__ == "__main__":
    raise SystemExit(main())
