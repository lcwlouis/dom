"""Dom's projects: git repos under `<home>/projects/` that builds work on, their manifest, and the receipt rules.

A build is a desktop task on one project (coding-agency design §1). The project folder lives in the home and is
mounted at `/projects` in the owner's desktop containers, never in the self-work or guest ones. Dom's own projects go in
`own/` and the ones the owner asked for in `owner/`; this phase builds only `owner/` projects, and only when the owner
asks.

Each project has a small `dom-project.toml`: its name, a one-line why, the test command, the run command and the port.
Dom's code writes it when the project is created, and a build keeps the copy it started with: the harness checks with
that copy, so an engine that edits the file to make a failing test command pass changes nothing on the receipt.

A receipt (§3) says only what Dom's code checked itself after the engine stopped. `outcome` turns those checks into
`done`, `partial` or `blocked`; it is the one place that decides, and it never says done when a required check failed.

The folder is written by the desktop container, so every read here goes through `workspace.Tree` (no links, one name
per file). Dom's host never runs git on a project: a repo's own config could make git run a program. Everything git is
asked happens inside the container.
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath

from dom.workspace import Tree, WorkspaceError

PROJECTS_DIR = "projects"
MOUNT = "/projects"  # where the owner's desktop sees the folder
OWN, OWNER = "own", "owner"
KINDS = (OWN, OWNER)
MANIFEST = "dom-project.toml"
NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?")
WHY_LIMIT = 200
COMMAND_LIMIT = 500
# The ports a project may serve on, inside the container. Well clear of the sandbox's own services (its API, VNC and
# the browser's debugging port), and the harness refuses a port that already answers before it starts the app.
PORTS = range(3000, 5900)
RESERVED_PORTS = frozenset({4096})  # the sandbox image's own coding-agent port
# What a build must show to be done. Every set includes a commit: no commit, nothing was built.
CHECKS = {
    "build_test": ("built", "tests"),
    "build_run": ("built", "runs"),
    "build_test_run": ("built", "tests", "runs"),
}
CHECK_WORDS = {"build_test": "build and test", "build_run": "build and run", "build_test_run": "build, test and run"}
# Files a change to which is a change to the tests, shown on the receipt so "tests pass" after deleting tests shows.
TEST_PATH = re.compile(
    r"(?:^|/)(?:tests?|__tests__|spec)/|(?:^|/)test_[^/]*$|_test\.[a-z]+$|\.(?:test|spec)\.[a-z]+$|(?:^|/)conftest\.py$",
    re.IGNORECASE,
)
# Folders a project's dependencies or caches live in: not counted toward a project's size and not backed up.
DEPENDENCY_DIRS = frozenset({
    "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".cache", ".next",
})
PROJECT_MB = 200  # per project, dependency folders not counted
TOTAL_MB = 2000  # all projects
MAX_WALK = 200_000
USAGE_TTL = 5.0
SCAN_BYTES = 1_000_000  # a changed file larger than this is not scanned for secrets
SCAN_FILES = 200


class ProjectError(ValueError):
    """A refusal with a sentence fit for the model or the owner."""


@dataclass(frozen=True)
class Manifest:
    name: str
    why: str
    test: str = ""
    run: str = ""
    port: int | None = None

    def as_dict(self) -> dict:
        return asdict(self)


def _line(value: object, field: str, limit: int, *, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ProjectError(f"{field} must be text")
    text = value.strip()
    if "\n" in text or "\r" in text or "\0" in text:
        raise ProjectError(f"{field} must be one line")
    if len(text) > limit:
        raise ProjectError(f"{field} is longer than {limit} characters")
    if required and not text:
        raise ProjectError(f"{field} is required")
    return text


def check_name(name: object) -> str:
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ProjectError("project must be 1 to 40 lowercase letters, digits and hyphens, starting and ending with a letter or digit")
    return name


def check_port(port: object) -> int | None:
    if port is None:
        return None
    if type(port) is not int or port not in PORTS or port in RESERVED_PORTS:
        raise ProjectError(f"port must be a whole number from {PORTS.start} to {PORTS.stop - 1}, but not 4096")
    return port


def manifest_from(values: dict) -> Manifest:
    """A manifest from the fields a build asked for, or ProjectError naming the field that is wrong."""
    manifest = Manifest(
        name=check_name(values.get("name")),
        why=_line(values.get("why"), "why", WHY_LIMIT, required=True),
        test=_line(values.get("test"), "test_command", COMMAND_LIMIT),
        run=_line(values.get("run"), "run_command", COMMAND_LIMIT),
        port=check_port(values.get("port")),
    )
    if manifest.run and manifest.port is None:
        raise ProjectError("a project with a run_command needs a port")
    return manifest


def parse_manifest(text: str) -> Manifest:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        raise ProjectError(f"{MANIFEST} is not valid TOML") from None
    unknown = set(data) - {"name", "why", "test", "run", "port"}
    if unknown:
        raise ProjectError(f"{MANIFEST} has keys it should not: {', '.join(sorted(unknown))}")
    return manifest_from(data)


def render_manifest(manifest: Manifest) -> str:
    # JSON strings are TOML basic strings: the same escapes, double quotes and no raw control characters.
    lines = [
        "# Written by Dom when the project was made. A build checks with the copy it started with.",
        f"name = {json.dumps(manifest.name)}",
        f"why = {json.dumps(manifest.why, ensure_ascii=False)}",
        f"test = {json.dumps(manifest.test, ensure_ascii=False)}",
        f"run = {json.dumps(manifest.run, ensure_ascii=False)}",
    ]
    if manifest.port is not None:
        lines.append(f"port = {manifest.port}")
    return "\n".join(lines) + "\n"


# ---- the folder ------------------------------------------------------------------------------------------------------


def projects_dir(home: Path) -> Path:
    return Path(home) / PROJECTS_DIR


def ensure_projects(home: Path) -> Path:
    """The projects folder with `own/` and `owner/`, created owner-only. A link in its place is refused."""
    folder = projects_dir(home)
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    except FileExistsError:
        pass
    if folder.is_symlink() or not folder.is_dir():
        raise ProjectError("The projects folder must be a regular folder in the home.")
    for kind in KINDS:
        child = folder / kind
        try:
            child.mkdir(mode=0o755, exist_ok=True)
        except FileExistsError:
            pass
        if child.is_symlink() or not child.is_dir():
            raise ProjectError(f"projects/{kind} must be a regular folder.")
    return folder


def tree(home: Path) -> Tree:
    """The dashboard's read-only view of every project."""
    return Tree(ensure_projects(home), writable=False)


