"""scripts/release_bundle.py: the release tag is the release commit plus one commit holding the dashboard build."""

import importlib.util
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("release_bundle", ROOT / "scripts/release_bundle.py")
bundler = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bundler)

NODE = "v24.18.0"


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def fake_build(web):
    out = web.parent / bundler.BUNDLE
    (out / "assets").mkdir(parents=True, exist_ok=True)
    (out / "index.html").write_text('<!doctype html><script type="module" src="/static/app/assets/index.js"></script>')
    (out / "assets" / "index.js").write_text("export {};\n")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A main checkout at the 0.10.0 release commit, with the build ignored as in the real repository."""
    for name, value in (("GIT_CONFIG_GLOBAL", os.devnull), ("GIT_CONFIG_NOSYSTEM", "1"),
                        ("GIT_AUTHOR_NAME", "Example"), ("GIT_AUTHOR_EMAIL", "dev@example.com"),
                        ("GIT_COMMITTER_NAME", "Example"), ("GIT_COMMITTER_EMAIL", "dev@example.com")):
        monkeypatch.setenv(name, value)
    root = tmp_path / "dom"
    (root / "web").mkdir(parents=True)
    (root / "web" / ".nvmrc").write_text(NODE.removeprefix("v") + "\n")
    (root / "pyproject.toml").write_text('[project]\nname = "dom"\nversion = "0.10.0"\n')
    (root / "CHANGELOG.md").write_text("# Changelog\n\n## [0.10.0] - 2026-12-09\n\n- New\n")
    (root / ".gitignore").write_text("/dom/web/static/app/\n")
    git(root, "init", "-q", "-b", "main")
    git(root, "add", ".")
    git(root, "commit", "-qm", "Release 0.10.0")
    git(tmp_path, "init", "-q", "--bare", "origin.git")
    git(root, "remote", "add", "origin", str(tmp_path / "origin.git"))
    git(root, "push", "-q", "origin", "main")  # the release pull request is merged
    monkeypatch.setattr(bundler, "node_version", lambda web: NODE)
    monkeypatch.setattr(bundler, "build", fake_build)
    return root


def test_the_tag_is_the_release_commit_plus_only_the_build_and_no_branch_moves(repo, tmp_path):
    release_commit = git(repo, "rev-parse", "HEAD")
    tag, commit = bundler.release(repo, "0.10.0")
    assert tag == "v0.10.0"
    assert git(repo, "cat-file", "-t", "v0.10.0") == "tag"  # annotated, like every earlier release
    assert git(repo, "rev-parse", "v0.10.0^{commit}") == commit
    assert git(repo, "rev-parse", f"{commit}^") == release_commit
    assert git(repo, "diff-tree", "-r", "--no-commit-id", "--name-only", release_commit, commit).splitlines() == [
        "dom/web/static/app/assets/index.js", "dom/web/static/app/index.html",
    ]
    assert git(repo, "rev-parse", "HEAD") == release_commit and git(repo, "branch", "--show-current") == "main"
    assert git(repo, "ls-files", "dom/web/static/app") == ""  # the real index is untouched
    assert git(repo, "status", "--porcelain") == ""
    # What `dom deploy` unpacks from the tag has the dashboard.
    archive = tmp_path / "release.tar"
    with archive.open("wb") as out:
        subprocess.run(["git", "archive", "--format=tar", "refs/tags/v0.10.0"], cwd=repo, stdout=out, check=True)
    with tarfile.open(archive) as tar:
        assert "dom/web/static/app/index.html" in tar.getnames()


def test_a_dirty_checkout_is_refused_before_building(repo, monkeypatch):
    monkeypatch.setattr(bundler, "build", lambda web: pytest.fail("built a dirty checkout"))
    (repo / "notes.txt").write_text("stray")
    with pytest.raises(bundler.ReleaseError, match="uncommitted"):
        bundler.release(repo, "0.10.0")


@pytest.mark.parametrize(("version", "change", "message"), [
    ("0.10.1", lambda repo: None, "pyproject.toml is at 0.10.0, not 0.10.1"),
    ("0.10", lambda repo: None, "must look like 1.2.3"),
    ("0.10.0", lambda repo: git(repo, "tag", "-am", "v0.10.0", "v0.10.0"), "already exists"),
    ("0.10.0", lambda repo: ((repo / "CHANGELOG.md").write_text("# Changelog\n"), git(repo, "commit", "-qam", "drop")),
     r"no \[0.10.0\] section"),
])
def test_anything_but_a_finished_untagged_release_commit_is_refused(repo, monkeypatch, version, change, message):
    monkeypatch.setattr(bundler, "build", lambda web: pytest.fail("built a commit that is not a release"))
    change(repo)
    with pytest.raises(bundler.ReleaseError, match=message):
        bundler.release(repo, version)


def test_a_commit_that_already_carries_a_build_is_refused(repo, monkeypatch):
    bundler.release(repo, "0.10.0")
    git(repo, "checkout", "-q", "v0.10.0")
    monkeypatch.setattr(bundler, "build", lambda web: pytest.fail("bundled a bundle commit"))
    with pytest.raises(bundler.ReleaseError, match="already tracks"):
        bundler.release(repo, "0.10.0")


def test_a_release_commit_not_yet_on_origin_main_is_refused(repo, monkeypatch):
    monkeypatch.setattr(bundler, "build", lambda web: pytest.fail("built an unmerged commit"))
    git(repo, "switch", "-q", "-c", "release-0.10.0")
    (repo / "notes.md").write_text("on the release branch only")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "not merged")
    with pytest.raises(bundler.ReleaseError, match="not on origin/main"):
        bundler.release(repo, "0.10.0")


def test_a_missing_node_is_a_plain_error(repo, monkeypatch):
    monkeypatch.undo()  # the real node_version, with no node on PATH
    monkeypatch.setenv("PATH", "/nonexistent")
    with pytest.raises(bundler.ReleaseError, match="could not run node"):
        bundler.node_version(repo / "web")


def test_the_node_version_must_match_nvmrc(repo, monkeypatch):
    monkeypatch.setattr(bundler, "node_version", lambda web: "v23.11.0")
    with pytest.raises(bundler.ReleaseError, match=r"node is v23.11.0, web/.nvmrc wants v24.18.0"):
        bundler.release(repo, "0.10.0")


def test_a_build_without_an_index_page_is_not_committed(repo, monkeypatch):
    monkeypatch.setattr(bundler, "build", lambda web: None)
    with pytest.raises(bundler.ReleaseError, match="wrote no"):
        bundler.release(repo, "0.10.0")
    assert git(repo, "tag") == ""


def test_the_script_exits_with_the_reason(repo, monkeypatch, capsys):
    monkeypatch.setattr(bundler, "ROOT", repo)
    with pytest.raises(SystemExit, match="error: pyproject.toml is at 0.10.0, not 9.9.9"):
        bundler.main(["9.9.9"])
