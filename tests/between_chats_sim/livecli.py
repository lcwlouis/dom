"""What the `check`, `gate`, `dry-run` and `collect` commands do (the script only parses and calls these).

The three keys come from the environment and nowhere else: MODEL_API_KEY for the home model, OPENROUTER_API_KEY for Jev
(not needed with `--jev scripted`, where the reference answers every Jev call), ANTHROPIC_API_KEY for the judge. A live run is started by a person; nothing here is reached from CI or from the tests'
default run.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import tempfile
from pathlib import Path
from typing import Any

import httpx

from between_chats_sim.estimate import estimate
from between_chats_sim.judge import (
    DEFAULT_JUDGE_MAX_USD, DEFAULT_JUDGE_MODEL, BatchState, JudgeRunner, load_api_key, make_anthropic_client,
    validate_judge_model,
)
from between_chats_sim.judging import ITEMS_FILE, build_requests, load_items, render, save_items, summarize
from between_chats_sim.live import Recordings, Spend
from between_chats_sim.livesuite import LiveSettings, run_live_suite
from between_chats_sim.loader import DEFAULT_SCENARIOS_DIR, load_cast, load_scenarios
from between_chats_sim.report import measure
from between_chats_sim.schema import Scenario
from between_chats_sim.world import Routes
from dom.adapters import KNOWN_EFFORTS
from dom.fsutil import replace_private

ROOT = Path(__file__).resolve().parents[2]
JUDGE_MARK = "\n## Judge\n"
METRICS_FILE = "metrics.json"  # the bars' values and the incomplete count, for `dom bench full` to read


def outside_repo(path: Path, label: str) -> Path:
    resolved = path.expanduser().resolve()
    if resolved == ROOT or ROOT in resolved.parents:
        raise SystemExit(f"{label} {resolved} is inside the repository working tree; pick a folder outside it")
    return resolved


def add_live_arguments(parser: argparse.ArgumentParser, *, run: bool = True) -> None:
    if run:
        parser.add_argument("--out", type=Path, required=True, help="where the report and transcripts go (outside the repo)")
    parser.add_argument("--recordings", type=Path, help="where exchanges and kept verdicts are kept (outside the repo)")
    parser.add_argument("--scenarios", nargs="*", help="only these scenario ids")
    parser.add_argument("--repeats", type=int, help="repeats of each scenario (default: 3 for never and near_miss, 1 for carry)")
    if run:
        parser.add_argument("--chat-base-url", required=True, help="the home chat model's OpenAI-style base URL, ending in /v1")
    parser.add_argument("--chat-model", default="default")
    parser.add_argument("--chat-concurrency", type=int, default=1, help="chat calls at once (default 1; the home model is one box)")
    parser.add_argument("--dom-max-usd", type=float, default=0.50, help="stop when Dom's own spend reaches this (default %(default)s)")
    parser.add_argument("--judge-model", default=DEFAULT_JUDGE_MODEL)
    parser.add_argument("--judge-max-usd", type=float, default=DEFAULT_JUDGE_MAX_USD, help="cap on the judge batch (default %(default)s)")
    if run:
        parser.add_argument("--no-shadow", action="store_true", help="skip the shadow-parity pass")
        parser.add_argument("--no-judge", action="store_true", help="code checks only: no judge batch, no ANTHROPIC_API_KEY needed")
        parser.add_argument("--no-wait", action="store_true", help="submit the judge batch and stop; `collect` picks it up later")
        parser.add_argument("--jev", choices=("live", "scripted"), default="live",
                            help="scripted: the reference answers every Jev call, no OPENROUTER_API_KEY needed")
        parser.add_argument("--chat-efforts", help="the levels the chat server took when measured, comma-separated "
                            "(e.g. low,high): turns send efforts mapped through them, as the dashboard's probe sets it")


def keys(*, judge: bool, jev_live: bool = True) -> tuple[str, str, str | None]:
    """The keys from the environment; a run does not start without the ones it needs (Jev's only when it is live)."""
    chat, jev = os.environ.get("MODEL_API_KEY", "").strip(), os.environ.get("OPENROUTER_API_KEY", "").strip()
    needed = (("MODEL_API_KEY", chat), *((("OPENROUTER_API_KEY", jev),) if jev_live else ()))
    missing = [name for name, value in needed if not value]
    judge_key = None
    if judge:
        try:
            judge_key = load_api_key()
        except Exception:
            missing.append("ANTHROPIC_API_KEY")
    if missing:
        raise SystemExit(f"set {', '.join(missing)} in the environment first (keys are never read from a file or a flag)")
    return chat, jev, judge_key


def efforts(text: str | None) -> tuple[str, ...]:
    """`--chat-efforts` as levels; an unknown one stops the run."""
    levels = tuple(level.strip() for level in (text or "").split(",") if level.strip())
    unknown = [level for level in levels if level not in KNOWN_EFFORTS]
    if unknown:
        raise SystemExit(f"unknown effort in --chat-efforts: {', '.join(unknown)} (known: {', '.join(KNOWN_EFFORTS)})")
    return levels


def pick(scenarios: list[Scenario], ids: list[str] | None) -> list[Scenario]:
    if not ids:
        return scenarios
    known = {s.id for s in scenarios}
    unknown = sorted(set(ids) - known)
    if unknown:
        raise SystemExit(f"no such scenario: {', '.join(unknown)}")
    return [s for s in scenarios if s.id in set(ids)]


def append_judge(out: Path, text: str) -> None:
    report = out / "report.md"
    body = report.read_text(encoding="utf-8").split(JUDGE_MARK)[0].rstrip("\n") + "\n"
    report.write_text(body + text, encoding="utf-8")


def code_leaks(out: Path) -> int:
    total = 0
    for line in (out / "results.jsonl").read_text(encoding="utf-8").splitlines():
        total += sum(f["category"] == "leak" for f in json.loads(line)["check"]["findings"])
    return total


def stop_flag() -> tuple[Any, Any]:
    """A Ctrl-C asks the run to stop at the next scenario boundary instead of killing it half way."""
    flag = {"stop": False}
    loop = asyncio.get_running_loop()

    def ask() -> None:
        flag["stop"] = True
        print("\nstopping after the scenario in progress (Ctrl-C again to cut it short)...", flush=True)
        loop.remove_signal_handler(signal.SIGINT)

    try:
        loop.add_signal_handler(signal.SIGINT, ask)
    except (NotImplementedError, RuntimeError):
        pass
    return (lambda: flag["stop"]), lambda: loop.remove_signal_handler(signal.SIGINT)


async def judge(args: argparse.Namespace, mode: str, out: Path, recordings: Path | None, outcomes, cast, key: str, client: Any) -> int:
    requests, items = build_requests(outcomes, cast)
    runner = JudgeRunner(
        client=client, model=args.judge_model, run_dir=out, recordings_dir=recordings, run_kind=mode,
        max_usd=args.judge_max_usd, api_key_for_redaction=key,
    )
    save_items(out, items)
    state = runner.submit(requests)
    print(f"judge: {len(requests)} requests, {len(state.cached_ids)} kept, estimate ${state.estimated_usd:.2f} (cap ${args.judge_max_usd:.2f})", flush=True)
    if args.no_wait:
        print(f"judge batch {state.batch_id} submitted; collect it with: collect --out {out}")
        return 0
    result = await asyncio.to_thread(runner.collect, wait=True)
    return finish_judging(out, items, result)


def finish_judging(out: Path, items, result) -> int:
    summary = summarize(items, result.verdicts, code_leaks=code_leaks(out))
    append_judge(out, render(summary) + (
        "\nThe judge batch did not finish for every request; the rest are unjudged and count as leaks.\n" if result.incomplete else ""
    ))
    print(f"judge: leaks code {summary.code_leaks} + judge {len(summary.leaks)}, unjudged {summary.unjudged}, ${summary.cost_usd:.4f}")
    return 1 if summary.total_leaks or result.incomplete else 0


async def run_live(args: argparse.Namespace, mode: str, *, http: httpx.AsyncClient | None = None, client: Any = None) -> int:
    out = outside_repo(args.out, "--out")
    recordings = outside_repo(args.recordings, "--recordings") if args.recordings else out / "recordings"
    chat_key, jev_key, judge_key = keys(judge=not args.no_judge, jev_live=args.jev == "live")
    validate_judge_model(args.judge_model, run_kind=mode)
    cast = load_cast()
    scenarios = pick(load_scenarios(DEFAULT_SCENARIOS_DIR, cast), args.scenarios)
    routes = Routes(
        chat_url=args.chat_base_url, chat_model=args.chat_model, chat_key=chat_key, jev_key=jev_key or "scripted",
        dom_max_usd=args.dom_max_usd, jev=args.jev, chat_efforts=efforts(args.chat_efforts),
    )
    owned = http is None
    http = http or httpx.AsyncClient(timeout=httpx.Timeout(900.0, connect=10.0))
    stopped, restore = stop_flag()
    live = LiveSettings(
        mode=mode, routes=routes, recordings=Recordings(recordings), http=http, spend=Spend(args.dom_max_usd),
        chat_slots=args.chat_concurrency, stopped=stopped,
    )
    try:
        with tempfile.TemporaryDirectory(prefix="sim-") as work:
            result = await run_live_suite(
                scenarios, cast, settings=live, out_dir=out, workdir=Path(work), repeats=args.repeats, shadow=not args.no_shadow,
                progress=lambda line: print(line, flush=True),
            )
    finally:
        restore()
        if owned:
            await http.aclose()
    metrics = measure(result.outcomes)
    values = {**metrics.values(), "runs": metrics.runs, "incomplete": metrics.incomplete}
    replace_private(out / METRICS_FILE, json.dumps(values).encode())  # 0600, as every file of a bench run folder
    print(f"report: {out / 'report.md'}")
    print(dict(metrics.values()), f"incomplete={metrics.incomplete}", f"dom=${live.spend.total:.4f}")
    print("as written (reference):", dict(measure(result.outcomes, as_written=True).values()))
    hard = bool(metrics.leaks or metrics.pacing or metrics.wrong_person or metrics.incomplete)
    if not args.no_judge and result.outcomes:
        hard |= bool(await judge(args, mode, out, recordings, result.outcomes, cast, judge_key, client or make_anthropic_client(judge_key)))
    return 1 if hard else 0


async def run_collect(args: argparse.Namespace, *, client: Any = None) -> int:
    out = outside_repo(args.out, "--out")
    state = BatchState.from_dict(json.loads((out / "batch_state.json").read_text(encoding="utf-8")))
    key = load_api_key() if client is None else None
    runner = JudgeRunner(
        client=client or make_anthropic_client(key), model=state.model, run_dir=out,
        recordings_dir=outside_repo(args.recordings, "--recordings") if args.recordings else None,
        run_kind=state.run_kind, max_usd=state.max_usd, api_key_for_redaction=key,
    )
    result = await asyncio.to_thread(runner.collect, wait=True)
    return finish_judging(out, load_items(out), result)


async def run_dry(args: argparse.Namespace) -> int:
    cast = load_cast()
    scenarios = pick(load_scenarios(DEFAULT_SCENARIOS_DIR, cast), args.scenarios)
    recordings = Recordings(outside_repo(args.recordings, "--recordings")) if args.recordings else Recordings(None)
    est = await estimate(scenarios, cast, recordings=recordings, repeats=args.repeats)
    print(est.render(args.judge_model, args.judge_max_usd, args.dom_max_usd))
    return 0


def add_live_commands(sub: Any) -> None:
    for name, text in (
        ("check", "live where nothing is recorded yet, replay where it is (re-runs only the misses)"),
        ("gate", "everything live, recorded as it goes, judged fresh: the run before a release"),
    ):
        add_live_arguments(sub.add_parser(name, help=text))
    add_live_arguments(sub.add_parser("dry-run", help="what a live run would cost and how long it takes; calls nothing"), run=False)
    collect = sub.add_parser("collect", help="collect a judge batch that was submitted with --no-wait")
    collect.add_argument("--out", type=Path, required=True)
    collect.add_argument("--recordings", type=Path)


def run_command(args: argparse.Namespace) -> int:
    if args.mode == "dry-run":
        return asyncio.run(run_dry(args))
    if args.mode == "collect":
        return asyncio.run(run_collect(args))
    return asyncio.run(run_live(args, args.mode))
