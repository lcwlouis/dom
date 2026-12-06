"""Update the pinned T3 Code package: install beside, back up the state, switch, health-check, roll back on failure.

The work is blocking and runs outside Dom's own service, in the transient user unit `dom-t3-update` (see `launch`),
so a restart of Dom never cuts it short. Every step is written to `<home>/t3-update.json` before it starts. If the
worker dies half way, the next Dom start reads that journal and finishes the rollback (see `recover`).
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import shlex
import secrets
import shutil
import signal
import subprocess
import tarfile
import tempfile
import time
import threading
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic, sleep

import httpx
import tomlkit

from dom import own_code, release, service as dom_service
from dom.acp import ENV_PASSTHROUGH
from dom.config import T3Config, validate_config
from dom.t3 import service
from dom.t3.auth import TOKEN_FILE, command
from dom.t3.client import T3Client, T3Unavailable, read_token
from dom.t3.service import BASE_DIR, UNIT

log = logging.getLogger(__name__)

UNIT_NAME = "dom-t3-update"  # one fixed name: systemd refuses a second unit, so two updates never run at once
STATE = "t3-update.json"
LOCK = "t3-update.lock"
RELEASE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")  # what the daily check installs: no prerelease
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?")
MIN_AGE = timedelta(days=7)  # a release is installed only once it has been out this long
HEALTH_SECONDS = 300
POLL_SECONDS = 5
KEEP_STATES = 2
HEADROOM = 256 * 1024 * 1024  # free space wanted beyond the state itself, for the package and the archive
PENDING_SECONDS = 120  # a launch that no worker has picked up by now is dead
STEPS = ("check", "install", "stop", "backup", "config", "unit", "health", "probe")
STATE_ARCHIVE = "t3-state-*.tar.gz"
STRAY = ".t3-restore"  # folders the restore makes in the home folder


class UpdateError(Exception):
    pass


class UpdateRejected(UpdateError):
    """The new version itself misbehaved: its unit restarted, failed or stopped on its own."""


class Interrupted(BaseException):
    """Ctrl-C, or a hangup or terminate signal, while an update runs by hand. It unwinds into the rollback."""


class UpdateBusy(UpdateError):
    """Another update, or a Dom deploy, is running. It owns the saved state, so this one must not touch it."""


@dataclass(frozen=True)
class Outcome:
    ok: bool
    message: str  # one line, ready to send to the owner
    # "ok"; "rejected" when the new version itself failed its health check or probe; "error" for anything else
    # (npm, disk, backup, systemctl), which says nothing about the release and may work tomorrow.
    kind: str = "error"


def _release(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.match(r"[0-9]+\.[0-9]+\.[0-9]+", version).group().split("."))


def newer(candidate: str, current: str) -> bool:
    return _release(candidate) > _release(current)


def why(exc: BaseException) -> str:
    if isinstance(exc, subprocess.CalledProcessError):
        words = [Path(str(exc.cmd[0])).name, *(str(part) for part in exc.cmd[1:] if not str(part).startswith(("-", "/")))]
        text = f"`{shlex.join(words)}` exited {exc.returncode}"
        tail = (exc.stderr or "").strip().splitlines()
        if tail:
            text += f": {tail[-1]}"
    elif isinstance(exc, UpdateError):
        text = str(exc)
    elif isinstance(exc, (KeyboardInterrupt, Interrupted)):
        text = f"interrupted by {exc}" if str(exc) else "interrupted"
    else:
        text = f"{type(exc).__name__}: {exc}"
    return " ".join(text.split())[:240]


def _run(args: list[str], *, timeout: float, env: dict | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, capture_output=True, text=True, check=True, timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateError(why(exc)) from None


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return _run(["systemctl", "--user", *args], timeout=120)


# ---- the journal and the lock ------------------------------------------------------------------------------------

def read_state(home: Path) -> dict | None:
    try:
        value = json.loads((Path(home) / STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def write_state(home: Path, state: dict) -> None:
    temporary = Path(home) / f".{STATE}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(state, stream)
    os.replace(temporary, Path(home) / STATE)


def clear_state(home: Path, state: dict) -> None:
    """Forget a reported outcome, unless a newer update has replaced it meanwhile."""
    if read_state(home) == state:
        (Path(home) / STATE).unlink(missing_ok=True)


@contextmanager
def _lock(home: Path) -> Iterator[None]:
    with open(Path(home) / LOCK, "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise UpdateBusy("Another T3 Code update is already running.") from None
        yield


def _locked(home: Path) -> bool:
    try:
        with _lock(home):
            return False
    except UpdateBusy:
        return True


def in_progress(home: Path) -> bool:
    """Whether an update is running, or was just launched. A journal left behind by a dead worker is not."""
    state = read_state(home)
    if state is None or state.get("status") == "done":
        return False
    if _locked(home):
        return True
    try:
        age = time.time() - (Path(home) / STATE).stat().st_mtime
    except OSError:
        return False
    return state.get("status") == "pending" and age < PENDING_SECONDS


def interrupted(home: Path) -> bool:
    """A journal whose worker is gone before it finished: `recover` settles it."""
    state = read_state(home)
    return state is not None and state.get("status") != "done" and not in_progress(home)


# ---- choosing a release ------------------------------------------------------------------------------------------

def installed() -> bool:
    """Whether the T3 user unit is on this machine, the same place `dom t3-service` writes it."""
    return (dom_service.user_unit_folder() / UNIT).is_file()


def _node(config: T3Config) -> Path:
    node = Path(config.node).expanduser()
    if not node.is_absolute() or not node.is_file() or not os.access(node, os.X_OK):
        raise UpdateError("Set [t3] node to the absolute path of an executable Node.js binary.")
    return node


def _npm_env(node: Path) -> dict:
    """npm runs with the search path, the home and the locale and nothing else, so no Dom secret is in its environment."""
    env = {key: os.environ[key] for key in ENV_PASSTHROUGH if key in os.environ}
    env["PATH"] = f"{node.parent}{os.pathsep}{env.get('PATH', '')}"
    return env


def release_times(config: T3Config) -> dict[str, datetime]:
    """When each stable t3 release was published, from npm."""
    node = _node(config)
    out = _run([str(node.parent / "npm"), "view", "t3", "time", "--json"], timeout=60, env=_npm_env(node)).stdout
    try:
        data = json.loads(out)
        return {
            version: datetime.fromisoformat(stamp) for version, stamp in data.items()
            if RELEASE.fullmatch(version) and isinstance(stamp, str)
        }
    except (ValueError, AttributeError):
        raise UpdateError("npm did not return t3's release times") from None


def candidates(config: T3Config, now: datetime | None = None) -> tuple[str | None, str | None]:
    """The newest release at least a week old in the running 0.MINOR, and the newest one in any minor. Each is None
    when there is none newer than the version in use."""
    now = now or datetime.now(timezone.utc)
    ready = sorted(
        (version for version, stamp in release_times(config).items()
         if now - stamp >= MIN_AGE and newer(version, config.version)),
        key=_release,
    )
    same = [version for version in ready if _release(version)[:2] == _release(config.version)[:2]]
    return (same[-1] if same else None), (ready[-1] if ready else None)


# ---- the steps ---------------------------------------------------------------------------------------------------

def _state_folder() -> Path:
    return Path.home() / BASE_DIR


def backups_folder() -> Path:
    """Where state archives go: private to the user and outside the Dom home's own backups, which are copied off the
    machine, because T3's state holds sign-ins."""
    data = Path(os.environ.get("XDG_DATA_HOME", ""))
    return (data if data.is_absolute() else Path.home() / ".local" / "share") / "dom" / "t3-backups"


