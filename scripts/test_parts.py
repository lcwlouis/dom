"""Splits the tests into parts, so CI can run each part on its own machine.

    DOM_TEST_PART=1/10 uv run pytest -q

runs part 1 of 10 (tests/conftest.py picks its tests while collecting: naming the files on the command line instead makes
pytest list the whole folder again for each one). `uv run python scripts/test_parts.py 1 10` prints the part's files.

Every `tests/**/test_*.py` file is in exactly one part, a new file included, with nothing to register: each goes, heaviest
first, to the part with the least work so far. The few SPREAD files are in every part, which runs its share of their tests.
"""

import contextlib
import importlib
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Seconds a file takes on GitHub's machine, for files whose size says little about their time. It only balances the parts: a
# wrong or missing number makes one part slower, never skips a test. Each part prints its slowest files to update this from.
SECONDS: dict[str, float] = {
    "test_bench_rehearsal.py": 50,
    "test_bench_rehearsal_full.py": 45,
    "test_plugin_updates.py": 51,
    "test_bench_cases_tools.py": 42,
    "test_bench_drivers_background.py": 39,
    "test_plugin_pages_uploads.py": 38,
    "test_bench_cases_background.py": 36,
    "test_documents.py": 35,
    "test_bench_tool_fit.py": 33,
    "test_scheduled.py": 32,
    "test_bench_cases_chat.py": 31,
    "test_bench_cases_social.py": 30,
    "test_build_nights.py": 29,
    "test_setup_mode.py": 28,
    "test_bench_cases_repair.py": 26,
    "test_builds.py": 26,
    "test_governed_actions.py": 24,
    "test_web_model_settings.py": 24,
    "test_bench_coverage.py": 23,
    "test_build_self_check.py": 22,
    "test_bench_portability.py": 20,
    "test_doctor.py": 20,
    "test_plugin_build_cards.py": 20,
    "test_store.py": 19,
    "test_bench_cases_speed.py": 18,
    "test_web_services.py": 18,
    "test_bench_cases_composed.py": 16,
    "test_bench_judge.py": 16,
    "test_engine_b_builds.py": 15,
    "test_mid_build_revision.py": 15,
    "test_acp.py": 14,
    "test_between_chats.py": 14,
    "test_google.py": 14,
    "test_memory_correction.py": 14,
    "test_build_renewal_edges.py": 13,
    "test_style.py": 13,
    "test_bench_cli.py": 12,
    "test_bench_nav.py": 12,
    "test_bench_full.py": 11,
    "test_between_chats_sim_live.py": 11,
    "test_dispatch.py": 11,
}
BYTES_PER_SECOND = 8_000
# Files too slow for one worker, whose tests share at most a browser, and the seconds of their longest test: each part runs
# its share of them, on any free worker. Every other file stays whole, on one worker.
SPREAD: dict[str, float] = {
    "tests/test_plugin_acceptance.py": 25,
    "tests/test_build_fixtures.py": 6,
    "tests/test_desktop_held_submission.py": 6,
    "tests/test_desktop_nav_course.py": 5,
    "tests/test_desktop_entry_reports.py": 5,
}


def weight(path: Path) -> float:
    return SECONDS.get(path.name, path.stat().st_size / BYTES_PER_SECOND)


def parts(count: int, root: Path = ROOT) -> list[list[str]]:
    files = sorted((root / "tests").rglob("test_*.py"), key=lambda path: (-weight(path), path.as_posix()))
    names = [path.relative_to(root).as_posix() for path in files]
    out = [[name for name in names if name in SPREAD] for _ in range(count)]
    load = [0.0] * count
    for path, name in zip(files, names):
        if name in SPREAD:
            continue
        lightest = load.index(min(load))
        out[lightest].append(name)
        load[lightest] += weight(path)
    return out


class Part:
    """One part, "2/10", as the pytest plugin tests/conftest.py registers for DOM_TEST_PART: it collects the part's files, keeps
    its share of a SPREAD file's tests, and puts what takes longest first, so nothing slow is left running alone at the end
    (with xdist's --no-loadscope-reorder, which keeps this order)."""

    def __init__(self, text: str, root: Path = ROOT):
        part, _, count = text.partition("/")
        if not (part.isdecimal() and count.isdecimal() and 1 <= int(part) <= int(count)):
            raise ValueError(f"There is no part {text}.")
        self.part, self.count, self.root = int(part), int(count), root
        longest = {name: SPREAD.get(name) or weight(root / name) for name in parts(self.count, root)[self.part - 1]}
        self.files = sorted(longest, key=lambda name: -longest[name])

    def pytest_collection(self, session):
        """Every xdist worker imports all the part's test files, and pytest compiles each the first time. Starting each worker
        at a different file shares that work out: otherwise all of them compile the same file at the same moment."""
        worker = os.environ.get("PYTEST_XDIST_WORKER")
        if worker is None:
            return
        from _pytest.outcomes import OutcomeException  # a file that skips itself: not an Exception

        start = len(self.files) * int(worker.removeprefix("gw")) // int(os.environ["PYTEST_XDIST_WORKER_COUNT"])
        for name in self.files[start:] + self.files[:start]:
            with contextlib.suppress(Exception, OutcomeException):  # collection imports it again, and reports what is wrong with it
                importlib.import_module(Path(name).stem)

    def pytest_ignore_collect(self, collection_path: Path):
        if collection_path.match("test_*.py") and collection_path.relative_to(self.root).as_posix() not in self.files:
            return True
        return None  # pytest's own rules decide

    def pytest_collection_modifyitems(self, config, items: list) -> None:
        by_file: dict[str, list] = {name: [] for name in self.files}
        for item in items:
            by_file[item.nodeid.partition("::")[0]].append(item)
        kept, others = [], []
        for name, tests in by_file.items():
            for index, item in enumerate(tests):
                mine = name not in SPREAD or index % self.count == self.part - 1
                (kept if mine else others).append(item)
        config.hook.pytest_deselected(items=others)
        items[:] = kept


if __name__ == "__main__":
    try:
        print("\n".join(Part("/".join(sys.argv[1:])).files))
    except ValueError as exc:
        sys.exit(str(exc))
