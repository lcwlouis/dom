"""The desktop image's font index, kept between starts.

Chromium in the image needs a newer index format than the one the image ships, so without this every start reads every
font (870 MB) and writes a 4 MB index that goes with the container. On a Raspberry Pi's memory card that is over half of
what a start reads. The index holds only facts about the image's own fonts. It is made once per image, in a throwaway
container with no network that no task ever used, and every desktop gets it read-only."""

from __future__ import annotations

import io
import json
import logging
import re
import shutil
import tarfile
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)
FOLDER = "desktop-fonts"  # in DOM_HOME, with one folder for each image; made again when missing, so in no backup
TARGET = "/home/gem/.fontconfig"  # an index folder /etc/fonts/fonts.conf already names, and one nothing else writes to
IMAGE_ID = re.compile(r"sha256:([0-9a-f]{64})")
INDEX_FILE = re.compile(r"(?:\./)?([0-9a-f]{32}-[a-z0-9]+\.cache-[0-9]+)")
SIZE_LIMIT = 64_000_000
MAKE = (
    "mkdir -p /tmp/home && timeout 240 /opt/browser/chrome --headless --disable-gpu --user-data-dir=/tmp/profile "
    "--dump-dom 'data:text/html,<p>fonts</p>' >/dev/null 2>&1 && tar -C /tmp/home/fontconfig -c ."
)


def image_key(inspected: bytes) -> str | None:
    """What names the image's index: the image's own id, from `docker image inspect`. None when it can't be read."""
    try:
        found = IMAGE_ID.fullmatch(json.loads(inspected)[0]["Id"])
    except (ValueError, LookupError, TypeError):
        return None
    return found and found[1][:16]


def folder(home: Path, key: str) -> Path:
    return home.resolve() / FOLDER / key


def mount(home: Path, key: str | None) -> tuple[str, ...]:
    """The `docker run` arguments that give a desktop the kept index, or none while there is none."""
    if key is None or not (kept := folder(home, key)).is_dir():
        return ()
    return ("-v", f"{kept}:{TARGET}:ro")


def make_command(image: str, seccomp: Path) -> tuple[str, ...]:
    """Chromium shows one empty page, which makes it index every font; the index comes back as a tar on stdout.
    SYS_CHROOT is for Chromium's own sandbox, as in the desktop."""
    return (
        "run", "--rm", "--pull=never", "--network", "none", "--read-only", "--tmpfs", "/tmp:rw,mode=1777,size=64m",
        "--memory", "512m", "--memory-swap", "512m", "--cpus", "1", "--pids-limit", "256",
        "--security-opt", "no-new-privileges", "--security-opt", f"seccomp={seccomp}",
        "--cap-drop", "ALL", "--cap-add", "SYS_CHROOT", "--user", "1000:1000",
        "-e", "HOME=/tmp/home", "-e", "XDG_CACHE_HOME=/tmp/home", "--entrypoint", "sh", image, "-c", MAKE,
    )


def keep(home: Path, key: str, archive: bytes) -> int:
    """Save the index under the image's key and drop the ones of earlier images. Returns how many files it has.
    The folder appears complete or not at all. Raises OSError or tarfile.TarError when it can't be kept."""
    target = folder(home, key)
    target.parent.mkdir(mode=0o755, exist_ok=True)
    new = Path(tempfile.mkdtemp(prefix=".new-", dir=target.parent))
    try:
        count = size = 0
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            for member in tar:
                name = INDEX_FILE.fullmatch(member.name)
                if name is None or not member.isreg():
                    continue
                size += member.size
                if size > SIZE_LIMIT:
                    raise tarfile.TarError("the font index is too large")
                path = new / name[1]
                path.write_bytes(tar.extractfile(member).read())
                path.chmod(0o644)  # the desktop's user reads it, whatever Dom's umask
                count += 1
        if not count:
            raise tarfile.TarError("the font index is empty")
        new.chmod(0o755)
        if not target.exists():
            new.rename(target)
    finally:
        shutil.rmtree(new, ignore_errors=True)
    for old in target.parent.iterdir():
        if old != target and re.fullmatch(r"[0-9a-f]{16}", old.name):
            shutil.rmtree(old, ignore_errors=True)
    return count