def _files(state: Path) -> Iterator[Path]:
    """What a backup holds: everything but `runtime/`, the staged runtimes the service rebuilds for itself."""
    for folder, names, files in os.walk(state):
        if Path(folder) == state:
            names[:] = [name for name in names if name != "runtime"]
        for name in (*names, *files):
            yield Path(folder) / name


def _check_state() -> None:
    state = _state_folder()
    if not state.is_dir():
        return
    root = state.resolve()
    size = 0
    try:
        for path in _files(state):
            if path.is_symlink():
                if not path.resolve().is_relative_to(root):
                    raise UpdateError(f"{path} links outside ~/.t3-dom, so its state cannot be backed up and restored safely")
            elif path.is_file():
                size += path.stat().st_size
    except OSError:
        raise UpdateError("~/.t3-dom changed while it was being checked; is T3 Code still running?") from None
    need = 2 * size + HEADROOM  # the archive now, and the unpacked copy if it has to be restored
    for folder in (backups_folder(), Path.home()):
        while not folder.exists():
            folder = folder.parent
        free = shutil.disk_usage(folder).free
        if free < need:
            raise UpdateError(f"{folder} has {free // 2**20} MiB free and an update needs {need // 2**20} MiB")


def _cutoff(moment: datetime) -> str:
    """npm's --before date, rounded up to the next whole second so it never falls before the release it names."""
    if moment.microsecond:
        moment = moment.replace(microsecond=0) + timedelta(seconds=1)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def install_package(config: T3Config, version: str, cutoff: datetime) -> None:
    """Install t3 beside the running version. `--before` makes npm resolve everything, dependencies included, as it
    stood at `cutoff`."""
    node = _node(config)
    prefix = Path.home() / ".local" / "t3" / version
    fresh = not prefix.exists()
    args = [
        str(node.parent / "npm"), "install", "--prefix", str(prefix), "--save-exact",
        f"--before={_cutoff(cutoff)}", *(["--ignore-scripts"] if config.ignore_scripts else []),
        f"t3@{version}",
    ]
    try:
        _run(args, timeout=900, env=_npm_env(node))
        service._package_entry(version)
    except BaseException as exc:
        if fresh:
            shutil.rmtree(prefix, ignore_errors=True)
        if isinstance(exc, (UpdateError, ValueError)):
            raise UpdateError(why(exc)) from None
        raise


