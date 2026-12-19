"""scripts/locked.py: one test run at a time across builders, through an fcntl lock."""

import os
import stat
import subprocess
import sys
from pathlib import Path

LOCKED = Path(__file__).resolve().parents[1] / "scripts" / "locked.py"


def _locked(lock: Path, *command: str) -> list[str]:
    return [sys.executable, str(LOCKED), "--lock", str(lock), "--", *command]


def test_lock_serialises_two_commands(tmp_path):
    log = tmp_path / "log"
    step = (f"import time; log = open({str(log)!r}, 'a'); log.write('start\\n'); log.flush(); time.sleep(0.2); "
            "log.write('end\\n'); log.close()")
    lock = tmp_path / "tests.lock"
    runs = [subprocess.Popen(_locked(lock, sys.executable, "-c", step)) for _ in range(2)]
    assert [run.wait(timeout=30) for run in runs] == [0, 0]
    assert log.read_text().split() == ["start", "end", "start", "end"]


def test_returns_the_command_exit_code_and_makes_a_private_lock(tmp_path):
    lock = tmp_path / "tests.lock"
    done = subprocess.run(_locked(lock, sys.executable, "-c", "raise SystemExit(3)"), timeout=30)
    assert done.returncode == 3
    assert stat.S_IMODE(os.stat(lock).st_mode) == 0o600


def test_without_a_command_it_refuses(tmp_path):
    done = subprocess.run(_locked(tmp_path / "tests.lock"), capture_output=True, text=True, timeout=30)
    assert done.returncode == 2
    assert "usage" in done.stderr