def rel(kind: str, name: str) -> str:
    return f"{kind}/{name}"


def container_path(kind: str, name: str, mount: str = MOUNT) -> str:
    return f"{mount.rstrip('/')}/{kind}/{name}"


def read_manifest(home: Path, kind: str, name: str) -> Manifest | None:
    """The project's manifest, None when there is no such project. ProjectError when it exists but is unusable."""
    view = Tree(ensure_projects(home), writable=False)
    try:
        view.list(rel(kind, name))
    except WorkspaceError:
        return None
    try:
        _, data = view.read_bytes(f"{rel(kind, name)}/{MANIFEST}", limit=20_000)
    except WorkspaceError:
        raise ProjectError(f"project {name} has no readable {MANIFEST}") from None
    manifest = parse_manifest(data.decode("utf-8", errors="replace"))
    if manifest.name != name:
        raise ProjectError(f"{MANIFEST} of {name} names another project ({manifest.name})")
    return manifest


def precheck(home: Path, spec: dict) -> None:
    """ProjectError when a build could never start: no such project and nothing to make it from, an unreadable
    manifest, or required checks the project has no command for. Reads only. Blocks: call it through a thread."""
    manifest = read_manifest(home, spec["kind"], spec["name"])
    if manifest is None:
        if not spec.get("create"):
            raise ProjectError(
                f"there is no project {spec['name']} yet: to make it, give why (and test_command, or run_command and port)"
            )
        manifest = Manifest(**spec["create"])
    if problem := missing_checks(manifest, spec["checks"]):
        raise ProjectError(problem)


def prepare(home: Path, spec: dict) -> dict:
    """Make or read the project a build asked for, and return the build's snapshot: the project and the manifest
    copy the harness checks with. Blocks: call it through a thread."""
    kind, name = spec["kind"], spec["name"]
    manifest = read_manifest(home, kind, name)
    created = False
    if manifest is None:
        manifest = manifest_from(spec["create"] or {"name": name})
        _create(ensure_projects(home) / kind, name, render_manifest(manifest).encode())
        created = True
    if problem := missing_checks(manifest, spec["checks"]):
        raise ProjectError(problem)
    return {"kind": kind, "name": name, "checks": spec["checks"], "manifest": manifest.as_dict(), "created": created}


