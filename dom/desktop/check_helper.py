"""Runs in a fresh check container that Dom's own code starts for one build's checks (dom/desktop/checks.py).

Dom runs it as `/usr/bin/python3 -I -c <this file> <request JSON>`, so nothing on a PATH, in a user site or in the
environment chooses the interpreter or what it imports. The container comes from the sandbox image by its id, with no
network but loopback, no capabilities (the probe keeps SYS_CHROOT, for the browser's own sandbox), a read-only root and
an empty /tmp, and is removed afterwards. Nothing in it comes from the build's desktop container.

Each action runs in its own container:
- `inspect` gets the project read-only at `src` (Dom's copy on the host, after the build left the desktop). It reads
  the commit to check and what changed since the build began from git's objects alone, through an empty git folder of
  its own (no repo config, hook, filter or attribute is read), checks each object against its id, and prints one JSON
  line followed by a tar of the commit's files. No project code runs.
- `test` and `serve` get only that tar, on stdin. They write the files to /tmp, print one "ready" line, and then
  become the project's command. A plugin project's `test` also gets `lib` (Dom's `_dom` and `domtest`), written
  read-only beside the project and put on the tests' PYTHONPATH. From then on nothing this file prints is read: Dom
  takes the test result from the container's exit code, which Docker reports, and the project's output only as the
  tail it shows.
- `probe` runs in a container that shares only the app container's loopback (its own processes, files and /proc).
  It asks the app's port for / without following a redirect (only a 2xx page counts) and takes a screenshot with a
  headless browser, its own sandbox on. No project code runs in it, so its JSON line is Dom's.

Standard library only (the image's Python 3.10).
"""

import base64
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request

PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
TAIL = 3000
EXPORT_BYTES = 200_000_000  # a commit whose files are larger than this is not checked
EXPORT_FILES = 50_000
WALK_LIMIT = 200_000  # entries looked at when counting what the build left outside the commit
SHOT_BYTES = 5_000_000
SHOT_SECONDS = 45
# A path the harness hashes for "tests changed" (the same rule as dom/projects.py TEST_PATH).
TEST_PATH = re.compile(
    r"(?:^|/)(?:tests?|__tests__|spec)/|(?:^|/)test_[^/]*$|_test\.[a-z]+$|\.(?:test|spec)\.[a-z]+$|(?:^|/)conftest\.py$",
    re.IGNORECASE,
)
SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
MANIFEST = "dom-project.toml"  # dom.projects.MANIFEST: this file runs alone in the check container


class Failed(Exception):
    """The check cannot go on; the argument is the fixed key the receipt shows (dom/projects.py CHECK_ERRORS)."""


def base_env(home):
    return {"PATH": PATH, "HOME": home, "LANG": "C.UTF-8", "TERM": "dumb", "TMPDIR": os.path.dirname(home)}


def command_env(home, extra=None):
    """The project's commands get a fresh, empty home, with every per-user config source pointed inside it at nothing
    (npm's user and global config each at its own missing file: npm refuses one file loaded as both)."""
    return {
        **base_env(home), "CI": "1",
        "XDG_CONFIG_HOME": os.path.join(home, ".config"), "XDG_DATA_HOME": os.path.join(home, ".local/share"),
        "XDG_CACHE_HOME": os.path.join(home, ".cache"), "XDG_STATE_HOME": os.path.join(home, ".local/state"),
        "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PIP_CONFIG_FILE": os.devnull,
        "npm_config_userconfig": os.path.join(home, ".dom-no-npmrc"),
        "npm_config_globalconfig": os.path.join(home, ".dom-no-global-npmrc"),
        "npm_config_update_notifier": "false", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        **(extra or {}),
    }


def make_home(work):
    home = os.path.join(work, "home")
    for folder in (".config", ".local/share", ".cache", ".local/state"):
        os.makedirs(os.path.join(home, folder), 0o700, exist_ok=True)
    return home


def tail(data):
    text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data
    return text[-TAIL:]


def safe_parts(path):
    parts = path.split("/")
    if not path or path.startswith("/") or any(part in ("", ".", "..") or part.lower() == ".git" for part in parts):
        return None
    return parts


