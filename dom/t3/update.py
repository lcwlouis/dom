"""Update the pinned T3 Code package: install beside, back up the state, switch, health-check, roll back on failure.

Blocking on purpose: `dom t3-update` runs it in the foreground and the owner-DM bridge runs it in a thread.
"""

from __future__ import annotations

import contextlib
import io
import logging
import os
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic, sleep, time

import httpx
import tomlkit

from dom import service as dom_service
from dom.config import T3Config, validate_config
from dom.t3 import service
from dom.t3.auth import TOKEN_FILE, command
from dom.t3.client import T3Client, T3Unavailable, read_token
from dom.t3.service import BASE_DIR, UNIT

log = logging.getLogger(__name__)

RELEASE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")  # what the daily check installs: no prerelease
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?")
HEALTH_SECONDS = 300
POLL_SECONDS = 5
KEEP_STATES = 2
STATE_ARCHIVE = "t3-state-*.tar.gz"


class UpdateError(Exception):
    pass


@dataclass(frozen=True)
class Outcome:
    ok: bool
    message: str  # one line, ready to send to the owner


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


def _node(config: T3Config) -> Path:
    node = Path(config.node).expanduser()
    if not node.is_absolute() or not node.is_file() or not os.access(node, os.X_OK):
        raise UpdateError("Set [t3] node to the absolute path of an executable Node.js binary.")
    return node


def _node_env(node: Path) -> dict:
    return {**os.environ, "PATH": f"{node.parent}{os.pathsep}{os.environ.get('PATH', '')}"}


def latest_version(config: T3Config) -> str | None:
    """The release npm calls latest, or None when it is a prerelease."""
    node = _node(config)
    result = _run([str(node.parent / "npm"), "view", "t3", "version"], timeout=60, env=_node_env(node))
    version = result.stdout.strip()
    return version if RELEASE.fullmatch(version) else None


def installed() -> bool:
    """Whether the T3 user unit is on this machine, the same place `dom t3-service` writes it."""
    return (dom_service.user_unit_folder() / UNIT).is_file()


def install_package(config: T3Config, version: str) -> None:
    node = _node(config)
    prefix = Path.home() / ".local" / "t3" / version
    fresh = not prefix.exists()
    try:
        _run(
            [str(node.parent / "npm"), "install", "--prefix", str(prefix), "--save-exact", f"t3@{version}"],
            timeout=900, env=_node_env(node),
        )
        service._package_entry(version)
    except (UpdateError, ValueError) as exc:
        if fresh:
            shutil.rmtree(prefix, ignore_errors=True)
        raise UpdateError(why(exc)) from None


