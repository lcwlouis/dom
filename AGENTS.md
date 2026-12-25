# For coding agents

Follow [CONTRIBUTING.md](CONTRIBUTING.md). Several agents often work on one machine at once, so keep each one light:

- Run the quick checks, the test files for your change and the screen files for the pages you changed, all by name. CI runs
  the full suites on every pull request. Don't run them locally unless CONTRIBUTING.md says to.
- Leave out `-n`: pytest starts no more workers than the files you name.
- Before a full run, take the shared lock, so full runs wait for each other:
  `uv run python scripts/locked.py -- uv run pytest -q`.
- Don't run the same tests again when nothing they read has changed. Read the saved output instead.
- Don't merge `main` into a branch unless it conflicts or you need something from it. Each push starts CI again.
- Remove your worktree once its pull request is merged and nothing in it is uncommitted.