def _create(parent: Path, name: str, manifest: bytes) -> None:
    """A new project folder holding only its manifest, made without following any link the container may have left."""
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            os.mkdir(name, 0o755, dir_fd=fd)
        except FileExistsError:
            raise ProjectError(f"project {name} could not be made: something is already there") from None
        folder = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        try:
            out = os.open(MANIFEST, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=folder)
            with os.fdopen(out, "wb") as handle:
                handle.write(manifest)
        finally:
            os.close(folder)
    finally:
        os.close(fd)


def build_spec(args: dict) -> dict | None:
    """What a `start_desktop_task` call asks to build, checked without touching the disk; None for a plain task.
    ProjectError names the argument that is wrong."""
    name = args.get("project")
    extras = [key for key in ("why", "test_command", "run_command", "port", "checks") if args.get(key) not in (None, "")]
    if name in (None, ""):
        if extras:
            raise ProjectError(f"{extras[0]} only goes with project")
        return None
    check_name(name)
    checks = args.get("checks") or "build_test"
    if checks not in CHECKS:
        raise ProjectError(f"checks must be one of {', '.join(CHECKS)}")
    create = None
    if args.get("why") not in (None, ""):
        create = manifest_from({
            "name": name, "why": args.get("why"), "test": args.get("test_command"), "run": args.get("run_command"),
            "port": args.get("port"),
        }).as_dict()
    return {"kind": OWNER, "name": name, "checks": checks, "create": create}


def check_spec(spec: object) -> dict:
    """A stored build spec (an approval card's body) checked again as `build_spec` made it; ProjectError if it is not."""
    if not isinstance(spec, dict) or spec.get("kind") != OWNER:
        raise ProjectError("a build can only be on one of the owner's projects")
    create = spec.get("create")
    if create is not None and not isinstance(create, dict):
        raise ProjectError("the new project's details are not readable")
    fields = {"project": spec.get("name"), "checks": spec.get("checks")}
    if create:
        fields |= {"why": create.get("why"), "test_command": create.get("test"), "run_command": create.get("run"),
                   "port": create.get("port")}
    checked = build_spec(fields)
    if checked is None:
        raise ProjectError("a build needs a project")
    return checked


def missing_checks(manifest: Manifest, checks: str) -> str | None:
    """Why a build with these required checks could never be done on this project, or None."""
    needed = CHECKS[checks]
    if "tests" in needed and not manifest.test:
        return f"project {manifest.name} has no test command, so a build that must pass tests could never be done; ask for build_run, or make the project with a test_command"
    if "runs" in needed and not (manifest.run and manifest.port):
        return f"project {manifest.name} has no run command and port, so a build that must run could never be done; ask for build_test"
    return None


def spec_detail(spec: dict) -> str:
    """The lines an approval card shows about a build."""
    lines = [f"Project: projects/{spec['kind']}/{spec['name']}", f"Checks: {CHECK_WORDS[spec['checks']]}"]
    if create := spec.get("create"):
        lines.append(f"New project: {create['why']}")
        if create.get("test"):
            lines.append(f"Test command: {create['test']}")
        if create.get("run"):
            lines.append(f"Run command: {create['run']} (port {create['port']})")
    return "\n".join(lines)


# ---- size --------------------------------------------------------------------------------------------------------------


def _used(folder: int) -> tuple[int, int]:
    """Bytes in regular files below an open directory, without links or dependency folders, and the files seen."""
    total = seen = 0
    stack = [os.dup(folder)]
    try:
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as scan:
                    entries = list(scan)
                for entry in entries:
                    seen += 1
                    if seen > MAX_WALK:
                        return total, seen
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISREG(info.st_mode):
                        total += info.st_size
                    elif stat.S_ISDIR(info.st_mode) and entry.name not in DEPENDENCY_DIRS:
                        try:
                            stack.append(os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current))
                        except OSError:
                            continue
            finally:
                os.close(current)
    finally:
        for left in stack:
            os.close(left)
    return total, seen


