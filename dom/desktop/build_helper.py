"""Runs inside the desktop container for a build: the coding tools and the harness's checks.

Dom sends this file's source with one request appended (`main({...})`) through the sandbox's run_python, so everything
here runs in the container, as its user, on the project mounted at /projects. It uses only the standard library and
prints one JSON line. Nothing here trusts the project: git runs with hooks, credential helpers and every transport
turned off, commands get a clean environment, and paths are resolved and kept inside the project.
"""

import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
GIT = [
    "git", "--no-pager", "-c", "core.hooksPath=/dev/null", "-c", "protocol.allow=never", "-c", "credential.helper=",
    "-c", "core.fsmonitor=false", "-c", "init.defaultBranch=main", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", "-c", "user.name=Dom",
    "-c", "user.email=dom@example.invalid", "-c", "core.pager=cat", "-c", "diff.external=", "-c", "safe.directory=*",
    "-c", "core.editor=:", "-c", "sequence.editor=:", "-c", "core.askPass=", "-c", "core.sshCommand=",
    "-c", "core.attributesFile=/dev/null", "-c", "gpg.program=false",
]
# The keys of a repo's own config that name a program git would run on its files: a filter (clean, smudge, process)
# or a diff driver (textconv, command). Each one the repo defines is overridden empty on every call, which git reads as
# "no filter" or "no driver", so neither the engine's tools nor the harness ever runs it.
DRIVERS = re.compile(r"^(filter|diff)\.(.+)\.(clean|smudge|process|required|textconv|command)$", re.IGNORECASE)
TAIL = 3000
SEARCH_LINES = 100
SEARCH_COLUMNS = 300
EDIT_BYTES = 1_000_000  # edit_file reads and rewrites a whole file: larger ones go through write_file
EXPORT_BYTES = 300_000_000  # a commit whose files are larger than this is not checked
EXPORT_FILES = 50_000
# A path the harness hashes for "tests changed" (the same rule as dom/projects.py TEST_PATH).
TEST_PATH = re.compile(
    r"(?:^|/)(?:tests?|__tests__|spec)/|(?:^|/)test_[^/]*$|_test\.[a-z]+$|\.(?:test|spec)\.[a-z]+$|(?:^|/)conftest\.py$",
    re.IGNORECASE,
)


def clean_env(extra=None):
    """The environment every command here runs with: nothing of the caller's, and no git config but the repo's own."""
    env = {"PATH": PATH, "HOME": "/nonexistent", "LANG": "C.UTF-8", "CI": "1", "TERM": "dumb",
           "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
           "PYTHONDONTWRITEBYTECODE": "1"}
    env.update(extra or {})
    return env


def fresh_home():
    """An empty home for a test or run command, so nothing the build left in the container user's own home (a
    usercustomize.py, an .npmrc, a pip.conf, a .pth in the user site) reaches it."""
    home = tempfile.mkdtemp(prefix="dom-home-", dir="/tmp")
    for folder in (".config", ".local/share", ".cache", ".local/state"):
        os.makedirs(os.path.join(home, folder), 0o700, exist_ok=True)
    return home


def command_env(home, extra=None):
    """clean_env for the project's own commands: a fresh home, and every per-user config source we know of pointed
    at nothing (Python's user site, npm's user and global config, pip's config, git's global config)."""
    return clean_env({
        "HOME": home, "XDG_CONFIG_HOME": os.path.join(home, ".config"), "XDG_DATA_HOME": os.path.join(home, ".local/share"),
        "XDG_CACHE_HOME": os.path.join(home, ".cache"), "XDG_STATE_HOME": os.path.join(home, ".local/state"),
        "PYTHONNOUSERSITE": "1", "npm_config_userconfig": "/dev/null", "npm_config_globalconfig": "/dev/null",
        "PIP_CONFIG_FILE": os.devnull, "TMPDIR": "/tmp", **(extra or {}),
    })


