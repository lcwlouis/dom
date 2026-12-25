"""scripts/already_tested.py: a push to main skips its tests only when its pull request's run tested exactly its files."""

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("already_tested", ROOT / "scripts/already_tested.py")
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)

PUSH, HEAD, BASE, TRIAL, OTHER_TRIAL = ("a" * 40, "b" * 40, "c" * 40, "d" * 40, "e" * 40)


def step(number=7, merge=TRIAL, conclusion="success"):
    return {"name": f"Tested pull request #{number} as merge {merge}", "conclusion": conclusion}


def run(number, **changed):
    return {
        "id": number, "run_number": number, "head_sha": HEAD, "event": "pull_request", "conclusion": "success",
        "path": ".github/workflows/ci.yml", "display_title": "A title", **changed,
    }


def commit(tree, *parents):
    return {"tree": {"sha": tree}, "parents": [{"sha": parent} for parent in parents]}


class GitHub:
    """Pull request 7, merged as PUSH: its run 1 tested TRIAL, whose files are the push's."""

    def __init__(self):
        self.pulls = [{"number": 7, "merge_commit_sha": PUSH, "merged_at": "now", "base": {"ref": "main"}, "head": {"sha": HEAD}}]
        self.runs = [run(1)]
        self.steps = {1: [step()]}
        self.commits = {PUSH: commit("files", BASE, HEAD), HEAD: commit("files", BASE), TRIAL: commit("files", BASE, HEAD)}

    def api(self, path):
        path = path.partition("?")[0]
        if path == f"commits/{PUSH}/pulls":
            return self.pulls
        if path == "actions/workflows/ci.yml/runs":
            return {"total_count": len(self.runs), "workflow_runs": self.runs}
        if match := re.fullmatch(r"actions/runs/(\d+)/jobs", path):
            return {"total_count": 1, "jobs": [{"steps": self.steps[int(match[1])]}]}
        sha = path.removeprefix("git/commits/")
        if sha not in self.commits:
            raise script.RunEverything("GitHub did not answer")
        return self.commits[sha]


@pytest.fixture
def github(monkeypatch):
    github = GitHub()
    monkeypatch.setattr(script, "api", github.api)
    monkeypatch.setenv("GITHUB_SHA", PUSH)
    return github


def answer(capsys):
    script.main("ci.yml")
    return capsys.readouterr().out


def test_files_the_pull_requests_run_tested_are_not_tested_again(github, capsys):
    assert answer(capsys) == "same=true\n"
    github.commits[HEAD] = commit("older files", BASE)  # a pull request behind main: its trial merge is what counts
    assert answer(capsys) == "same=true\n"


def test_a_pull_request_moved_to_main_from_another_base_is_tested(github, capsys):
    """Its run passed with a helper only the other base has. Main lacks it, and so equals the last commit's own files."""
    github.commits[TRIAL] = commit("files and helper", OTHER_TRIAL, HEAD)
    assert github.commits[PUSH]["tree"] == github.commits[HEAD]["tree"]
    assert answer(capsys) == "same=false\n"


def test_a_merge_after_main_took_something_back_is_tested(github, capsys):
    """The run passed while main had a helper, which main then reverted before the merge."""
    github.commits[TRIAL] = commit("files with main's helper", BASE, HEAD)
    github.commits[PUSH] = commit("files", OTHER_TRIAL, HEAD)
    assert answer(capsys) == "same=false\n"


def test_another_pull_requests_run_with_the_same_last_commit_does_not_count(github, capsys):
    github.steps[1] = [step(number=8)]
    assert answer(capsys) == "same=false\n"
    github.runs, github.steps = [run(1), run(2)], {1: [step()], 2: [step(number=8)]}
    assert answer(capsys) == "same=true\n"  # its own run is still found, behind the other's
    github.runs[0]["conclusion"] = "failure"
    assert answer(capsys) == "same=false\n"


@pytest.mark.parametrize("steps", [
    [],
    [{"name": "Tested pull request #7 as merge ", "conclusion": "success"}],
    [{"name": f"Tested pull request #7 as merge {TRIAL} or so", "conclusion": "success"}],
    [{"name": "Tested pull request #${{ github.event.pull_request.number }} as merge ${{ github.sha }}", "conclusion": "success"}],
    [step(conclusion="failure")],
    [step(conclusion="skipped")],
    [step(), step(merge=OTHER_TRIAL)],
    [step(), step(number=8)],
])
def test_missing_or_odd_evidence_means_testing(github, capsys, steps):
    github.runs[0]["display_title"] = step()["name"]  # a pull request's title is no evidence
    github.steps[1] = steps
    assert answer(capsys) == "same=false\n"


def test_a_newer_run_that_failed_is_unfinished_or_says_nothing_means_testing(github, capsys):
    for newest, steps in ((run(2, conclusion="failure"), [step()]), (run(2, conclusion=None), [step()]), (run(2), [])):
        github.runs, github.steps[2] = [run(1), newest], steps
        assert answer(capsys) == "same=false\n"


@pytest.mark.parametrize("change", [
    lambda g: g.pulls.clear(),
    lambda g: g.pulls.append(dict(g.pulls[0], number=8)),
    lambda g: g.pulls[0].update(merge_commit_sha=BASE),
    lambda g: g.pulls[0].update(merged_at=None),
    lambda g: g.pulls[0]["base"].update(ref="other"),
    lambda g: g.runs.clear(),
    lambda g: g.runs[0].update(path=".github/workflows/other.yml"),
    lambda g: g.commits.pop(TRIAL),
    lambda g: g.commits.update({TRIAL: commit("files", HEAD)}),
    lambda g: g.commits.update({TRIAL: commit("files", HEAD, BASE)}),
    lambda g: g.commits.update({TRIAL: {}}),
    lambda g: g.commits.update({TRIAL: None}),
])
def test_anything_unexpected_from_github_means_testing(github, capsys, change):
    change(github)
    assert answer(capsys) == "same=false\n"


def test_an_error_from_the_github_command_means_testing(monkeypatch, tmp_path, capsys):
    gh = tmp_path / "gh"
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_SHA", PUSH)
    for body in ("exit 1", "echo not json", "echo '{}'"):
        gh.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        gh.chmod(0o755)
        assert answer(capsys) == "same=false\n"


@pytest.mark.parametrize("workflow", ["ci.yml", "dashboard-app.yml"])
def test_the_workflows_write_the_evidence_the_script_reads(workflow):
    text = (ROOT / ".github/workflows" / workflow).read_text(encoding="utf-8")
    names = re.findall(r'^      - name: "(Tested pull request .*)"$', text, re.MULTILINE)
    assert len(names) == 1
    written = names[0].replace("${{ github.event.pull_request.number }}", "7").replace("${{ github.sha }}", TRIAL)
    assert script.EVIDENCE.fullmatch(written).groups() == ("7", TRIAL)
    assert f"python3 scripts/already_tested.py {workflow} >>" in text