def backup_state(version: str) -> Path | None:
    """Tar T3's state (`~/.t3-dom`, less `runtime/`) into the private backups folder; None when there is none yet."""
    state = _state_folder()
    if not state.is_dir():
        return None
    folder = backups_folder()
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    archive = folder / f"t3-state-{version}-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.tar.gz"
    partial = archive.with_name(archive.name + ".part")  # an archive only exists once it is whole
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as out, tarfile.open(fileobj=out, mode="w:gz") as tar:
            tar.add(state, arcname=BASE_DIR, filter=lambda info: None if info.name == f"{BASE_DIR}/runtime" else info)
        os.replace(partial, archive)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return archive


def restore_state(archive: Path) -> None:
    """Put a backup back as `~/.t3-dom`, keeping the `runtime/` already there. It is unpacked beside first, so a bad
    archive destroys nothing; the live folder is renamed aside, never deleted, until the restored one is in place; and
    links that leave the folder are refused."""
    base = Path.home()
    live = base / BASE_DIR
    scratch = Path(tempfile.mkdtemp(prefix=f"{STRAY}-", dir=base))
    aside = base / f"{STRAY}-old-{secrets.token_hex(4)}"
    try:
        with tarfile.open(archive) as tar:
            tar.extractall(scratch, filter="data")
        restored = scratch / BASE_DIR
        if not restored.is_dir():
            raise UpdateError(f"{archive.name} holds no T3 state")
        if live.exists():
            os.rename(live, aside)
        try:
            os.replace(restored, live)
        except BaseException:
            if aside.exists():
                os.rename(aside, live)
            raise
        if (aside / "runtime").is_dir() and not (live / "runtime").exists():
            os.replace(aside / "runtime", live / "runtime")
        shutil.rmtree(aside, ignore_errors=True)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def clean_strays() -> None:
    """Remove what a killed restore left in the home folder; if it died after moving the live state aside and before
    putting the restored one in, that state comes back first."""
    base, live = Path.home(), _state_folder()
    for stray in base.glob(f"{STRAY}-*"):
        if stray.name.startswith(f"{STRAY}-old-") and not live.exists():
            os.rename(stray, live)
        else:
            shutil.rmtree(stray, ignore_errors=True)


