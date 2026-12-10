"""Every file Dom reads from his own package ships in a wheel or sdist install, not only in an editable one."""

import glob
import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_every_data_file_in_the_package_is_listed_in_package_data():
    """Tracked files only (an untracked .DS_Store is not shipped), dotfiles included, and patterns matched the way
    setuptools matches them: glob's `*` leaves dotfiles out, so one needs its own entry."""
    patterns = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"]["dom"]
    package = ROOT / "dom"
    listed = {
        Path(path).relative_to(package).as_posix()
        for pattern in patterns for path in glob.glob(str(package / pattern), recursive=True) if Path(path).is_file()
    }
    tracked = subprocess.run(
        ["git", "ls-files", "-z", "dom"], cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout.split("\0")
    data = {path.removeprefix("dom/") for path in tracked if path and not path.endswith(".py")}
    assert sorted(data - listed) == []