_measured: dict[str, tuple[float, int, int]] = {}


def size_problem(
    home: Path, kind: str, name: str, *, project_mb: int = PROJECT_MB, total_mb: int = TOTAL_MB, fresh: bool = False,
) -> str | None:
    """Why a build on this project must stop for size (the project or all projects over their caps), or None. The walk
    is reused for a few seconds, so a check between every step stays cheap. Blocks: call it through a thread."""
    key = f"{home}:{kind}/{name}"
    now = time.monotonic()
    hit = _measured.get(key)
    if hit is None or fresh or now - hit[0] >= USAGE_TTL:
        try:
            root = os.open(projects_dir(home), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return None
        try:
            total, seen = _used(root)
            try:
                project = os.open(f"{kind}/{name}", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
            except OSError:
                mine = 0
            else:
                try:
                    mine, _ = _used(project)
                finally:
                    os.close(project)
        finally:
            os.close(root)
        if seen > MAX_WALK:
            total = 1 << 62  # a flood of tiny files counts as over any cap
        hit = (now, mine, total)
        _measured[key] = hit
    _, mine, total = hit
    if mine > project_mb * 1_000_000:
        return f"project {name} is over its {project_mb} MB cap, so the build stopped"
    if total > total_mb * 1_000_000:
        return f"the projects folder is over its {total_mb} MB cap, so the build stopped"
    return None


# ---- receipts --------------------------------------------------------------------------------------------------------


def tests_pass(receipt: dict) -> bool:
    tests = receipt.get("tests")
    return isinstance(tests, dict) and tests.get("exit") == 0 and not tests.get("timed_out")


def runs(receipt: dict) -> bool:
    run = receipt.get("runs")
    status = run.get("status") if isinstance(run, dict) else None
    return type(status) is int and 200 <= status < 400 and bool(run.get("screenshot"))


def passed(receipt: dict) -> dict[str, bool]:
    """Each check as Dom's code saw it."""
    return {"built": receipt.get("built") is True, "tests": tests_pass(receipt), "runs": runs(receipt)}


def outcome(receipt: dict, engine: str | None) -> str:
    """The build's outcome from its checks: done only when every required check passed and the engine itself said done.
    A failed check is partial, or blocked when the engine said it was blocked; the engine's own claim never lifts it."""
    checks = CHECKS.get(receipt.get("checks"), ("built", "tests", "runs"))
    seen = passed(receipt)
    if all(seen[check] for check in checks) and engine == "done":
        return "done"
    return "blocked" if engine == "blocked" else "partial"


def summary(receipt: dict) -> dict:
    """The receipt as the chat model and the claim check see it: facts, no command output."""
    seen = passed(receipt)
    tests = receipt.get("tests")
    run = receipt.get("runs")
    return {
        "project": receipt.get("project"),
        "required": CHECK_WORDS.get(receipt.get("checks"), ""),
        "built": seen["built"],
        "tests": "none" if not isinstance(tests, dict) else "pass" if seen["tests"] else "fail",
        "runs": "none" if not isinstance(run, dict) else "yes" if seen["runs"] else "no",
        "tests_changed": len(receipt.get("tests_changed") or []),
        "outcome": receipt.get("outcome"),
    }


def receipt_lines(receipt: dict, *, names: bool = True) -> list[str]:
    """What Dom's code checked, in its own words, for the owner and Dom's history. No engine words or command output;
    without `names`, no file names either (the engine chose them), only how many."""
    lines = []
    diff = receipt.get("diff") or {}
    if receipt.get("built"):
        lines.append(
            f"Built: commit {str(receipt.get('head') or '')[:10]}, {diff.get('files', 0)} files, "
            f"+{diff.get('insertions', 0)} −{diff.get('deletions', 0)}."
        )
    else:
        lines.append("Built: no. Nothing new was committed.")
    tests = receipt.get("tests")
    if not isinstance(tests, dict):
        lines.append("Tests: not run (the project has no test command)." if not receipt.get("error") else "Tests: not run.")
    elif tests.get("timed_out"):
        lines.append(f"Tests: timed out after {tests.get('seconds', 0):.0f}s.")
    elif tests.get("exit") is None:
        lines.append("Tests: could not be run.")
    else:
        word = "pass" if tests["exit"] == 0 else "fail"
        lines.append(f"Tests: {word} (exit {tests['exit']}, {tests.get('seconds', 0):.0f}s).")
    if changed := receipt.get("tests_changed"):
        if names:
            shown = ", ".join(changed[:5]) + (f" and {len(changed) - 5} more" if len(changed) > 5 else "")
            lines.append(f"Tests changed in this build: {shown}.")
        else:
            lines.append(f"Test files changed in this build: {len(changed)}.")
    if receipt.get("manifest_changed"):
        lines.append(f"The build changed {MANIFEST}; the checks used the copy it started with.")
    run = receipt.get("runs")
    if isinstance(run, dict):
        if runs(receipt):
            lines.append(f"Runs: port {run.get('port')} answered {run.get('status')} and a screenshot was saved.")
        else:
            lines.append(f"Runs: no ({run.get('error') or 'the port did not answer with success'}).")
    if found := receipt.get("secrets"):
        lines.append(f"Secret-like text in {len(found)} changed file(s): check before this leaves the box.")
    if receipt.get("error"):
        lines.append(f"Checks incomplete: {receipt['error']}")
    lines.append("Looks right: not checked by code.")
    return lines


# Words in a reply that claim a check. A claim stands only when the receipt shows that check passed.
CLAIMS = {
    "built": re.compile(r"\b(?:built it|(?:it'?s|it is|the build is) (?:built|done)|build (?:passed|succeeded|worked|is green)|committed (?:it|the change|the fix))\b", re.I),
    "tests": re.compile(r"\b(?:(?:all |the )?tests? (?:all |now )?(?:pass(?:ed|es|ing)?|(?:are|is) (?:green|passing))|all green|green tests)\b", re.I),
    "runs": re.compile(r"\b(?:it runs|it'?s running|(?:the )?app (?:is )?(?:running|up)|(?:it'?s|it is) (?:up|live) on|serving on)\b", re.I),
}
_NEGATION = re.compile(r"\b(?:not|no|never|didn'?t|don'?t|doesn'?t|isn'?t|aren'?t|wasn'?t|weren'?t|won'?t|can'?t|couldn'?t|fail(?:ed|s|ing)?)\b", re.I)


def claimed(text: str) -> set[str]:
    """The checks a sentence claims passed (negated sentences claim nothing)."""
    found = set()
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        if _NEGATION.search(sentence):
            continue
        found |= {check for check, pattern in CLAIMS.items() if pattern.search(sentence)}
    return found


def unbacked(text: str, receipt: dict | None) -> set[str]:
    """The checks a reply claims that this receipt does not back (all of them when there is no receipt)."""
    claims = claimed(text)
    if receipt is None:
        return claims
    seen = passed(receipt)
    return {check for check in claims if not seen[check]}


def summary_backs(text: str, summaries: list[dict]) -> bool | None:
    """Whether some build summary backs every check `text` claims; None when it claims none."""
    claims = claimed(text)
    if not claims:
        return None
    for item in summaries:
        seen = {"built": item.get("built") is True, "tests": item.get("tests") == "pass", "runs": item.get("runs") == "yes"}
        if all(seen[check] for check in claims):
            return True
    return False


def scan_secrets(home: Path, kind: str, name: str, paths: list[str], is_secret) -> list[str]:
    """The changed files whose text `is_secret` flags. Reads through the link-free view; skips what it cannot read.
    Blocks: call it through a thread."""
    view = Tree(ensure_projects(home), writable=False)
    hits = []
    for path in paths[:SCAN_FILES]:
        pure = PurePosixPath(path)
        if pure.is_absolute() or ".." in pure.parts or any(part.startswith(".") for part in pure.parts):
            continue
        try:
            _, data = view.read_bytes(f"{rel(kind, name)}/{path}", limit=SCAN_BYTES)
        except WorkspaceError:
            continue
        if is_secret(data.decode("utf-8", errors="replace")):
            hits.append(path)
    return hits


def receipt_of(row: dict) -> dict | None:
    """A task row's build receipt, or None (not a build, not checked yet, or unreadable)."""
    raw = row.get("receipt_json")
    if not raw:
        return None
    try:
        receipt = json.loads(raw)
    except ValueError:
        return None
    return receipt if isinstance(receipt, dict) else None
