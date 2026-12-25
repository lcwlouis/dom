"""A bench run's folder (spec §11.1): one 0700 folder per run under the root, holding `manifest.json` (rewritten in place
as the run goes), and one 0600 file per captured sample, `calls/<case>/<sample>.jsonl` and
`outcomes/<case>/<sample>.json`, each written once. The folder rules are `dom.fsutil`'s: never inside a git work tree,
iCloud or a folder others can read, and kept out of Time Machine.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dom import fsutil

DEFAULT_ROOT = Path("~/.local/share/dom-bench")
MANIFEST = "manifest.json"
_SLUG = re.compile(r"[^a-z0-9]+")


def stamp(at: datetime | None = None) -> str:
    return (at or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def sample_order(name: str) -> tuple[int, int]:
    """Sort key of a sample name `<repeat>-<sample>`."""
    repeat, _, sample = name.partition("-")
    return int(repeat), int(sample or 0)


def new_run(root: Path, label: str, *, at: datetime | None = None) -> Path:
    """A new run folder `<UTC stamp>-<label slug>` under `root` (made private and kept out of backups)."""
    root = fsutil.prepare(Path(root))
    fsutil.exclude_from_backups(root)
    name = f"{stamp(at)}-{_SLUG.sub('-', label.lower()).strip('-')[:40] or 'run'}"
    for suffix in ("", *(f"-{n}" for n in range(2, 100))):
        run = root / f"{name}{suffix}"
        try:
            run.mkdir(mode=0o700)
        except FileExistsError:
            continue
        return run
    raise FileExistsError(f"too many runs named {name}")


def write_calls(run: Path, case_id: str, sample: str, calls: list[dict]) -> Path:
    path = fsutil.private_tree(run, "calls", case_id) / f"{sample}.jsonl"
    fsutil.write_private(path, "".join(json.dumps(call) + "\n" for call in calls).encode())
    return path


def write_outcome(run: Path, case_id: str, sample: str, outcome: dict) -> Path:
    path = fsutil.private_tree(run, "outcomes", case_id) / f"{sample}.json"
    fsutil.write_private_json(path, outcome)
    return path


def start_manifest(run: Path, **fields: Any) -> dict:
    """The manifest, written before the first call: status `running` until `finish_manifest`."""
    manifest = {**fields, "status": "running", "reason": None, "started": stamp(), "ended": None}
    _write(run, manifest)
    return manifest


def update_manifest(run: Path, **fields: Any) -> dict:
    manifest = {**read_manifest(run), **fields}
    _write(run, manifest)
    return manifest


def finish_manifest(run: Path, status: str, reason: str | None = None) -> dict:
    """`complete`, or `incomplete` with the reason (interrupted, bench-bug, ...): `compare` reads only complete runs."""
    if status not in ("complete", "incomplete"):
        raise ValueError(f"a run finishes complete or incomplete, not {status!r}")
    return update_manifest(run, status=status, reason=reason, ended=stamp())


def read_manifest(run: Path) -> dict:
    return json.loads((Path(run) / MANIFEST).read_text())


def read_run(run: Path) -> dict:
    """Everything a run captured: `{manifest, calls: {case: {sample: [call]}}, outcomes: {case: {sample: outcome}}}`."""
    run = Path(run)
    found: dict[str, Any] = {"manifest": read_manifest(run), "calls": {}, "outcomes": {}}
    for path in sorted(run.glob("calls/*/*.jsonl")):
        lines = path.read_text().splitlines()
        found["calls"].setdefault(path.parent.name, {})[path.stem] = [json.loads(line) for line in lines if line]
    for path in sorted(run.glob("outcomes/*/*.json")):
        found["outcomes"].setdefault(path.parent.name, {})[path.stem] = json.loads(path.read_text())
    return found


def _write(run: Path, manifest: dict) -> None:
    fsutil.replace_private(Path(run) / MANIFEST, json.dumps(manifest, indent=2).encode())