def neutral(root):
    """`-c` overrides that switch off every filter and diff driver the repo's config defines (see DRIVERS)."""
    try:
        done = subprocess.run([*GIT, "-C", root, "config", "--get-regexp", r"^(filter|diff)\."], capture_output=True,
                              text=True, errors="replace", env=clean_env(), timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return []
    names = set()
    for line in done.stdout.splitlines():
        match = DRIVERS.match(line.split(" ", 1)[0])
        if match:
            names.add((match.group(1).lower(), match.group(2)))
    args = []
    for kind, name in sorted(names):
        keys = ("clean", "smudge", "process") if kind == "filter" else ("textconv", "command")
        for key in keys:
            args += ["-c", f"{kind}.{name}.{key}="]
        if kind == "filter":
            args += ["-c", f"filter.{name}.required=false"]
    return args


def git(root, *args, check=False, timeout=60):
    done = subprocess.run([*GIT, *neutral(root), "-C", root, *args], capture_output=True, text=True, errors="replace",
                          env=clean_env(), timeout=timeout)
    if check and done.returncode:
        raise RuntimeError(f"git {args[0]} failed: {(done.stderr or done.stdout).strip()[-300:]}")
    return done


def inside(root, path):
    """The real path of `path` (relative to the project, or absolute) when it is in the project and not in .git."""
    real_root = os.path.realpath(root)
    target = os.path.realpath(path if os.path.isabs(path) else os.path.join(real_root, path))
    if target != real_root and not target.startswith(real_root + os.sep):
        return None
    relative = os.path.relpath(target, real_root)
    if relative.split(os.sep)[0] == ".git":
        return None
    return target


def kill_group(pid, wait=3.0):
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return False
    end = time.monotonic() + wait
    while time.monotonic() < end:
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.1)
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    return True


def tail(data):
    text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data
    return text[-TAIL:]


# ---- actions -------------------------------------------------------------------------------------------------------


def start(req):
    root = req["root"]
    if not os.path.isdir(root):
        return {"error": "the project folder is not in this desktop (is the projects folder mounted?)"}
    if not os.path.isdir(os.path.join(root, ".git")):
        git(root, "init", "-q", check=True)
        git(root, "add", "-A", check=True)
        git(root, "commit", "-q", "--allow-empty", "--no-verify", "-m", req["message"], check=True)
    head = git(root, "rev-parse", "--verify", "HEAD")
    if head.returncode:
        git(root, "add", "-A", check=True)
        git(root, "commit", "-q", "--allow-empty", "--no-verify", "-m", req["message"], check=True)
    else:
        # What changed since the last commit (a hand edit, a manifest the owner restated) is not the build's work.
        git(root, "add", "-A", check=True)
        if git(root, "diff", "--cached", "--quiet").returncode:
            git(root, "commit", "-q", "--no-verify", "-m", req.get("before") or req["message"], check=True)
    head = git(root, "rev-parse", "--verify", "HEAD", check=True)
    return {"base": head.stdout.strip()}


def run_tests(req):
    began = time.monotonic()
    home = fresh_home()
    try:
        process = subprocess.Popen(["sh", "-c", req["command"]], cwd=req["root"], env=command_env(home),
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   start_new_session=True)
        try:
            out, _ = process.communicate(timeout=req["seconds"])
            timed_out = False
        except subprocess.TimeoutExpired:
            kill_group(process.pid, 1.0)
            out, _ = process.communicate()
            timed_out = True
    finally:
        shutil.rmtree(home, ignore_errors=True)
    return {"exit": None if timed_out else process.returncode, "timed_out": timed_out,
            "seconds": round(time.monotonic() - began, 1), "tail": tail(out or b"")}


def _answers(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _listeners(port):
    """The local addresses listening on `port`, or None when /proc cannot say."""
    found, any_table = [], False
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table) as handle:
                rows = handle.read().splitlines()[1:]
        except OSError:
            continue
        any_table = True
        for row in rows:
            fields = row.split()
            if len(fields) > 3 and fields[3] == "0A":
                address, _, hex_port = fields[1].rpartition(":")
                if int(hex_port, 16) == port:
                    found.append(address)
    return found if any_table else None


# /proc/net/tcp addresses in hex, little-endian per 32-bit word: 127.x.x.x ends in 7F; in /proc/net/tcp6, ::1 is 24
# zeros then 01 and six zeros, and an IPv4-mapped ::ffff:127.x.x.x is 16 zeros, FFFF0000, then the IPv4 word.
_LOOPBACK = re.compile(r"^(?:[0-9A-F]{6}7F|0{24}010{6}|0{16}FFFF0{4}[0-9A-F]{6}7F)$", re.IGNORECASE)


def _owned(pid, root):
    """Whether `pid` leads its own process group and runs in `root` (the export the harness or a tool served from)."""
    try:
        if os.getpgid(pid) != pid:
            return False
        if not os.path.isdir("/proc/self"):  # no /proc (not Linux): the group alone says it
            return True
        return os.path.realpath(os.readlink(f"/proc/{pid}/cwd")) == os.path.realpath(root)
    except (OSError, ValueError):
        return False


