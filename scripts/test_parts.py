"""Splits the test files into parts, so CI can run each part on its own machine.

    uv run pytest -q $(uv run python scripts/test_parts.py 1 4)

prints the files of part 1 of 4. Every `tests/**/test_*.py` file is in exactly one part, a new file included, with nothing to
register. Each file goes, heaviest first, to the part with the least work so far.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Seconds a file takes on GitHub's machine, for files whose size says little about their time. It only balances the parts: a
# wrong or missing number makes one part slower, never skips a test. Each part prints its slowest files to update this from.
SECONDS: dict[str, float] = {
    "test_plugin_acceptance.py": 948,
    "test_desktop_held_submission.py": 143,
    "test_desktop_nav_course.py": 86,
    "test_bench_rehearsal.py": 83,
    "test_build_fixtures.py": 78,
    "test_guest_desktop.py": 65,
    "test_desktop_entry_reports.py": 64,
    "test_bench_cases_tools.py": 46,
    "test_build_nights.py": 46,
    "test_plugin_pages_uploads.py": 42,
    "test_scheduled.py": 35,
    "test_bench_nav.py": 33,
    "test_plugin_updates.py": 31,
    "test_google.py": 30,
    "test_setup_mode.py": 29,
    "test_bench_cases_background.py": 27,
    "test_bench_cases_social.py": 25,
    "test_bench_drivers_background.py": 24,
    "test_builds.py": 24,
    "test_bench_tool_fit.py": 21,
    "test_between_chats_sim_live.py": 20,
    "test_build_self_check.py": 19,
    "test_governed_actions.py": 19,
    "test_pass_on.py": 18,
    "test_bench_cases_speed.py": 18,
    "test_build_renewal_edges.py": 18,
    "test_mid_build_revision.py": 16,
    "test_engine_b_builds.py": 15,
    "test_web_model_settings.py": 15,
}
BYTES_PER_SECOND = 8_000


def weight(path: Path) -> float:
    return SECONDS.get(path.name, path.stat().st_size / BYTES_PER_SECOND)


def parts(count: int, root: Path = ROOT) -> list[list[str]]:
    files = sorted((root / "tests").rglob("test_*.py"), key=lambda path: (-weight(path), path.as_posix()))
    out: list[list[str]] = [[] for _ in range(count)]
    load = [0.0] * count
    for path in files:
        lightest = load.index(min(load))
        out[lightest].append(path.relative_to(root).as_posix())
        load[lightest] += weight(path)
    return out


if __name__ == "__main__":
    part, count = int(sys.argv[1]), int(sys.argv[2])
    if not 1 <= part <= count:
        sys.exit(f"There is no part {part} of {count}.")
    print("\n".join(parts(count)[part - 1]))