def set_version(home: Path, version: str) -> None:
    """Write `[t3] version` into config.toml the way the dashboard writes settings: against the file as it was read,
    with the comment beside the value kept, and refused if the file changed meanwhile (tried again a few times)."""
    from fastapi import HTTPException

    from dom.web.model_settings import Snapshot, _snapshot, _write, set_value

    for attempt in range(3):
        try:
            current = _snapshot(home)
            document = tomlkit.parse(current.text)
            set_value(document, ("t3", "version"), version)
            text = tomlkit.dumps(document)
            _write(current, Snapshot(validate_config(home, tomllib.loads(text)), text))
            return
        except HTTPException as exc:
            if attempt == 2:
                raise UpdateError(f"config.toml: {exc.detail}") from None
            sleep(1)


def _install_unit(config: T3Config) -> None:
    service.install(config, yes=True, quiet=True)


def _state() -> tuple[str, int]:
    out = _systemctl("show", UNIT, "--property=ActiveState,NRestarts").stdout
    values = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    return values.get("ActiveState", ""), int(values.get("NRestarts") or 0)


def wait_healthy(config: T3Config, *, transport: httpx.BaseTransport | None = None) -> None:
    """Wait for HTTP 200 from the gateway; it fails at once if the unit restarted or stopped on its own. The first
    start of a new version stages its runtime, which has taken about 2.5 minutes on a Pi."""
    deadline = monotonic() + HEALTH_SECONDS
    url = f"http://127.0.0.1:{config.port}/"
    with httpx.Client(transport=transport, timeout=5, trust_env=False) as http:
        while True:
            state, restarts = _state()
            if restarts or state in {"failed", "inactive"}:
                raise UpdateRejected(f"{UNIT} is {state} after {restarts} restarts")
            try:
                ok = http.get(url).status_code == 200
            except httpx.HTTPError:
                ok = False
            if ok:
                state, restarts = _state()
                if state == "active" and not restarts:
                    return
                raise UpdateRejected(f"{UNIT} is {state} after {restarts} restarts")
            if monotonic() >= deadline:
                raise UpdateError(f"no HTTP 200 from {url} within {HEALTH_SECONDS // 60} minutes")
            sleep(POLL_SECONDS)


def probe(home: Path, config: T3Config) -> None:
    """Dom's own view of the gateway, as `/t3` has it: the CLI's machine list, then one read-only MCP call. The MCP
    call needs a live sign-in and a reachable machine, so without them only the CLI is checked."""
    token_path = home / TOKEN_FILE
    try:
        signed_in = float(read_token(token_path)["expires_at"]) > time.time()
    except (T3Unavailable, KeyError, TypeError, ValueError):
        signed_in = False
    client = T3Client(config.base_url, token_path, ["env", f"T3CODE_HOME={_state_folder()}", *command(config)])
    machines = client.environments()
    reachable = [row["environmentId"] for row in machines if row["status"] == "reachable"]
    if signed_in and reachable:
        client.call("t3_project_list", {"environmentId": reachable[0], "limit": 1})


# ---- disk --------------------------------------------------------------------------------------------------------

def _keep_only(folder: Path, keep: set[str]) -> None:
    for entry in folder.iterdir() if folder.is_dir() else ():
        if entry.is_dir() and not entry.is_symlink() and VERSION.fullmatch(entry.name.removeprefix("v")) \
                and entry.name.removeprefix("v") not in keep:
            shutil.rmtree(entry, ignore_errors=True)


def prune(home: Path, *, keep: set[str], drop: str | None = None) -> None:
    """After a success: keep the packages and staged runtimes of the versions in `keep`, and the last two state
    backups. After a failure: remove what the failed version left (`drop`) and prune the backups. Names that are not
    versions are never touched."""
    try:
        packages, runtimes = Path.home() / ".local" / "t3", _state_folder() / "runtime" / "versions"
        if drop is None:
            _keep_only(packages, keep)
            _keep_only(runtimes, keep)
        else:
            shutil.rmtree(packages / drop, ignore_errors=True)
            for name in (drop, f"v{drop}"):
                shutil.rmtree(runtimes / name, ignore_errors=True)
        for leftover in backups_folder().glob(STATE_ARCHIVE + ".part"):
            leftover.unlink(missing_ok=True)  # a backup that was killed part way
        archives = sorted(
            (path for path in backups_folder().glob(STATE_ARCHIVE) if path.is_file() and not path.is_symlink()),
            key=lambda path: path.stat().st_mtime,
        )
        for old in archives[:-KEEP_STATES]:
            old.unlink(missing_ok=True)
    except OSError:
        log.warning("could not prune old T3 Code versions and backups", exc_info=True)


