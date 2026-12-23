"""CI runs the tests in parts: together the parts are every test file, each once."""
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts/test_parts.py"
spec = importlib.util.spec_from_file_location("test_parts_script", SCRIPT)
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)


@pytest.mark.parametrize("count", [1, 3, 4])
def test_the_parts_are_every_test_file_once(count):
    split = script.parts(count)
    assert len(split) == count and all(split)
    every = sorted(path.relative_to(ROOT).as_posix() for path in (ROOT / "tests").rglob("*.py")
                   if re.match(r"test_.*|.*_test\.py", path.name))
    assert sorted(name for part in split for name in part) == every


def test_the_slow_files_named_exist():
    assert [name for name in script.SECONDS if not (ROOT / "tests" / name).is_file()] == []


def test_ci_runs_every_part():
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    listed = re.search(r"^        part: \[([\d, ]+)\]$", ci, re.MULTILINE).group(1)
    count = int(re.search(r"scripts/test_parts\.py \$\{\{ matrix\.part \}\} (\d+)", ci).group(1))
    assert [int(part) for part in listed.split(",")] == list(range(1, count + 1))


def test_a_part_that_does_not_exist_is_an_error():
    ran = subprocess.run([sys.executable, str(SCRIPT), "5", "4"], capture_output=True, text=True)
    assert ran.returncode and not ran.stdout


def test_a_spread_file_shares_its_tests_between_workers_and_others_stay_whole(pytestconfig):
    from conftest import SPREAD, pytest_xdist_make_scheduler

    assert all((ROOT / name).is_file() for name in SPREAD)

    class Config:
        option = pytestconfig.option

        def getoption(self, name, default=None):
            return "loadfile" if name == "dist" else default

        def getvalue(self, name):
            return ["popen"]

    scheduler = pytest_xdist_make_scheduler(Config(), None)
    spread = min(SPREAD)
    assert scheduler._split_scope(f"{spread}::test_a") != scheduler._split_scope(f"{spread}::test_b")
    assert scheduler._split_scope("tests/test_store.py::test_a") == scheduler._split_scope("tests/test_store.py::test_b")
