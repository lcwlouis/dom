"""Build the dashboard into a release: one commit on top of the release commit, tagged vX.Y.Z.

    uv run python scripts/release_bundle.py 0.10.0

`main` never holds the built dashboard (`dom/web/static/app/`, ignored there). `/update` unpacks the tagged commit
with `git archive` and never runs Node, so the tag must point at a commit that has the build. Run this on the release
commit of `main` (the release pull request's merge commit), from a clean checkout:

1. It checks the checkout is clean, `pyproject.toml` and `CHANGELOG.md` are at X.Y.Z, the commit is on `origin/main`
   and holds no build yet, the tag `vX.Y.Z` is free, and `node --version` matches `web/.nvmrc`.
2. It runs `npm ci` and `npm run build` in `web/`.
3. It commits `dom/web/static/app/` on top of HEAD through a scratch index, so no branch moves and the commit never
   reaches `main`, checks that the commit changes nothing else, and tags it `vX.Y.Z` (annotated). Nothing is pushed.

Then push the tag (`git push origin vX.Y.Z`), let the tag's Dashboard app run rebuild and compare, and publish the
GitHub release (CONTRIBUTING.md, "Cut a release").
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = re.compile(r"\d+\.\d+\.\d+")
BUNDLE = "dom/web/static/app"


class ReleaseError(Exception):
    """The release commit cannot be bundled, with the reason."""


def git(root: Path, *args: str, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, env=env)
    if result.returncode:
        raise ReleaseError(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def node_version(web: Path) -> str:
    try:
        return subprocess.run(["node", "--version"], cwd=web, check=True, capture_output=True, text=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as error:
        raise ReleaseError(f"could not run node --version ({error})") from None


def build(web: Path) -> None:
    """Install the locked packages and build the app into ../dom/web/static/app (vite empties it first)."""
    subprocess.run(["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"], cwd=web, check=True)
    subprocess.run(["npm", "run", "build"], cwd=web, check=True)


def preflight(root: Path, version: str) -> str:
    """Refuse anything but a clean, finished release commit. Returns the tag name."""
    if not VERSION.fullmatch(version):
        raise ReleaseError(f"version must look like 1.2.3, not {version!r}")
    tag = f"v{version}"
    if dirty := git(root, "status", "--porcelain", "--untracked-files=all"):
        raise ReleaseError(f"the checkout has uncommitted changes; commit or remove them first:\n{dirty}")
    packaged = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    if packaged != version:
        raise ReleaseError(f"pyproject.toml is at {packaged}, not {version}: run this on the release commit")
    if not re.search(rf"(?m)^## \[{re.escape(version)}\] - ", (root / "CHANGELOG.md").read_text()):
        raise ReleaseError(f"CHANGELOG.md has no [{version}] section: join the fragments first")
    if git(root, "ls-tree", "-r", "--name-only", "HEAD", "--", BUNDLE):
        raise ReleaseError(f"HEAD already tracks {BUNDLE}: it is a bundle commit, or main carries a build")
    git(root, "fetch", "--quiet", "origin", "main")
    if subprocess.run(["git", "merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD"], cwd=root).returncode:
        raise ReleaseError("HEAD is not on origin/main: merge the release pull request and run this on main")
    if subprocess.run(["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}"], cwd=root,
                      capture_output=True).returncode == 0:
        raise ReleaseError(f"the tag {tag} already exists")
    wanted = "v" + (root / "web" / ".nvmrc").read_text().strip().removeprefix("v")
    if (found := node_version(root / "web")) != wanted:
        raise ReleaseError(f"node is {found}, web/.nvmrc wants {wanted} (nvm use, in web/)")
    return tag


def bundle_commit(root: Path, tag: str) -> str:
    """Commit the build on top of HEAD without moving any branch or touching the real index."""
    if not (root / BUNDLE / "index.html").is_file():
        raise ReleaseError(f"the build wrote no {BUNDLE}/index.html")
    with tempfile.TemporaryDirectory() as scratch:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(scratch) / "index")}
        git(root, "read-tree", "HEAD", env=env)
        git(root, "add", "--force", "--", BUNDLE, env=env)
        tree = git(root, "write-tree", env=env)
    commit = git(root, "commit-tree", tree, "-p", "HEAD", "-m", f"Dashboard bundle for {tag}\n\nBuilt from web/ "
                 "by scripts/release_bundle.py. Release tags only; this commit never merges into main.")
    changed = git(root, "diff-tree", "-r", "--no-commit-id", "--name-only", "HEAD", commit).splitlines()
    if not changed or any(not path.startswith(BUNDLE + "/") for path in changed):
        raise ReleaseError(f"the bundle commit {commit[:12]} changes more than {BUNDLE}: {changed}")
    return commit


def release(root: Path, version: str) -> tuple[str, str]:
    """Bundle and tag the release commit at HEAD. Returns (tag, commit)."""
    tag = preflight(root, version)
    try:
        build(root / "web")
    except (OSError, subprocess.CalledProcessError) as error:
        raise ReleaseError(f"the dashboard build failed: {error}") from None
    commit = bundle_commit(root, tag)
    git(root, "tag", "-a", tag, "-m", tag, commit)
    return tag, commit


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("version", help="the release version, such as 0.10.0")
    args = parser.parse_args(argv)
    try:
        tag, commit = release(ROOT, args.version)
    except ReleaseError as error:
        sys.exit(f"error: {error}")
    print(f"Tagged {tag} at {commit[:12]}: HEAD plus the dashboard build. No branch moved; nothing was pushed.")
    print(f"Check it:  git show --stat {tag}")
    print(f"Push it:   git push origin {tag}")


if __name__ == "__main__":
    main()
