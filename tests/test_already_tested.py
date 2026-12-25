"""scripts/already_tested.sh: a merge skips its tests only when its pull request passed with exactly the same files."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/already_tested.sh"
# Stands in for `gh api <path> --jq <filter>`: what the filter would print for each path.
GH = """#!/bin/sh
case "$2" in
  */commits/merge/pulls) answer="$PULL" ;;
  */git/commits/merge) answer="$MERGED" ;;
  */git/commits/head) answer="$TESTED" ;;
  */workflows/ci.yml/runs*head_sha=head*) answer="$RESULT" ;;
  *) exit 1 ;;
esac
[ "$answer" != error ] || exit 1
echo "$answer"
"""
PASSED = {"PULL": "head", "MERGED": "tree-a", "TESTED": "tree-a", "RESULT": "success"}


@pytest.mark.parametrize(
    ("changed", "same"),
    [
        ({}, "true"),
        ({"PULL": ""}, "false"),
        ({"MERGED": "tree-b"}, "false"),
        ({"MERGED": "", "TESTED": ""}, "false"),
        ({"RESULT": "failure"}, "false"),
        ({"RESULT": ""}, "false"),
        ({"PULL": "error"}, "false"),
        ({"TESTED": "error"}, "false"),
        ({"RESULT": "error"}, "false"),
    ],
)
def test_only_the_same_files_that_passed_are_skipped(tmp_path, changed, same):
    gh = tmp_path / "gh"
    gh.write_text(GH, encoding="utf-8")
    gh.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "GITHUB_REPOSITORY": "o/r", "GITHUB_SHA": "merge"}
    ran = subprocess.run([SCRIPT, "ci.yml"], capture_output=True, text=True, env={**env, **PASSED, **changed})
    assert (ran.returncode, ran.stdout) == (0, f"same={same}\n")
