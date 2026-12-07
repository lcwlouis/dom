"""Runs inside the desktop container for a build: the coding tools and the harness's checks.

Dom sends this file's source with one request appended (`main({...})`) through the sandbox's run_python, so everything
here runs in the container, as its user, on the project mounted at /projects. It uses only the standard library and
prints one JSON line. Nothing here trusts the project: git runs with hooks, credential helpers and every transport
turned off, commands get a clean environment, and paths are resolved and kept inside the project.
"""

import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
GIT = [
    "git", "--no-pager", "-c", "core.hooksPath=/dev/null", "-c", "protocol.allow=never", "-c", "credential.helper=",
    "-c", "core.fsmonitor=false", "-c", "init.defaultBranch=main", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", "-c", "user.name=Dom",
    "-c", "user.email=dom@example.invalid", "-c", "core.pager=cat", "-c", "diff.external=", "-c", "safe.directory=*",
]
TAIL = 3000
SEARCH_LINES = 100
SEARCH_COLUMNS = 300


def clean_env(extra=None):
    env = {"PATH": PATH, "HOME": os.environ.get("HOME", "/tmp"), "LANG": "C.UTF-8", "CI": "1", "TERM": "dumb",
           "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    env.update(extra or {})
    return env


def git(root, *args, check=False, timeout=60):
    done = subprocess.run([*GIT, "-C", root, *args], capture_output=True, text=True, errors="replace",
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
        head = git(root, "rev-parse", "--verify", "HEAD", check=True)
    return {"base": head.stdout.strip()}


def run_tests(req):
    began = time.monotonic()
    process = subprocess.Popen(["sh", "-c", req["command"]], cwd=req["root"], env=clean_env(),
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               start_new_session=True)
    try:
        out, _ = process.communicate(timeout=req["seconds"])
        timed_out = False
    except subprocess.TimeoutExpired:
        kill_group(process.pid, 1.0)
        out, _ = process.communicate()
        timed_out = True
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


# 127.0.0.0/8 as /proc/net/tcp writes it (little-endian, so the 127 comes last), and ::1 as /proc/net/tcp6 does.
# /proc/net/tcp addresses in hex, little-endian per word: 127.x.x.x ends in 7F; ::1 is 24 zeros, then 01 and six zeros.
_LOOPBACK = re.compile(r"^(?:[0-9A-F]{6}7F|0{24}010{6})$", re.IGNORECASE)


def stop(req):
    try:
        with open(req["pidfile"]) as handle:
            pid = int(handle.read().strip())
    except (OSError, ValueError):
        return {"stopped": False}
    stopped = kill_group(pid)
    try:
        os.unlink(req["pidfile"])
    except OSError:
        pass
    return {"stopped": stopped}


def serve(req):
    port = req["port"]
    stop(req)
    if _answers(port):
        return {"status": None, "error": f"port {port} already answers before the app started"}
    with open(req["log"], "wb") as log:
        process = subprocess.Popen(["sh", "-c", req["command"]], cwd=req["root"],
                                   env=clean_env({"HOST": "127.0.0.1", "PORT": str(port)}), stdin=subprocess.DEVNULL,
                                   stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    with open(req["pidfile"], "w") as handle:
        handle.write(str(process.pid))
    end = time.monotonic() + req["seconds"]
    status, error = None, ""
    while time.monotonic() < end:
        if process.poll() is not None:
            error = f"the run command exited with {process.returncode} before the port answered"
            break
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as response:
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
    return {"status": status, "error": error, "bind": bind, "log": _log_tail(req["log"])}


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
    for line in git(root, "diff", "--numstat", "--no-renames", base, head, check=True).stdout.splitlines():
        added, removed, _ = (line.split("\t", 2) + ["", ""])[:3]
        files += 1
        insertions += int(added) if added.isdigit() else 0
        deletions += int(removed) if removed.isdigit() else 0
    changed = []
    for line in git(root, "diff", "--name-status", "--no-renames", base, head, check=True).stdout.splitlines()[:500]:
        status, _, path = line.partition("\t")
        changed.append([status[:1], path])
    commits = []
    for line in git(root, "log", "-n", "8", "--format=%H%x1f%s%x1f%cI", head).stdout.splitlines():
        sha, subject, when = (line.split("\x1f") + ["", "", ""])[:3]
        commits.append({"sha": sha[:12], "subject": subject[:120], "at": when})
    return {"head": head, "commit": commit, "diff": {"files": files, "insertions": insertions, "deletions": deletions},
            "changed": changed, "commits": commits}


def run_git(req):
    done = git(req["root"], *req["args"], timeout=60)
    return {"exit": done.returncode, "output": tail((done.stdout or "") + (done.stderr or ""))}


def edit(req):
    target = inside(req["root"], req["path"])
    if target is None:
        return {"error": "path must be a file in this project (not in .git)"}
    try:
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
           "edit": edit, "search": search}


def main(req):
    try:
        result = ACTIONS[req["action"]](req)
    except Exception as error:  # the host reads the reason; nothing here may print anything else
        result = {"error": f"{type(error).__name__}: {str(error)[-300:]}"}
    sys.stdout.write("\n" + json.dumps(result) + "\n")
