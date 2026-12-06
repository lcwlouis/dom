import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("changelog", ROOT / "scripts/changelog.py")
changelog = importlib.util.module_from_spec(spec)
spec.loader.exec_module(changelog)

TRAILER = "Co-Authored-By: Someone <noreply@example.com>"


def test_commits_are_grouped_and_kept_newest_first():
    commits = [
        "fix(web): stop clipping the rail",
        "docs: explain releases",
        "feat(cli): dom doctor",
        "test(plugins): check descriptors",
        "feat: second feature",
        "ci: run the tests",
        "chore: tidy",
    ]
    assert changelog.build_section("[Unreleased]", commits) == (
        "## [Unreleased]\n\n"
        "### Added\n\n- **cli:** dom doctor\n- second feature\n\n"
        "### Fixed\n\n- **web:** stop clipping the rail\n\n"
        "### Other\n\n- docs: explain releases\n- test(plugins): check descriptors\n- ci: run the tests\n- chore: tidy\n"
    )


def test_empty_categories_are_left_out():
    assert changelog.build_section("[0.1.0] - 2026-01-01", ["fix: one"]) == (
        "## [0.1.0] - 2026-01-01\n\n### Fixed\n\n- one\n"
    )


def test_no_commits_gives_just_the_heading():
    assert changelog.build_section("[Unreleased]", []) == "## [Unreleased]\n"


def test_unconventional_and_breaking_subjects_land_in_other():
    section = changelog.build_section("[Unreleased]", ["Initial commit", "refactor(store): split module", "feat!: new format"])
    assert "### Added\n\n- new format\n" in section
    assert "### Other\n\n- Initial commit\n- refactor(store): split module\n" in section


def test_trailers_are_stripped_from_messages():
    message = f"feat(x): add y\n\nbody text\n\n{TRAILER}\nco-authored-by: Other <o@example.com>\n"
    assert changelog.subject(message) == "feat(x): add y"
    assert changelog.subject(f"{TRAILER}\nfeat: late subject") == "feat: late subject"
    assert changelog.subject(f"fix: one {TRAILER}") == "fix: one"


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_command_line_reads_a_range_from_git(tmp_path):
    env = os.environ | {
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
    }

    def git(*args):
        return subprocess.run(["git", *args], cwd=tmp_path, env=env, check=True, capture_output=True, text=True).stdout

    git("init", "-q")
    for message in ("chore: before", f"feat(a): first\n\n{TRAILER}", "fix(b): second"):
        git("commit", "-q", "--allow-empty", "-m", message)
    base = git("rev-list", "--max-parents=0", "HEAD").strip()
    out = subprocess.run(
        [sys.executable, str(ROOT / "scripts/changelog.py"), "commits", base, "HEAD", "--title", "[1.0.0] - 2026-01-02"],
        cwd=tmp_path, env=env, check=True, capture_output=True, text=True,
    ).stdout
    assert out == "## [1.0.0] - 2026-01-02\n\n### Added\n\n- **a:** first\n\n### Fixed\n\n- **b:** second\n"


HISTORY = "# Changelog\n\nintro\n\n## [1.0.0] - 2026-01-01\n\n- old\n"


def fragment_root(tmp_path, **files):
    (tmp_path / "changelog.d").mkdir(parents=True)
    (tmp_path / "CHANGELOG.md").write_text(HISTORY)
    (tmp_path / "changelog.d/README.md").write_text("rules\n")
    for name, text in files.items():
        (tmp_path / "changelog.d" / f"{name}.md").write_text(text)
    return tmp_path


def test_release_joins_fragments_in_name_order_above_the_newest_release_and_deletes_them(tmp_path):
    root = fragment_root(tmp_path, zebra="- **Z.** Last.\n", alpha="- **A.** First.\n  More on A.\n- **B.** Second.\n\n")
    used = changelog.release(root, "1.1.0", "2026-02-03")
    assert [path.name for path in used] == ["alpha.md", "zebra.md"]
    assert (root / "CHANGELOG.md").read_text() == (
        "# Changelog\n\nintro\n\n"
        "## [1.1.0] - 2026-02-03\n\n- **A.** First.\n  More on A.\n- **B.** Second.\n- **Z.** Last.\n\n"
        "## [1.0.0] - 2026-01-01\n\n- old\n"
    )
    assert sorted(path.name for path in (root / "changelog.d").iterdir()) == ["README.md"]


def test_release_is_stable_whatever_order_the_files_were_made_in(tmp_path):
    one = fragment_root(tmp_path / "one", a="- a\n", b="- b\n")
    two = fragment_root(tmp_path / "two", b="- b\n", a="- a\n")
    changelog.release(one, "1.1.0", "2026-02-03")
    changelog.release(two, "1.1.0", "2026-02-03")
    assert (one / "CHANGELOG.md").read_text() == (two / "CHANGELOG.md").read_text()


def test_release_with_no_older_section_still_works(tmp_path):
    root = fragment_root(tmp_path, a="- a\n")
    (root / "CHANGELOG.md").write_text("# Changelog\n")
    changelog.release(root, "0.1.0", "2026-01-01")
    assert (root / "CHANGELOG.md").read_text() == "# Changelog\n\n## [0.1.0] - 2026-01-01\n\n- a\n"


@pytest.mark.parametrize("version, files, message", [
    ("1.1", {"a": "- a\n"}, "version must look like"),
    ("1.1.0", {}, "no fragments"),
    ("1.0.0", {"a": "- a\n"}, "already has a section"),
])
def test_release_refuses_and_changes_nothing(tmp_path, version, files, message):
    root = fragment_root(tmp_path, **files)
    with pytest.raises(ValueError, match=message):
        changelog.release(root, version, "2026-02-03")
    assert (root / "CHANGELOG.md").read_text() == HISTORY
    assert sorted(path.name for path in (root / "changelog.d").iterdir()) == sorted(["README.md", *(f"{n}.md" for n in files)])


def test_release_command_line_uses_the_repository_and_reports_errors(tmp_path, monkeypatch):
    root = fragment_root(tmp_path, a="- a\n")
    monkeypatch.setattr(changelog, "ROOT", root)
    changelog.main(["release", "1.1.0", "--date", "2026-02-03"])
    assert "## [1.1.0] - 2026-02-03\n\n- a\n" in (root / "CHANGELOG.md").read_text()
    with pytest.raises(SystemExit, match="no fragments"):
        changelog.main(["release", "1.2.0"])


def test_pending_fragments_are_named_plainly_and_hold_bullets():
    pending = changelog.fragments(ROOT)
    for path in pending:
        assert re.fullmatch(r"[a-z0-9][a-z0-9-]*\.md", path.name), path.name
        lines = path.read_text().splitlines()
        assert lines and lines[0].startswith("- **"), path.name
        assert all(line.startswith(("- ", "  ")) or not line for line in lines), path.name
