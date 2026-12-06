"""Changelog tooling.

    uv run python scripts/changelog.py release 0.9.17    # join changelog.d/*.md into CHANGELOG.md, delete them
    uv run python scripts/changelog.py commits v0.7.0 HEAD --title "[0.8.0] - 2026-12-01"   # a section from commits
"""

from __future__ import annotations

import argparse
import datetime
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = re.compile(r"\d+\.\d+\.\d+")

SECTIONS = {"feat": "Added", "fix": "Fixed"}
CONVENTIONAL = re.compile(r"^(?P<type>[a-z]+)(?:\((?P<scope>[^)]*)\))?!?: (?P<text>.+)$")
TRAILER = re.compile(r"\s*co-authored-by:.*$", re.IGNORECASE)
SEPARATOR = "\x1e"


def subject(message: str) -> str:
    """First non-trailer line of a commit message, without any Co-Authored-By text."""
    for line in message.splitlines():
        line = TRAILER.sub("", line).strip()
        if line:
            return line
    return ""


def entry(line: str) -> tuple[str, str]:
    """Return the changelog heading and bullet text for one commit subject."""
    match = CONVENTIONAL.match(line)
    if match is None or match["type"] not in SECTIONS:
        return "Other", line
    scope = f"**{match['scope']}:** " if match["scope"] else ""
    return SECTIONS[match["type"]], f"{scope}{match['text']}"


def build_section(title: str, subjects: list[str]) -> str:
    groups: dict[str, list[str]] = {"Added": [], "Fixed": [], "Other": []}
    for line in subjects:
        heading, text = entry(line)
        groups[heading].append(f"- {text}")
    parts = [f"## {title}\n"]
    parts += [f"### {heading}\n\n" + "\n".join(bullets) + "\n" for heading, bullets in groups.items() if bullets]
    return "\n".join(parts)


def commit_subjects(start: str, end: str) -> list[str]:
    log = subprocess.check_output(
        ["git", "log", "--no-merges", f"--format=%B{SEPARATOR}", f"{start}..{end}"], text=True,
    )
    return [line for message in log.split(SEPARATOR) if (line := subject(message))]


def fragments(root: Path) -> list[Path]:
    """The pending `changelog.d/*.md` files, in name order (the README is not one)."""
    return sorted(path for path in (root / "changelog.d").glob("*.md") if path.name != "README.md")


def release(root: Path, version: str, date: str) -> list[Path]:
    """Put every fragment under a new `## [version] - date` heading, newest release first, then delete them.

    Returns the fragments it consumed. Nothing changes when it raises.
    """
    if not VERSION.fullmatch(version):
        raise ValueError(f"version must look like 1.2.3, not {version!r}")
    pending = fragments(root)
    if not pending:
        raise ValueError("changelog.d has no fragments to release")
    changelog = root / "CHANGELOG.md"
    text = changelog.read_text()
    if re.search(rf"(?m)^## \[{re.escape(version)}\]", text):
        raise ValueError(f"CHANGELOG.md already has a section for {version}")
    bullets = "\n".join(path.read_text().strip() for path in pending)
    first = re.search(r"(?m)^## ", text)
    at = first.start() if first else len(text)
    changelog.write_text(f"{text[:at].rstrip()}\n\n## [{version}] - {date}\n\n{bullets}\n\n{text[at:]}".rstrip() + "\n")
    for path in pending:
        path.unlink()
    return pending


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    joined = commands.add_parser("release", help="join changelog.d fragments into a new CHANGELOG.md section")
    joined.add_argument("version", help="the new version, such as 0.9.17")
    joined.add_argument("--date", default=datetime.date.today().isoformat(), help="release date, default today")
    commits = commands.add_parser("commits", help="print a section built from conventional-commit subjects")
    commits.add_argument("start", help="exclusive start ref, usually the previous release tag")
    commits.add_argument("end", help="inclusive end ref, e.g. HEAD")
    commits.add_argument("--title", default="[Unreleased]", help='heading text, e.g. "[0.8.0] - 2026-12-01"')
    args = parser.parse_args(argv)
    if args.command == "commits":
        sys.stdout.write(build_section(args.title, commit_subjects(args.start, args.end)))
        return
    try:
        used = release(ROOT, args.version, args.date)
    except ValueError as error:
        sys.exit(f"error: {error}")
    print(f"CHANGELOG.md: added [{args.version}] from {len(used)} fragment(s) and deleted them")


if __name__ == "__main__":
    main()