@contextmanager
def _catching() -> Iterator[None]:
    """For a hand run on the main thread: a hangup or terminate signal (a closed SSH session) unwinds the update into
    its rollback, as Ctrl-C does, in place of killing it with the service stopped."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def interrupt(signum, frame):
        raise Interrupted(signal.Signals(signum).name)

    previous = {number: signal.signal(number, interrupt) for number in (signal.SIGHUP, signal.SIGTERM)}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


@contextmanager
def _shielded() -> Iterator[None]:
    """A rollback is not cut short by a second signal."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {number: signal.signal(number, signal.SIG_IGN) for number in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


# ---- the update --------------------------------------------------------------------------------------------------

def run(
    home: Path, config: T3Config, version: str, *, check: Callable[[Path, T3Config], None] | None = None,
    progress: Callable[[str], None] = lambda _: None, transport: httpx.BaseTransport | None = None,
) -> Outcome:
    """Move the service from `config.version` to `version`, here and now. The outcome is also saved for Dom to report.
    It never raises for a failed update: a failure before the service is touched changes nothing, and a failure after
    it puts back the old state, version and unit."""
    home = Path(home)
    if release.in_progress(home):
        return Outcome(False, "A Dom update is running. Try again once it has finished.", "busy")
    if interrupted(home):
        return Outcome(False, "An earlier T3 Code update was interrupted and has not been rolled back yet. "
                              "Dom settles it at his next check or start, and `dom t3-update` does first.", "busy")
    try:
        with _lock(home), _catching():
            state = {"status": "running", "old": config.version, "new": version, "step": "", "archive": None}
            outcome = _update(home, config, version, state, check, progress, transport)
            write_state(home, {**state, "status": "done", "ok": outcome.ok, "kind": outcome.kind,
                               "message": outcome.message})
    except UpdateBusy as exc:
        return Outcome(False, str(exc), "busy")  # the update that holds the lock reports; this one saves nothing
    return outcome


def _update(home, config, version, state, check, progress, transport) -> Outcome:
    old = config.version
    failed = f"T3 Code bridge update {old} → {version} failed"

    def mark(step: str, **extra) -> None:
        state.update(step=step, **extra)
        write_state(home, state)

    try:
        mark("check")
        progress(f"Checking t3@{version} and the free space")
        published = release_times(config).get(version)
        if published is None:
            raise UpdateError(f"npm has no stable release t3@{version}")
        _check_state()
        mark("install")
        progress(f"Installing t3@{version}")
        install_package(config, version, max(published, datetime.now(timezone.utc) - MIN_AGE))
    except BaseException as exc:  # a signal or Ctrl-C too: nothing has been stopped yet
        return Outcome(False, f"{failed} ({why(exc)}); nothing was changed.", "error")
    new = config.model_copy(update={"version": version})
    try:
        mark("stop")
        progress("Stopping t3.service and backing up ~/.t3-dom")
        _systemctl("stop", UNIT)
        mark("backup")
        archive = backup_state(old)
        mark("config", archive=str(archive) if archive else None)
        progress(f"Switching to {version}")
        set_version(home, version)
        mark("unit")
        _install_unit(new)
        mark("health")
        progress("Waiting for the gateway (the first start can take a few minutes)")
        wait_healthy(new, transport=transport)
        mark("probe")
        progress("Checking that Dom can still read from it")
        (check or probe)(home, new)
    except BaseException as exc:  # Ctrl-C, a hangup or a terminate signal leave the service stopped: roll back too
        progress(f"Failed: {why(exc)}. Rolling back to {old}")
        rejected = isinstance(exc, UpdateRejected) or (isinstance(exc, Exception) and state["step"] == "probe")
        return _roll_back(home, config, state, f"{failed} ({why(exc)})", transport, rejected=rejected)
    prune(home, keep={old, version})
    return Outcome(True, f"T3 Code bridge updated {old} → {version}", "ok")


def _roll_back(home: Path, old: T3Config, state: dict, failed: str, transport, *, rejected: bool = False) -> Outcome:
    with _shielded():
        return _undo(home, old, state, failed, transport, rejected)


