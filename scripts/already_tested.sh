#!/usr/bin/env bash
# Says whether a push to main holds exactly the files its pull request already passed with, so CI need not test them twice.
#
#   scripts/already_tested.sh ci.yml        # in GitHub Actions, with GH_TOKEN, GITHUB_REPOSITORY and GITHUB_SHA set
#
# Prints `same=true` only when the pull request's last commit and the merge have the same git tree and that commit's newest
# run of the named workflow, as a pull request, succeeded. Any doubt (no pull request, another tree, a failed or unfinished
# run, an API error) prints `same=false`, and everything runs.
set -uo pipefail

workflow=$1
run_everything() { echo "$1: test everything" >&2; echo "same=false"; exit 0; }
tree() { gh api "repos/$GITHUB_REPOSITORY/git/commits/$1" --jq .tree.sha; }

head=$(gh api "repos/$GITHUB_REPOSITORY/commits/$GITHUB_SHA/pulls" \
  --jq '[.[] | select(.merge_commit_sha == env.GITHUB_SHA and .base.ref == "main")][0].head.sha // empty') \
  || run_everything "GitHub did not say which pull request this is"
[ -n "$head" ] || run_everything "No pull request was merged as this commit"

merged=$(tree "$GITHUB_SHA") && tested=$(tree "$head") || run_everything "GitHub did not give the trees"
[ -n "$merged" ] && [ "$merged" = "$tested" ] || run_everything "The merge differs from the pull request's last commit"

result=$(gh api "repos/$GITHUB_REPOSITORY/actions/workflows/$workflow/runs?head_sha=$head&event=pull_request&per_page=1" \
  --jq '.workflow_runs[0].conclusion // empty') || run_everything "GitHub did not give the pull request's run"
[ "$result" = success ] || run_everything "The pull request's last $workflow run did not succeed (${result:-none})"

echo "The pull request passed $workflow with these exact files ($head)" >&2
echo "same=true"