def stop(req):
    """Stop the app a serve started. The host keeps its process id (nothing the engine can write), and the process
    must still lead its group in the folder it was started in, so a reused id is never killed."""
    pid = req.get("pid")
    if not isinstance(pid, int) or pid <= 1 or not _owned(pid, req["root"]):
        return {"stopped": False}
    return {"stopped": kill_group(pid)}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # the answer is the app's own: a redirect is its status, never followed


_OPENER = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))


def serve(req):
    port = req["port"]
    stop(req)
    if _answers(port):
        return {"status": None, "error": f"port {port} already answers before the app started"}
    with open(req["log"], "wb") as log:
        process = subprocess.Popen(["sh", "-c", req["command"]], cwd=req["root"],
                                   env=command_env(fresh_home(), {"HOST": "127.0.0.1", "PORT": str(port)}), stdin=subprocess.DEVNULL,
                                   stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    req = {**req, "pid": process.pid}
    end = time.monotonic() + req["seconds"]
    status, error = None, ""
    while time.monotonic() < end:
        if process.poll() is not None:
            error = f"the run command exited with {process.returncode} before the port answered"
            break
        try:
            with _OPENER.open(f"http://127.0.0.1:{port}/", timeout=2) as response:
                status = response.status
            break
        except urllib.error.HTTPError as answer:
            status = answer.code
            break
        except (urllib.error.URLError, OSError):
            time.sleep(0.3)
    else:
        error = f"port {port} did not answer within {req['seconds']:.0f}s"
    bind = "unknown"
    if status is not None:
        listeners = _listeners(port)
        if listeners is not None:
            if all(_LOOPBACK.match(address) for address in listeners):
                bind = "loopback"
            else:
                stop(req)
                return {"status": None, "error": "the app listened on every network interface; it must bind 127.0.0.1 ($HOST) on $PORT",
                        "log": _log_tail(req["log"])}
    if status is None:
        stop(req)
        return {"status": None, "error": error, "bind": bind, "log": _log_tail(req["log"])}
    return {"status": status, "error": error, "bind": bind, "log": _log_tail(req["log"]), "pid": process.pid}


def _log_tail(path):
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - 1500))
            return tail(handle.read())[-1500:]
    except OSError:
        return ""


def close(req):
    """After the engine stopped: commit what it left, then say what changed since the build began."""
    root, base = req["root"], req["base"]
    git(root, "add", "-A", check=True)
    commit = None
    if git(root, "diff", "--cached", "--quiet").returncode:
        git(root, "commit", "-q", "--no-verify", "-m", req["message"], check=True)
        commit = git(root, "rev-parse", "HEAD", check=True).stdout.strip()
    head = git(root, "rev-parse", "--verify", "HEAD", check=True).stdout.strip()
    if git(root, "cat-file", "-e", f"{base}^{{commit}}").returncode:
        return {"head": head, "commit": commit, "error": "the commit the build started from is gone"}
    files = insertions = deletions = 0
    for line in git(root, "diff", "--numstat", "--no-renames", "--no-textconv", "--no-ext-diff", base, head, check=True).stdout.splitlines():
        added, removed, _ = (line.split("\t", 2) + ["", ""])[:3]
        files += 1
        insertions += int(added) if added.isdigit() else 0
        deletions += int(removed) if removed.isdigit() else 0
    changed = []
    for line in git(root, "diff", "--name-status", "--no-renames", "--no-textconv", "--no-ext-diff", base, head, check=True).stdout.splitlines()[:500]:
        status, _, path = line.partition("\t")
        changed.append([status[:1], path])
    commits = []
    for line in git(root, "log", "-n", "8", "--format=%H%x1f%s%x1f%cI", head).stdout.splitlines():
        sha, subject, when = (line.split("\x1f") + ["", "", ""])[:3]
        commits.append({"sha": sha[:12], "subject": subject[:120], "at": when})
    left_out = git(root, "ls-files", "--others", "-z").stdout.count("\0")
    return {"head": head, "commit": commit, "diff": {"files": files, "insertions": insertions, "deletions": deletions},
            "changed": changed, "commits": commits, "left_out": left_out}