def _undo(home: Path, old: T3Config, state: dict, failed: str, transport, rejected: bool) -> Outcome:
    """Undo the steps that ran, each on its own so one failing does not stop the rest, and end by starting the old unit
    whatever happened. The release is blamed (`rejected`, so never tried again) only when its own unit restarted or
    failed, or Dom could not read from it; a slow start or an interrupted worker says nothing about it."""
    reached = STEPS.index(state["step"]) if state.get("step") in STEPS else 0
    archive = Path(state["archive"]) if state.get("archive") else None
    started = reached >= STEPS.index("unit")  # the new version may have run, and migrated the state
    errors: list[str] = []

    def attempt(label: str, step: Callable[[], object]) -> None:
        try:
            step()
        except Exception as exc:
            errors.append(f"{label}: {why(exc)}")

    if started:
        attempt("stop", lambda: _systemctl("stop", UNIT))
        if archive is not None:
            attempt("restore the state", lambda: restore_state(archive))
    if reached >= STEPS.index("config"):
        attempt("restore [t3] version", lambda: set_version(home, old.version))
    if started:
        attempt("reinstall the unit", lambda: _install_unit(old))
    attempt("start the service", lambda: _systemctl("start", UNIT))
    attempt("check the service", lambda: wait_healthy(old, transport=transport))
    prune(home, keep=set(), drop=state["new"])
    kind = "rejected" if rejected else "error"
    if not errors:
        return Outcome(False, f"{failed}; rolled back to {old.version}.", kind)
    kept = f" Its state backup is {archive}." if archive is not None else ""
    return Outcome(False, f"{failed}. Rolling back to {old.version} hit problems: {'; '.join(errors)}. "
                          f"The bridge may be down.{kept}", kind)


def recover(home: Path, config: T3Config, *, transport: httpx.BaseTransport | None = None) -> Outcome | None:
    """Settle an update whose worker died: put the old version back from the journal and save the outcome. None when
    there is nothing to settle or a worker still holds the lock."""
    home = Path(home)
    try:
        with _lock(home):
            clean_strays()
            state = read_state(home)
            if state is None or state.get("status") == "done":
                return None
            old, new = str(state.get("old")), str(state.get("new"))
            if state.get("step") in ("", "check", "install"):
                outcome = Outcome(False, f"T3 Code bridge update {old} → {new} was interrupted before it changed "
                                         "anything.", "error")
            else:
                outcome = _roll_back(
                    home, config.model_copy(update={"version": old}), state,
                    f"T3 Code bridge update {old} → {new} was interrupted", transport,
                )
            write_state(home, {**state, "status": "done", "ok": False, "kind": outcome.kind,
                               "message": outcome.message})
            return outcome
    except UpdateBusy:
        return None


def launch(home: Path, config: T3Config, version: str, *, python: Path | None = None) -> None:
    """Start `dom t3-update --yes` in the transient user unit `dom-t3-update`, outside Dom's own service (the pattern
    of `release.launch`). The fixed unit name and the update's lock keep a second one from starting."""
    home = Path(home)
    if in_progress(home) or release.in_progress(home):
        raise UpdateBusy("An update is already running.")
    if interrupted(home):
        raise UpdateBusy("An earlier update was interrupted and has not been rolled back yet.")
    base = own_code.installed_base()
    python = python or base / ".venv" / "bin" / "python"
    write_state(home, {"status": "pending", "old": config.version, "new": version, "step": "", "archive": None})
    command_line = [
        "systemd-run", "--user", f"--unit={UNIT_NAME}", "--collect", "--quiet", f"--working-directory={base}",
        "--", str(python), "-m", "dom", "t3-update", str(home), "--version", version, "--yes",
    ]
    try:
        result = subprocess.run(command_line, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        (home / STATE).unlink(missing_ok=True)
        raise UpdateError(f"Could not start the update ({type(exc).__name__}).") from None
    if result.returncode:
        (home / STATE).unlink(missing_ok=True)
        busy = "already" in result.stderr or "exists" in result.stderr
        if busy:
            raise UpdateBusy("An update is already running.")
        raise UpdateError(f"Could not start the update: {result.stderr.strip()[:300]}")
