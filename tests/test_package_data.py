"""Every file Dom reads from his own package ships in a wheel or sdist install, not only in an editable one."""

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_every_data_file_in_the_package_is_listed_in_package_data():
    patterns = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"]["dom"]
    package = ROOT / "dom"
    listed = {path for pattern in patterns for path in package.glob(pattern) if path.is_file()}
    data = {
        path for path in package.rglob("*")
        if path.is_file() and path.suffix not in (".py", ".pyc") and "__pycache__" not in path.parts
    }
    assert sorted(str(path.relative_to(package)) for path in data - listed) == []
