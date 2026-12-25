"""CI runs the tests in parts: together the parts are every test, each once."""
import importlib.util
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts/test_parts.py"
spec = importlib.util.spec_from_file_location("test_parts_script", SCRIPT)
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)


@pytest.mark.parametrize("count", [1, 3, 10])
def test_the_parts_are_every_test_file_once_and_the_spread_files_are_in_all(count):
    split = script.parts(count)
    assert len(split) == count and all(set(script.SPREAD) < set(part) for part in split)
    every = sorted(path.relative_to(ROOT).as_posix() for path in (ROOT / "tests").rglob("*.py")
                   if re.match(r"test_.*|.*_test\.py", path.name))
    whole = [name for part in split for name in part if name not in script.SPREAD]
    assert sorted([*whole, *script.SPREAD]) == every


def test_each_test_is_in_one_part_and_the_heaviest_files_come_first(tmp_path, monkeypatch):
    monkeypatch.setattr(script, "SPREAD", {"tests/test_slow.py": 50})
    monkeypatch.setattr(script, "SECONDS", {"test_slow.py": 900, "test_large.py": 9, "sub/test_nested.py": 1})
    tests = {"test_slow.py": 5, "test_large.py": 2, "test_small.py": 1, "sub/test_nested.py": 1}
    for name in tests:
        (tmp_path / "tests" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "tests" / name).write_text("")

    def run(text):
        """The ids a part runs, as pytest would call it: the files it doesn't ignore, in the folder's order."""
        part = script.Part(text, root=tmp_path)
        items = [SimpleNamespace(nodeid=f"tests/{name}::test_{index}") for name in sorted(tests) for index in range(tests[name])
                 if not part.pytest_ignore_collect(tmp_path / "tests" / name)]
        found, dropped = len(items), []
        hook = SimpleNamespace(pytest_deselected=lambda items: dropped.extend(items))
        part.pytest_collection_modifyitems(SimpleNamespace(hook=hook), items)
        assert len(items) + len(dropped) == found
        return [item.nodeid for item in items]

    every = run("1/1")
    assert len(every) == sum(tests.values()) and "test_slow" in every[0] and "test_large" in every[5]
    first, second = run("1/2"), run("2/2")
    assert sorted(first + second) == sorted(every)
    assert [sum("test_slow" in name for name in part) for part in (first, second)] == [3, 2]
    assert script.Part("1/2", root=tmp_path).pytest_ignore_collect(tmp_path / "tests/conftest.py") is None


@pytest.mark.parametrize("text", ["0/7", "8/7", "1", "", "a/b", "1/7/7"])
def test_there_is_no_such_part(text):
    with pytest.raises(ValueError):
        script.Part(text)


def test_the_slow_files_named_exist():
    assert [name for name in script.SECONDS if not (ROOT / "tests" / name).is_file()] == []


def test_ci_runs_every_part():
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    listed = re.search(r"^        part: \[([\d, ]+)\]$", ci, re.MULTILINE).group(1)
    count = int(re.search(r"^          DOM_TEST_PART: \$\{\{ matrix\.part \}\}/(\d+)$", ci, re.MULTILINE).group(1))
    assert [int(part) for part in listed.split(",")] == list(range(1, count + 1))


def test_a_part_that_does_not_exist_is_an_error():
    ran = subprocess.run([sys.executable, str(SCRIPT), "5", "4"], capture_output=True, text=True)
    assert ran.returncode and not ran.stdout


def test_a_spread_file_shares_its_tests_between_workers_and_others_stay_whole(pytestconfig):
    from conftest import pytest_xdist_make_scheduler

    assert all((ROOT / name).is_file() for name in script.SPREAD)

    class Config:
        option = pytestconfig.option

        def getoption(self, name, default=None):
            return "loadfile" if name == "dist" else default

        def getvalue(self, name):
            return ["popen"]

    scheduler = pytest_xdist_make_scheduler(Config(), None)
    spread = min(script.SPREAD)
    assert scheduler._split_scope(f"{spread}::test_a") != scheduler._split_scope(f"{spread}::test_b")
    assert scheduler._split_scope("tests/test_store.py::test_a") == scheduler._split_scope("tests/test_store.py::test_b")


def test_naming_files_starts_no_more_workers_than_files(monkeypatch):
    import os
    from types import SimpleNamespace

    from conftest import pytest_xdist_auto_num_workers

    def workers(*args):
        return pytest_xdist_auto_num_workers(SimpleNamespace(args=list(args), invocation_params=SimpleNamespace(dir=ROOT)))

    monkeypatch.delenv("PYTEST_XDIST_AUTO_NUM_WORKERS", raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 2)
    one, two, three = "tests/test_store.py", "tests/test_goals.py", "tests/test_reminders.py"
    assert workers(one) == workers(f"{one}::test_a[x::y]", f"{one}::test_b") == 0
    assert workers(one, two) == workers(one, two, three) == 2
    # xdist's own number, one per core: the whole suite, a folder, a missing file, or a file whose tests any worker takes.
    assert workers("tests") is workers(one, "tests") is workers("tests/test_none.py") is workers(min(script.SPREAD)) is None
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "3")
    assert workers(one) is None