# ---- inspect ---------------------------------------------------------------------------------------------------------


def git_env(work, objects):
    """git with an empty git folder of its own and the project's objects borrowed: no repo config, hook, attribute,
    filter or driver of the project is ever read, and no system or global config either."""
    return {**base_env(os.path.join(work, "home")), "GIT_DIR": os.path.join(work, "git"), "GIT_OBJECT_DIRECTORY": objects,
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0", "GIT_ATTR_NOSYSTEM": "1"}


def git(env, *args, data=None):
    done = subprocess.run(["git", "--no-pager", *args], input=data, capture_output=True, env=env, timeout=120)
    return done


def blob_id(data, sha):
    return (hashlib.sha256 if len(sha) == 64 else hashlib.sha1)(b"blob %d\0" % len(data) + data).hexdigest()


def tree_of(env, head):
    """The commit's regular files: {path: (mode, id)}, and how many entries were left out (links, submodules, paths
    no folder could hold)."""
    listing = git(env, "ls-tree", "-r", "-z", "--full-tree", head)
    if listing.returncode:
        raise Failed("export")
    entries, skipped = {}, 0
    for item in listing.stdout.split(b"\0"):
        if not item:
            continue
        meta, _, raw_path = item.partition(b"\t")
        mode, kind, sha = meta.decode().split()
        path = raw_path.decode("utf-8", errors="surrogateescape")
        if kind != "blob" or mode not in ("100644", "100755") or safe_parts(path) is None:
            skipped += 1
            continue
        entries[path] = (mode, sha)
    if len(entries) > EXPORT_FILES:
        raise Failed("export")
    return entries, skipped


def changes(env, base, head):
    files = insertions = deletions = 0
    numstat = git(env, "diff", "--numstat", "--no-renames", "--no-textconv", "--no-ext-diff", base, head)
    names = git(env, "diff", "--name-status", "--no-renames", "--no-textconv", "--no-ext-diff", base, head)
    if numstat.returncode or names.returncode:
        raise Failed("commit")
    for line in numstat.stdout.decode("utf-8", "replace").splitlines():
        added, removed, _ = (line.split("\t", 2) + ["", ""])[:3]
        files += 1
        insertions += int(added) if added.isdigit() else 0
        deletions += int(removed) if removed.isdigit() else 0
    changed = []
    for line in names.stdout.decode("utf-8", "replace").splitlines()[:500]:
        status, _, path = line.partition("\t")
        changed.append([status[:1], path])
    commits = []
    for line in git(env, "log", "-n", "8", "--format=%H%x1f%s%x1f%cI", head).stdout.decode("utf-8", "replace").splitlines():
        sha, subject, when = (line.split("\x1f") + ["", "", ""])[:3]
        commits.append({"sha": sha[:12], "subject": subject[:120], "at": when})
    return {"files": files, "insertions": insertions, "deletions": deletions}, changed, commits


def left_out(src, entries):
    """How many files and folders in the project are not the commit's own (new, changed, or in a folder the commit has
    nothing in, which counts once): what the checks never see. Walked without following links."""
    tracked_dirs = {"/".join(path.split("/")[:i]) for path in entries for i in range(1, path.count("/") + 1)}
    count, seen, stack = 0, 0, [""]
    while stack and seen < WALK_LIMIT:
        prefix = stack.pop()
        try:
            listing = list(os.scandir(os.path.join(src, prefix) if prefix else src))
        except OSError:
            continue
        for entry in listing:
            seen += 1
            path = f"{prefix}/{entry.name}" if prefix else entry.name
            if not prefix and entry.name == ".git":
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(info.st_mode):
                if path in tracked_dirs:
                    stack.append(path)
                else:
                    count += 1
            elif path not in entries:
                count += 1
            elif stat.S_ISREG(info.st_mode) and info.st_size <= EXPORT_BYTES:
                try:
                    with open(os.path.join(src, path), "rb") as handle:
                        if blob_id(handle.read(), entries[path][1]) != entries[path][1]:
                            count += 1
                except OSError:
                    count += 1
            else:
                count += 1
    return count


def inspect(req):
    """What the build committed, read from the project's own objects through an empty git folder, and the commit's
    files as a tar after the JSON line."""
    src, work, base, head = req["src"], req["work"], req["base"], req["head"]
    if not (SHA.fullmatch(base) and SHA.fullmatch(head)):
        raise Failed("commit")
    objects = os.path.join(src, ".git", "objects")
    if not os.path.isdir(objects) or os.path.islink(os.path.join(src, ".git")):
        raise Failed("commit")
    os.makedirs(work, 0o700, exist_ok=True)
    make_home(work)
    init = subprocess.run(["git", "init", "-q", "--bare", os.path.join(work, "git")], capture_output=True,
                          env=base_env(os.path.join(work, "home")) | {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
                          timeout=30)
    if init.returncode:
        raise Failed("checks")
    env = git_env(work, objects)
    if git(env, "cat-file", "-e", f"{head}^{{commit}}").returncode:
        raise Failed("commit")
    if git(env, "cat-file", "-e", f"{base}^{{commit}}").returncode:
        raise Failed("base")
    diff, changed, commits = changes(env, base, head)
    # Whether any commit since the start touched the manifest, even if the last one put it back (build_helper.close).
    touched = git(env, "log", "--full-history", "--format=%H", "-n", "1", f"{base}..{head}", "--", MANIFEST)
    if touched.returncode:
        raise Failed("commit")
    entries, skipped = tree_of(env, head)
    archive = os.path.join(work, "export.tar")
    tests, total = {}, 0
    batch = subprocess.Popen(["git", "--no-pager", "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, env=env)
    try:
        with tarfile.open(archive, "w", format=tarfile.PAX_FORMAT) as tar:
            for path, (mode, sha) in sorted(entries.items()):
                batch.stdin.write(sha.encode() + b"\n")
                batch.stdin.flush()
                header = batch.stdout.readline().split()
                if len(header) != 3 or header[1] != b"blob":
                    raise Failed("export")
                size = int(header[2])
                total += size
                if total > EXPORT_BYTES:
                    raise Failed("export")
                data = batch.stdout.read(size)
                batch.stdout.read(1)
                if blob_id(data, sha) != sha:
                    raise Failed("export")
                info = tarfile.TarInfo(path)
                info.size, info.mode, info.mtime = size, 0o755 if mode == "100755" else 0o644, 0
                tar.addfile(info, io.BytesIO(data))
                if TEST_PATH.search(path):
                    tests[path] = hashlib.sha256(data).hexdigest()
    finally:
        batch.stdin.close()
        batch.kill()
        batch.wait()
    answer = {"head": head, "diff": diff, "changed": changed, "commits": commits, "left_out": left_out(src, entries),
              "files": len(entries), "skipped": skipped, "tests": tests, "manifest_touched": bool(touched.stdout.strip())}
    out = sys.stdout.buffer
    out.write(json.dumps(answer).encode() + b"\n")
    with open(archive, "rb") as handle:
        shutil.copyfileobj(handle, out)
    out.flush()
    return None


# ---- test, serve and probe ------------------------------------------------------------------------------------------


def unpack(stream, root):
    """The commit's files from the tar on stdin: regular files with safe names only, written without following
    links."""
    os.makedirs(root, 0o755)
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        for member in tar:
            parts = safe_parts(member.name)
            if not member.isfile() or parts is None:
                raise Failed("export")
            folder = os.path.join(root, *parts[:-1])
            os.makedirs(folder, 0o755, exist_ok=True)
            if os.path.realpath(folder) != os.path.join(os.path.realpath(root), *parts[:-1]):
                raise Failed("export")
            fd = os.open(os.path.join(folder, parts[-1]), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o755 if member.mode & 0o100 else 0o644)
            with os.fdopen(fd, "wb") as handle:
                shutil.copyfileobj(tar.extractfile(member), handle)


def write_lib(lib, folder):
    """Dom's files for a plugin project's tests (`_dom` and `domtest`), outside the project, left read-only."""
    for relative, text in sorted(lib.items()):
        parts = safe_parts(relative)
        if parts is None:
            raise Failed("checks")
        os.makedirs(os.path.join(folder, *parts[:-1]), 0o755, exist_ok=True)
        with open(os.path.join(folder, *parts), "x", encoding="utf-8") as handle:
            handle.write(text)
    for path, folders, names in os.walk(folder, topdown=False):
        for name in names:
            os.chmod(os.path.join(path, name), 0o444)
        os.chmod(path, 0o555)


def start_command(req):
    """Write the commit's files, say so on the first line, then become the project's command (`test`: its output
    follows on stdout and its exit code is the container's, which Docker reports to Dom; `serve`: the app, with
    HOST and PORT). Everything after the first line is the project's own and is never read as Dom's answer."""
    work = req["work"]
    os.makedirs(work, 0o700, exist_ok=True)
    root = os.path.join(work, "project")
    unpack(sys.stdin.buffer, root)
    serving = req["action"] == "serve"
    command = req["run"] if serving else req["test"]
    extra = {"HOST": "127.0.0.1", "PORT": str(req["port"])} if serving else {}
    if req.get("lib"):
        write_lib(req["lib"], os.path.join(work, "lib"))
        extra["PYTHONPATH"] = os.path.join(work, "lib")
    env = command_env(make_home(os.path.join(work, req["action"])), extra)
    sys.stdout.write(json.dumps({"ready": True}) + "\n")
    sys.stdout.flush()
    null = os.open(os.devnull, os.O_RDWR)
    os.dup2(null, 0)
    if serving:
        os.dup2(null, 1)
    os.dup2(1, 2)
    os.chdir(root)
    os.execve("/bin/sh", ["sh", "-c", command], env)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # the answer is the app's own: a redirect is its status, never followed


OPENER = urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({}))


def screenshot(req, work, port):
    """The app's page in a headless browser, with the browser's own sandbox on: PNG bytes, or None."""
    browser = req.get("browser") or "/usr/local/bin/chromium"
    shot = os.path.join(work, "shot.png")
    home = make_home(os.path.join(work, "browser"))
    command = [browser, "--headless=new", "--disable-gpu", "--no-first-run", "--disable-dev-shm-usage",
               "--disable-extensions", "--disable-background-networking", "--disable-sync", "--hide-scrollbars",
               f"--user-data-dir={os.path.join(work, 'profile')}", "--window-size=1280,800", f"--screenshot={shot}",
               f"http://127.0.0.1:{port}/"]
    try:
        subprocess.run(command, cwd=work, env=command_env(home), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=SHOT_SECONDS, start_new_session=True)
        with open(shot, "rb") as handle:
            data = handle.read(SHOT_BYTES + 1)
    except (OSError, subprocess.SubprocessError):
        return None
    return data if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) <= SHOT_BYTES else None


def probe(req):
    """From a container that shares only the app container's loopback: wait for the app's port, ask it for / without
    following a redirect, and take a screenshot of a success. No project code runs here."""
    work, port = req["work"], req["port"]
    os.makedirs(work, 0o700, exist_ok=True)
    end, status = time.monotonic() + req["serve_seconds"], None
    while time.monotonic() < end:
        try:
            with OPENER.open(f"http://127.0.0.1:{port}/", timeout=2) as response:
                status = response.status
            break
        except urllib.error.HTTPError as answer:
            status = answer.code
            break
        except (urllib.error.URLError, OSError, ValueError):
            time.sleep(0.3)
    if status is None:
        return {"status": None, "error": "start"}
    if not 200 <= status < 300:  # a redirect is no page of the app's own: it is never followed, and never counts
        return {"status": status, "error": "status"}
    shot = screenshot(req, work, port)
    if shot is None:
        return {"status": status, "error": "screenshot"}
    return {"status": status, "png": base64.b64encode(shot).decode()}


ACTIONS = {"inspect": inspect, "test": start_command, "serve": start_command, "probe": probe}


def main(req):
    try:
        result = ACTIONS[req["action"]](req)
    except Failed as failed:
        result = {"error": str(failed)}
    except Exception as error:  # the host logs the reason; the receipt shows a fixed key
        result = {"error": "checks", "detail": f"{type(error).__name__}: {str(error)[-300:]}"}
    if result is not None:
        sys.stdout.write(json.dumps(result) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main(json.loads(sys.argv[1]))
