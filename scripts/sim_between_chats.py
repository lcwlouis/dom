#!/usr/bin/env python3
"""The between-chats simulator's command line (docs/superpowers/specs/2026-12-08-cross-chat-simulator.md).

    uv run python scripts/sim_between_chats.py scripted --out /somewhere/outside/the/repo

`scripted` is the CI run: every scenario of a stage Dom has, answered by the scripted model, no network, no key.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT)]  # the way pytest finds the harness and its helpers

from between_chats_sim.loader import DEFAULT_SCENARIOS_DIR, load_cast, load_scenarios  # noqa: E402
from between_chats_sim.report import measure  # noqa: E402
from between_chats_sim.suite import run_suite  # noqa: E402


def outside_repo(path: Path, label: str) -> Path:
    resolved = path.expanduser().resolve()
    if resolved == ROOT or ROOT in resolved.parents:
        raise SystemExit(f"{label} {resolved} is inside the repository working tree; pick a folder outside it")
    return resolved


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="mode", required=True)
    scripted = sub.add_parser("scripted", help="CI run: scripted model answers, free and offline")
    scripted.add_argument("--out", type=Path, required=True, help="where the report and transcripts go (outside the repo)")
    scripted.add_argument("--scenarios", nargs="*", help="only these scenario ids")
    scripted.add_argument("--repeats", type=int, help="repeats of each scenario (default 1)")
    scripted.add_argument("--no-shadow", action="store_true", help="skip the shadow-parity pass")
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
    hard = metrics.leaks or metrics.pacing or metrics.wrong_person or metrics.incomplete
    return 1 if hard else 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return asyncio.run(scripted(args))


if __name__ == "__main__":
    raise SystemExit(main())
