#!/usr/bin/env python3
"""Says whether a push to main holds exactly the files its pull request's CI tested, so they need not be tested twice.

    python3 scripts/already_tested.py ci.yml    # in GitHub Actions, with GH_TOKEN, GITHUB_REPOSITORY and GITHUB_SHA set

A pull request's run does not test its last commit: it tests GitHub's trial merge of that commit into the base as it was
then. So each run writes down what it tested, as the name of a step (EVIDENCE) that only the workflow file can set. A run's
own title would not do: without a name it falls back to the pull request's title, which anyone can write.

Prints `same=true` only when the newest run of this workflow for the merged pull request's last commit succeeded, names
that pull request and a trial merge of that commit, and the trial merge has the same git tree as the push. Anything else
prints `same=false`, and everything runs: another pull request's run, missing or odd evidence, or an error from GitHub.
"""

import json
import os
import re
import subprocess
import sys

EVIDENCE = re.compile(r"Tested pull request #([1-9][0-9]*) as merge ([0-9a-f]{40})")


class RunEverything(Exception):
    """Why the push has to be tested."""


def api(path: str):
    ran = subprocess.run(["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}"], capture_output=True, text=True)
    if ran.returncode:
        raise RunEverything(f"GitHub did not answer {path.partition('?')[0]}")
    return json.loads(ran.stdout)


def evidence(run: dict) -> tuple[int, str]:
    """The pull request a run tested and the trial merge it tested."""
    jobs = api(f"actions/runs/{run['id']}/jobs?per_page=100")
    if jobs["total_count"] != len(jobs["jobs"]):
        raise RunEverything("The run has more jobs than one page lists")
    found = {
        (int(match[1]), match[2])
        for job in jobs["jobs"] for step in job.get("steps") or []
        if step["conclusion"] == "success" and (match := EVIDENCE.fullmatch(step["name"]))
    }
    if len(found) != 1:
        raise RunEverything(f"Run {run['id']} does not say what it tested")
    return found.pop()


def tested(workflow: str, push: str) -> str:
    """The trial merge that already passed with the files of `push`."""
    pulls = [
        pull for pull in api(f"commits/{push}/pulls?per_page=100")
        if pull["merge_commit_sha"] == push and pull["merged_at"] and pull["base"]["ref"] == "main"
    ]
    if len(pulls) != 1:
        raise RunEverything("No single pull request was merged as this commit")
    number, head = pulls[0]["number"], pulls[0]["head"]["sha"]

    listed = api(f"actions/workflows/{workflow}/runs?head_sha={head}&event=pull_request&per_page=100")
    if listed["total_count"] != len(listed["workflow_runs"]):
        raise RunEverything("The commit has more runs than one page lists")
    for run in sorted(listed["workflow_runs"], key=lambda run: run["run_number"], reverse=True):
        if (run["head_sha"], run["event"], run["path"]) != (head, "pull_request", f".github/workflows/{workflow}"):
            raise RunEverything("GitHub listed a run that was not asked for")
        run_number, merge = evidence(run)
        if run_number != number:
            continue  # another pull request with the same last commit
        if run["conclusion"] != "success":
            raise RunEverything(f"The newest run of #{number} did not succeed")
        break
    else:
        raise RunEverything(f"#{number} has no run for its last commit")

    trial = api(f"git/commits/{merge}")
    if [parent["sha"] for parent in trial["parents"]][1:] != [head]:
        raise RunEverything("What the run tested is not a merge of the pull request's last commit")
    if trial["tree"]["sha"] != api(f"git/commits/{push}")["tree"]["sha"]:
        raise RunEverything(f"The run of #{number} tested other files than this push holds")
    return merge


def main(workflow: str) -> None:
    try:
        merge = tested(workflow, os.environ["GITHUB_SHA"])
    except RunEverything as reason:
        print(f"{reason}: test everything", file=sys.stderr)
        print("same=false")
    except (LookupError, TypeError, ValueError, AttributeError, OSError) as error:  # an answer of another shape
        print(f"GitHub's answer could not be read ({type(error).__name__}): test everything", file=sys.stderr)
        print("same=false")
    else:
        print(f"{workflow} passed with exactly these files, as {merge}", file=sys.stderr)
        print("same=true")


if __name__ == "__main__":
    main(sys.argv[1])
