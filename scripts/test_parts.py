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
SECONDS: dict[str, float] = {}
BYTES_PER_SECOND = 10_000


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
