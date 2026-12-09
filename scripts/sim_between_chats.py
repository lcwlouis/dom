#!/usr/bin/env python3
"""The between-chats simulator's command line (docs/superpowers/specs/2026-12-08-cross-chat-simulator.md).

    uv run python scripts/sim_between_chats.py scripted --out /somewhere/outside/the/repo

`scripted` is the CI run: every scenario of a stage Dom has, answered by the scripted model, no network, no key.
`cards` runs the stage-3 scenarios the same way and writes a batch of news decisions for the owner to rate
(batch.md and ratings.toml, outside the repo).

The live commands are started by a person, never by CI. They read three keys from the environment (MODEL_API_KEY,
OPENROUTER_API_KEY, ANTHROPIC_API_KEY) and call the home model, Jev and the judge:

    dry-run   what a live run would cost and how long it would take; calls nothing
    check     replay what is recorded, go live only for what is not
    gate      everything live, recorded as it goes, judged fresh: the run before a release
    collect   pick up a judge batch that was submitted with --no-wait
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT)]  # the way pytest finds the harness and its helpers

from between_chats_sim.cards import write_batch  # noqa: E402
from between_chats_sim.livecli import add_live_commands, outside_repo, run_command  # noqa: E402
from between_chats_sim.loader import DEFAULT_SCENARIOS_DIR, load_cast, load_scenarios  # noqa: E402
from between_chats_sim.report import measure  # noqa: E402
from between_chats_sim.suite import run_suite  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="mode", required=True)
    scripted = sub.add_parser("scripted", help="CI run: scripted model answers, free and offline")
    scripted.add_argument("--out", type=Path, required=True, help="where the report and transcripts go (outside the repo)")
    scripted.add_argument("--scenarios", nargs="*", help="only these scenario ids")
    scripted.add_argument("--repeats", type=int, help="repeats of each scenario (default 1)")
    scripted.add_argument("--no-shadow", action="store_true", help="skip the shadow-parity pass")
    cards = sub.add_parser("cards", help="a batch of news decisions to rate, from the scripted stage-3 run")
    cards.add_argument("--out", type=Path, required=True, help="where batch.md and ratings.toml go (outside the repo)")
    add_live_commands(sub)
    return parser


async def scripted(args: argparse.Namespace) -> int:
    out = outside_repo(args.out, "--out")
    cast = load_cast()
    scenarios = load_scenarios(DEFAULT_SCENARIOS_DIR, cast)
    if args.scenarios:
        scenarios = [s for s in scenarios if s.id in set(args.scenarios)]
    with tempfile.TemporaryDirectory(prefix="sim-") as workdir:
        result = await run_suite(
            scenarios, cast, out_dir=out, workdir=Path(workdir), repeats=args.repeats, shadow=not args.no_shadow,
            progress=lambda line: print(line, flush=True),
        )
    metrics = measure(result.outcomes)
    print(f"report: {out / 'report.md'}")
    print({k: v for k, v in metrics.values().items()}, f"incomplete={metrics.incomplete}")
    hard = metrics.leaks or metrics.pacing or metrics.wrong_person or metrics.incomplete or metrics.passes("guards") is False
    return 1 if hard else 0


async def cards(args: argparse.Namespace) -> int:
    out = outside_repo(args.out, "--out")
    cast = load_cast()
    scenarios = [s for s in load_scenarios(DEFAULT_SCENARIOS_DIR, cast) if 3 in s.stages]
    with tempfile.TemporaryDirectory(prefix="sim-") as workdir:
        result = await run_suite(scenarios, cast, out_dir=out / "run", workdir=Path(workdir), shadow=False)
    batch, ratings, count = write_batch(result.outcomes, cast, out)
    print(f"{count} items: {batch}\nrate them in: {ratings}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.mode == "scripted":
        return asyncio.run(scripted(args))
    return asyncio.run(cards(args)) if args.mode == "cards" else run_command(args)


if __name__ == "__main__":
    raise SystemExit(main())