def backup_state(home: Path, version: str) -> Path | None:
    """Tar T3's state (`~/.t3-dom`) into the home's backups folder; None when there is none yet."""
    state = Path.home() / BASE_DIR
    if not state.is_dir():
        return None
    folder = home.resolve().parent / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    archive = folder / f"t3-state-{version}-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.tar.gz"
    fd = os.open(archive, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as out, tarfile.open(fileobj=out, mode="w:gz") as tar:
            tar.add(state, arcname=BASE_DIR)
    except BaseException:
        archive.unlink(missing_ok=True)
        raise
    return archive


def restore_state(archive: Path) -> None:
    """Put a backup back as `~/.t3-dom`. It is unpacked beside first, so a bad archive destroys nothing."""
    base = Path.home()
    scratch = Path(tempfile.mkdtemp(prefix=".t3-restore-", dir=base))
    try:
        with tarfile.open(archive) as tar:
            tar.extractall(scratch, filter="data")
        restored = scratch / BASE_DIR
        if not restored.is_dir():
            raise UpdateError(f"{archive.name} holds no T3 state")
        shutil.rmtree(base / BASE_DIR, ignore_errors=True)
        os.replace(restored, base / BASE_DIR)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def set_version(home: Path, version: str) -> None:
    """Write `[t3] version` into config.toml, keeping the rest of the file, and check the result still loads."""
    from dom.web.model_settings import set_value  # the dashboard's config writer: it keeps the comment beside a value

    path = home / "config.toml"
    document = tomlkit.parse(path.read_text(encoding="utf-8"))
    set_value(document, ("t3", "version"), version)
    text = tomlkit.dumps(document)
    validate_config(home, tomllib.loads(text))
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=home, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(text)
            stream.close()
            os.chmod(temporary, path.stat().st_mode & 0o777)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def _install_unit(config: T3Config) -> None:
    with contextlib.redirect_stdout(io.StringIO()):
        service.install(config, yes=True)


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
                raise UpdateError(f"{UNIT} is {state} after {restarts} restarts")
            try:
                ok = http.get(url).status_code == 200
            except httpx.HTTPError:
                ok = False
            if ok:
                state, restarts = _state()
                if state == "active" and not restarts:
                    return
                raise UpdateError(f"{UNIT} is {state} after {restarts} restarts")
            if monotonic() >= deadline:
                raise UpdateError(f"no HTTP 200 from {url} within {HEALTH_SECONDS // 60} minutes")
            sleep(POLL_SECONDS)


def probe(home: Path, config: T3Config) -> None:
    """Dom's own view of the gateway, as `/t3` has it: the CLI's machine list, then one read-only MCP call. The MCP
    call needs a live sign-in and a reachable machine, so without them only the CLI is checked."""
    token_path = home / TOKEN_FILE
    try:
        signed_in = float(read_token(token_path)["expires_at"]) > time()
    except (T3Unavailable, KeyError, TypeError, ValueError):
        signed_in = False
    client = T3Client(config.base_url, token_path, ["env", f"T3CODE_HOME={Path.home() / BASE_DIR}", *command(config)])
    machines = client.environments()
    reachable = [row["environmentId"] for row in machines if row["status"] == "reachable"]
    if signed_in and reachable:
        client.call("t3_project_list", {"environmentId": reachable[0], "limit": 1})


def prune(home: Path, keep: set[str]) -> None:
    """Keep the two versions in `keep` and the last two state backups."""
    try:
        root = Path.home() / ".local" / "t3"
        for folder in root.iterdir():
            if (folder.is_dir() and not folder.is_symlink() and folder.name not in keep
                    and VERSION.fullmatch(folder.name)):
                shutil.rmtree(folder, ignore_errors=True)
        archives = sorted(
            (path for path in (home.resolve().parent / "backups").glob(STATE_ARCHIVE)
             if path.is_file() and not path.is_symlink()),
            key=lambda path: path.stat().st_mtime,
        )
        for old in archives[:-KEEP_STATES]:
            old.unlink(missing_ok=True)
    except OSError:
        log.warning("could not prune old T3 Code versions and backups", exc_info=True)


def update(
    home: Path, config: T3Config, version: str, *, check: Callable[[Path, T3Config], None] | None = None,
    progress: Callable[[str], None] = lambda _: None, transport: httpx.BaseTransport | None = None,
) -> Outcome:
    """Move the service from `config.version` to `version`. It never raises for a failed update: a failure before the
    service is touched changes nothing, and a failure after it restores the old version, its state and its unit."""
    old = config.version
    failed = f"T3 Code bridge update {old} → {version} failed"
    progress(f"Installing t3@{version}")
    try:
        install_package(config, version)
    except UpdateError as exc:
        return Outcome(False, f"{failed} ({exc}); nothing was changed.")
    archive = None
    try:
        progress("Stopping t3.service and backing up ~/.t3-dom")
        _systemctl("stop", UNIT)
        archive = backup_state(home, old)
        progress(f"Switching to {version}")
        set_version(home, version)
        new = config.model_copy(update={"version": version})
        _install_unit(new)
        progress("Waiting for the gateway (the first start can take a few minutes)")
        wait_healthy(new, transport=transport)
        progress("Checking that Dom can still read from it")
        (check or probe)(home, new)
    except Exception as exc:
        progress(f"Failed: {why(exc)}. Rolling back to {old}")
        return _roll_back(home, config, archive, f"{failed} ({why(exc)})", transport)
    prune(home, {old, version})
    return Outcome(True, f"T3 Code bridge updated {old} → {version}")


def _roll_back(home: Path, old: T3Config, archive: Path | None, failed: str, transport) -> Outcome:
    try:
        with contextlib.suppress(UpdateError):
            _systemctl("stop", UNIT)
        if archive is not None:
            restore_state(archive)
        set_version(home, old.version)
        _install_unit(old)
        wait_healthy(old, transport=transport)
    except Exception as exc:
        kept = f" Its state backup is {archive}." if archive is not None else ""
        return Outcome(False, f"{failed} and the rollback to {old.version} failed too ({why(exc)}). "
                              f"The bridge may be down.{kept}")
    return Outcome(False, f"{failed}; rolled back to {old.version}.")