def _safe_parts(path):
    parts = path.split("/")
    if not path or path.startswith("/") or any(part in ("", ".", "..") or part.lower() == ".git" for part in parts):
        return None
    return parts


def export(req):
    """Write the files of the commit `head` names into a fresh folder, straight from git's objects: no filter, no
    attribute and no working-tree file is involved, and each object is checked against its id. The checks run there, so
    they test what was committed, and nothing the build left beside the commit (an ignored conftest.py, a filter that
    commits one file and leaves another in the folder) reaches them. Links and submodules are left out and counted."""
    root, dest, head = req["root"], req["dest"], req["head"]
    if os.path.lexists(dest):
        shutil.rmtree(dest)
    os.mkdir(dest, 0o700)
    env = clean_env()
    listing = subprocess.run([*GIT, *neutral(root), "-C", root, "ls-tree", "-r", "-z", "--full-tree", head],
                             capture_output=True, env=env, timeout=60)
    if listing.returncode:
        return {"error": "the commit to check could not be listed"}
    entries, skipped = [], 0
    for item in listing.stdout.split(b"\0"):
        if not item:
            continue
        meta, _, raw_path = item.partition(b"\t")
        mode, kind, sha = meta.decode().split()
        path = raw_path.decode("utf-8", errors="surrogateescape")
        if kind != "blob" or mode not in ("100644", "100755") or _safe_parts(path) is None:
            skipped += 1
            continue
        entries.append((mode, sha, path))
    if len(entries) > EXPORT_FILES:
        return {"error": f"the commit has more than {EXPORT_FILES} files to check"}
    batch = subprocess.Popen([*GIT, "-C", root, "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, env=env)
    total, tests = 0, {}
    try:
        for mode, sha, path in entries:
            batch.stdin.write(sha.encode() + b"\n")
            batch.stdin.flush()
            header = batch.stdout.readline().split()
            if len(header) != 3 or header[1] != b"blob":
                return {"error": "an object of the commit is missing"}
            size = int(header[2])
            total += size
            if total > EXPORT_BYTES:
                return {"error": "the commit's files are too large to check"}
            data = batch.stdout.read(size)
            batch.stdout.read(1)
            digest = (hashlib.sha256 if len(sha) == 64 else hashlib.sha1)(b"blob %d\0" % size + data).hexdigest()
            if digest != sha:
                return {"error": "an object of the commit does not match its id"}
            parts = _safe_parts(path)
            folder = os.path.join(dest, *parts[:-1])
            os.makedirs(folder, 0o755, exist_ok=True)
            if os.path.realpath(folder) != os.path.join(os.path.realpath(dest), *parts[:-1]):
                return {"error": "the commit's paths could not be written"}
            fd = os.open(os.path.join(folder, parts[-1]), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o755 if mode == "100755" else 0o644)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            if TEST_PATH.search(path):
                tests[path] = hashlib.sha256(data).hexdigest()
    finally:
        batch.stdin.close()
        batch.kill()
        batch.wait()
    return {"files": len(entries), "skipped": skipped, "tests": tests}


def _touches(pid, mount, proc):
    """Whether a process has its cwd, root, executable, an open file or a mapped file in `mount`. None when its
    /proc entry cannot be read (another user's process, or gone)."""
    def inside_mount(path):
        return path == mount or path.startswith(mount + "/")

    base = os.path.join(proc, pid)
    try:
        links = [os.readlink(os.path.join(base, name)) for name in ("cwd", "root", "exe") if os.path.lexists(os.path.join(base, name))]
        for fd in os.listdir(os.path.join(base, "fd")):
            try:
                links.append(os.readlink(os.path.join(base, "fd", fd)))
            except OSError:
                continue
    except PermissionError:
        return None
    except OSError:
        return None
    if any(inside_mount(link) for link in links):
        return True
    try:
        with open(os.path.join(base, "maps")) as handle:
            return any(inside_mount(line.split(None, 5)[5].strip()) for line in handle if len(line.split(None, 5)) == 6)
    except OSError:
        return False


def _ancestors():
    found, pid = set(), os.getpid()
    while pid > 1 and pid not in found:
        found.add(pid)
        try:
            with open(f"/proc/{pid}/stat") as handle:
                pid = int(handle.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return found


def reap(req):
    """Kill every process that still touches the projects folder (cwd, root, executable, open or mapped files), so
    nothing the build left running can reach the project once it is moved out. `verified` is false when /proc cannot
    say (then the host stops the container instead). `dry` only lists them."""
    mount, proc = req["mount"].rstrip("/"), req.get("proc") or "/proc"
    if not os.path.isdir(proc):
        return {"verified": False, "killed": [], "left": []}
    spared = _ancestors() if proc == "/proc" else set()

    def scan():
        return [int(name) for name in os.listdir(proc)
                if name.isdigit() and int(name) not in spared and _touches(name, mount, proc)]

    found = scan()
    if req.get("dry"):
        return {"verified": True, "killed": [], "left": sorted(found)}
    killed = set()
    for _ in range(3):
        if not found:
            break
        for pid in found:
            try:
                os.kill(pid, signal.SIGKILL)
                killed.add(pid)
            except (ProcessLookupError, PermissionError):
                continue
        time.sleep(0.2)
        found = scan()
    return {"verified": True, "killed": sorted(killed), "left": sorted(found)}


def drop(req):
    """Remove a check's export (only ever one the harness named)."""
    dest = req["dest"]
    if not re.fullmatch(r"/tmp/dom-check-[0-9a-f]{16}", dest):
        return {"removed": False}
    shutil.rmtree(dest, ignore_errors=True)
    return {"removed": True}


def run_git(req):
    done = git(req["root"], *req["args"], timeout=60)
    return {"exit": done.returncode, "output": tail((done.stdout or "") + (done.stderr or ""))}


def edit(req):
    target = inside(req["root"], req["path"])
    if target is None:
        return {"error": "path must be a file in this project (not in .git)"}
    try:
        if os.path.getsize(target) > EDIT_BYTES:
            return {"error": f"path {req['path']} is larger than {EDIT_BYTES // 1_000_000} MB; edit_file changes smaller files (use write_file)"}
        with open(target, encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        return {"error": f"path {req['path']} does not exist; write_file makes a new file"}
    except (UnicodeDecodeError, IsADirectoryError, PermissionError):
        return {"error": f"path {req['path']} is not a text file edit_file can change"}
    count = text.count(req["old"])
    if count == 0:
        return {"error": f"old_text was not found in {req['path']}; read the file and copy the exact text, spaces and line breaks included"}
    if count > 1:
        return {"error": f"old_text matches {count} places in {req['path']}; add nearby lines so it matches once"}
    updated = text.replace(req["old"], req["new"], 1)
    with open(target, "w", encoding="utf-8") as handle:
        handle.write(updated)
    return {"path": os.path.relpath(target, os.path.realpath(req["root"])),
            "lines": updated.count("\n") - text.count("\n")}


def search(req):
    root = req["root"]
    folder = inside(root, req["folder"] or ".")
    if folder is None:
        return {"error": "folder must be inside this project (not .git)"}
    relative = os.path.relpath(folder, os.path.realpath(root))
    if shutil_which("rg"):
        command = ["rg", "-n", "--no-heading", "--color", "never", "--max-columns", str(SEARCH_COLUMNS),
                   "--max-count", "20", "--glob", "!.git", "-e", req["pattern"], "--", relative]
    else:
        command = ["grep", "-rnIE", "--exclude-dir=.git", "-e", req["pattern"], "--", relative]
    try:
        done = subprocess.run(command, cwd=os.path.realpath(root), capture_output=True, env=clean_env(), timeout=30)
    except subprocess.TimeoutExpired:
        return {"error": "the search took too long; narrow the pattern or the folder"}
    if done.returncode > 1:
        return {"error": f"pattern is not a valid search: {tail(done.stderr)[-200:].strip()}"}
    lines = done.stdout.decode("utf-8", errors="replace").splitlines()
    return {"lines": [line[:SEARCH_COLUMNS] for line in lines[:SEARCH_LINES]], "more": len(lines) > SEARCH_LINES}


def shutil_which(name):
    for folder in PATH.split(":"):
        if os.access(os.path.join(folder, name), os.X_OK):
            return True
    return False


ACTIONS = {"start": start, "test": run_tests, "serve": serve, "stop": stop, "close": close, "git": run_git,
           "edit": edit, "search": search, "export": export, "drop": drop, "reap": reap}


def main(req):
    try:
        result = ACTIONS[req["action"]](req)
    except Exception as error:  # the host reads the reason; nothing here may print anything else
        result = {"error": f"{type(error).__name__}: {str(error)[-300:]}"}
    sys.stdout.write("\n" + json.dumps(result) + "\n")
