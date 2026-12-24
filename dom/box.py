"""The box the file readers run in (dom/workspace.py): Bubblewrap on a Linux host that has it, else a plain process.

A file reader parses whatever a chat sent. In the box it has no network, no environment, no capabilities and sees only
the Python runtime, the installed libraries and its own script: not the workspace, the home, a key or the database. The
file goes in on stdin and the result comes out on stdout, so nothing else needs to be there.

The plugin runner (dom/plugins/runner.py) takes its system folders from here too.
"""

from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path

log = logging.getLogger(__name__)

BWRAP = "/usr/bin/bwrap"
TMP_BYTES = 16 * 1024 * 1024
PROBE_SECONDS = 20
# -S and the paths by hand: the real interpreter, not the environment's link to it, is what is mounted.
_BOOTSTRAP = (
    "import runpy, sys; sys.path.extend(sys.argv.pop(1).split(':')); sys.argv.pop(0); "
    "runpy.run_path(sys.argv[0], run_name='__main__')"
)
_PROBE = Path(__file__).with_name("word_worker.py")  # `probe` imports every library a reader needs
_boxed: dict[str, bool] = {}  # by bwrap path: asked once, remembered for as long as Dom runs


def system_mounts() -> list[Path]:
    """The folders a Python process needs from the system, to mount read-only."""
    prefix = Path(sys.base_prefix).resolve()
    # Debian's loader can use /lib or /lib64, including on merged-/usr installations.
    # Alternatives may be symlink targets. The rest of /etc stays outside.
    mounts = [Path("/usr"), Path("/lib")]
    mounts += [path for path in map(Path, ("/lib64", "/bin", "/etc/alternatives")) if path.exists()]
    if not any(prefix.is_relative_to(path.resolve()) for path in mounts):
        mounts.append(prefix)
    return mounts


def plain_command(script: Path, args: tuple[str, ...]) -> list[str]:
    return [sys.executable, "-I", str(script), *args]


def box_command(script: Path, args: tuple[str, ...], *, bwrap: str = BWRAP) -> list[str]:
    """`script` in the box. Raises OSError when what it needs would bring a person's home folder in with it."""
    libraries = [path for path in sys.path if path.endswith(("site-packages", "dist-packages")) and Path(path).is_dir()]
    mounts = system_mounts()
    mounts += [Path(path) for path in libraries if not any(Path(path).resolve().is_relative_to(m.resolve()) for m in mounts)]
    for mount in mounts:
        real = mount.resolve()
        if real == Path("/") or Path.home().resolve().is_relative_to(real):
            raise OSError(f"{mount} holds a home folder")
    command = [bwrap, "--unshare-all", "--unshare-user", "--unshare-cgroup", "--die-with-parent", "--new-session",
               "--clearenv", "--setenv", "PATH", "/usr/bin:/bin"]
    for mount in mounts:
        command += ["--ro-bind", str(mount), str(mount)]
    return command + [
        "--ro-bind", str(script), "/box/worker.py", "--size", str(TMP_BYTES), "--tmpfs", "/tmp", "--proc", "/proc",
        "--dev", "/dev", "--chdir", "/tmp", "--disable-userns", "--cap-drop", "ALL", "--",
        str(Path(sys.executable).resolve()), "-I", "-S", "-B", "-c", _BOOTSTRAP, ":".join(libraries), "/box/worker.py",
        *args,
    ]


def boxed(bwrap: str = BWRAP, *, fresh: bool = False) -> bool:
    """Whether readers can run in the box here, tried once, or again with `fresh`. Blocks: call it through a thread from
    the event loop."""
    if (known := _boxed.get(bwrap)) is not None and not fresh:
        return known
    works = False
    if sys.platform == "linux" and Path(bwrap).is_file():
        try:
            done = subprocess.run(
                box_command(_PROBE, ("probe",), bwrap=bwrap), env={}, capture_output=True, timeout=PROBE_SECONDS,
            )
            works = done.returncode == 0
            if not works:
                log.warning("file readers run without Bubblewrap: it ended with %s (%s)", done.returncode,
                            done.stderr.decode("utf-8", "replace").strip()[:300])
        except (OSError, subprocess.SubprocessError) as error:
            log.warning("file readers run without Bubblewrap (%s)", error)
    _boxed[bwrap] = works
    return works


def describe() -> str:
    """For `dom doctor`: which of the two is used."""
    if boxed():
        return "Documents are read inside Bubblewrap, with no network and no sight of your files."
    return "Documents are read in a separate process with memory and time limits (no working Bubblewrap here)."
