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
import queue
import re
import shutil
import signal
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
    options = ("-z", "--no-renames", "--no-textconv", "--no-ext-diff", base, head)
    numstat = git(env, "diff", "--numstat", *options)
    names = git(env, "diff", "--name-status", *options)
    if numstat.returncode or names.returncode:
        raise Failed("commit")
    for line in numstat.stdout.split(b"\0")[:-1]:
        added, removed, _ = line.split(b"\t", 2)
        files += 1
        insertions += int(added) if added.isdigit() else 0
        deletions += int(removed) if removed.isdigit() else 0
    changed = []
    # With renames disabled, Git returns one status and one path per entry.
    fields = iter(names.stdout.split(b"\0", 1000)[:1000])
    for status, raw_path in zip(fields, fields):
        changed.append([status[:1].decode("ascii"), raw_path.decode("utf-8", errors="surrogateescape")])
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


# ---- page ------------------------------------------------------------------------------------------------------------

PAGE_REQUEST_BYTES = 4_000_000  # the shell, the frame (256 KB of page at most, inlined) and axe-core
PAGE_WIDTHS = ((390, 844), (1280, 800))
PAGE_LOAD_SECONDS = 20
PAGE_SETTLE_SECONDS = 1.0  # quiet time after the load before the page is looked at
PAGE_QUIET_LIMIT = 8.0  # the longest wait for quiet
PAGE_CALLS = 40  # calls a page may make in one check
CALL_BODY_BYTES = 8192  # a call's JSON: Dom allows 4 KB of args (UTF-8)
CALL_ANSWER_BYTES = 16 * 1024 * 6 + 4096
CDP_SECONDS = 30
IMPACTS = ("minor", "moderate", "serious", "critical")
RULE = re.compile(r"[a-z0-9-]{1,64}")
AXE_RUN = ("axe.run(document, {resultTypes: ['violations'], iframes: false}).then(r => r.violations.map("
           "v => ({id: v.id, impact: v.impact, nodes: v.nodes.length})))")


class Calls:
    """The page's calls, relayed to Dom over this container's stdout and stdin, one at a time: Dom runs the plugin's
    tool in its plugin sandbox and writes the answer back. No plugin code runs in this container."""

    def __init__(self, limit=PAGE_CALLS, *, timings=None):
        import threading

        self.lock = threading.Lock()
        self.timings = timings
        self.limit = limit
        self.count = 0
        self.last = time.monotonic()
        self.busy = 0
        self.broken = False  # Dom's answer was not one: the page thread can't stop the check, so `look` does
        self.step = None  # the acceptance run: the step of Dom's script that is running (`accept`)

    def ask(self, tool, args, tab=None, *, confirm=False, confirmation=None):
        with self.lock:
            started = None
            self.busy += 1
            try:
                if self.count >= self.limit:
                    return {"ok": False, "error": "Too many calls."}
                self.count += 1
                if self.broken:
                    return {"ok": False, "error": "The call failed."}
                if self.timings is not None:
                    started = time.monotonic()
                call = {"id": self.count, "tool": tool, "args": args}
                if tab is not None:  # the acceptance run: which viewer asked, in which step, so Dom answers from their chat
                    call.update(tab=tab, step=self.step, confirm=confirm, confirmation=confirmation)
                sys.stdout.write(json.dumps({"call": call}) + "\n")
                sys.stdout.flush()
                # Dom's answer: a tool's text is at most 16 KB (built.CALL_RESULT) and Dom writes it as ASCII JSON, so
                # at most 6 bytes a character.
                line = sys.stdin.buffer.readline(CALL_ANSWER_BYTES)
                try:
                    answer = json.loads(line)
                except ValueError:
                    answer = None
                if not isinstance(answer, dict) or answer.get("id") != self.count:
                    self.broken = True
                    return {"ok": False, "error": "The call failed."}
                if answer.get("ok") is True and isinstance(answer.get("result"), str):
                    return {"ok": True, "confirmation" if confirm else "result": answer["result"]}
                return {"ok": False, "error": str(answer.get("error") or "The call failed.")[:300]}
            finally:
                self.busy -= 1
                self.last = time.monotonic()
                if started is not None:
                    self.timings["confirm_reply" if confirm else "storage_reply"].append(self.last - started)


def _route(spec, path):
    """What a path serves: (tab, "shell" | "frame" | "call"), or None. The page check has one shell, at /; the
    acceptance run has one per viewer (`shells`), at /<tab>/, each with its own frame and calls."""
    tab, rest = None, path
    if "shells" in spec:
        tab, slash, rest = path[1:].partition("/")
        if tab not in spec["shells"] or not slash:
            return None
        rest = "/" + rest
    if tab and rest == "/api/confirm":
        return tab, "confirm"
    what = {"/": "shell", "/f": "frame", "/api/call": "call"}.get(rest)
    return (tab, what) if what else None


def serve_page(spec, calls):
    """The shell at /, the frame at /f and the calls at /api/call, on loopback (for the acceptance run, the same under
    each viewer's /<tab>). Anything else is a stray request."""
    import http.server
    import threading

    strays = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            return None

        def send(self, status, body, kind, policy=None):
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-DNS-Prefetch-Control", "off")
            if policy:
                self.send_header("Content-Security-Policy", policy)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            route = _route(spec, self.path)
            if route and route[1] == "shell":
                shell = spec["shells"][route[0]] if route[0] else spec["shell"]
                self.send(200, shell, "text/html; charset=utf-8", spec["shell_csp"])
            elif route and route[1] == "frame":
                self.send(200, spec["frame"], "text/html; charset=utf-8", spec["frame_csp"])
            else:
                strays.append(1)
                self.send(404, "", "text/plain")

        def do_POST(self):
            size = int(self.headers.get("Content-Length") or 0)
            route = _route(spec, self.path)
            if not route or route[1] not in ("call", "confirm"):
                strays.append(1)
                self.send(404, "", "text/plain")
                return
            if not 0 < size <= CALL_BODY_BYTES:
                self.send(200, json.dumps({"ok": False, "error": "A call's args must be at most 4 KB."}),
                          "application/json")
                return
            try:
                body = json.loads(self.rfile.read(size))
                tool, args = body["tool"], body.get("args", {})
                if not isinstance(tool, str) or not isinstance(args, dict):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                self.send(200, json.dumps({"ok": False, "error": "A call needs a tool name and an object of args."}),
                          "application/json")
                return
            answer = calls.ask(tool, args, route[0], confirm=route[1] == "confirm", confirmation=body.get("confirmation"))
            self.send(200, json.dumps(answer), "application/json")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, strays


class CDP:
    """Chromium's DevTools protocol over --remote-debugging-pipe (fds 3 and 4, NUL-delimited JSON)."""

    def __init__(self, command, env, cwd):
        import fcntl
        import threading

        to_browser, from_us = os.pipe()
        to_us, from_browser = os.pipe()
        # Close-on-exec copies above the child's 3 and 4, which the child alone makes inheritable with dup2. Not
        # `pass_fds=(3, 4)`: Popen marks those inheritable in the parent's fd table first, so it fails with EBADF
        # whenever the parent happens to have no fd 3 or 4 open. Every fd Python opens is close-on-exec already
        # (PEP 446), so `close_fds=False` hands the browser only these two.
        high = [fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 10) for fd in (to_browser, from_browser)]
        for fd in (to_browser, from_browser):
            os.close(fd)

        def child():
            os.dup2(high[0], 3)
            os.dup2(high[1], 4)

        self.process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, close_fds=False, preexec_fn=child,
                                        start_new_session=True)
        for fd in high:
            os.close(fd)
        self.out = os.fdopen(from_us, "wb")
        self.lock = threading.Lock()
        self.next = 0
        self.answers = {}
        self.events = queue.Queue()
        self.ready = threading.Condition()
        threading.Thread(target=self.read, args=(os.fdopen(to_us, "rb"),), daemon=True).start()

    def read(self, pipe):
        buffer = b""
        while chunk := pipe.read1(1 << 16):
            buffer += chunk
            while b"\0" in buffer:
                raw, buffer = buffer.split(b"\0", 1)
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                if "id" in message:
                    with self.ready:
                        self.answers[message["id"]] = message
                        self.ready.notify_all()
                else:
                    self.events.put(message)
        with self.ready:
            self.answers[None] = {}
            self.ready.notify_all()

    def send(self, method, params=None, session=None):
        with self.lock:
            self.next += 1
            ident = self.next
            message = {"id": ident, "method": method, "params": params or {}}
            if session:
                message["sessionId"] = session
            self.out.write(json.dumps(message).encode() + b"\0")
            self.out.flush()
        return ident

    def call(self, method, params=None, session=None, seconds=CDP_SECONDS):
        ident = self.send(method, params, session)
        end = time.monotonic() + seconds
        with self.ready:
            while ident not in self.answers:
                if None in self.answers or not self.ready.wait(max(0.0, end - time.monotonic())):
                    raise Failed("checks")
            answer = self.answers.pop(ident)
        if "error" in answer:
            raise RuntimeError(f"{method}: {str(answer['error'])[:200]}")
        return answer.get("result") or {}

    def close(self):
        # Let Chromium stop its profile writers before the caller removes the directory.
        # DevTools can acknowledge the command while Chromium is still shutting down.
        if self.out.closed:
            return
        try:
            with self.out:
                if self.process.poll() is None:
                    os.set_blocking(self.out.fileno(), False)
                    self.send("Browser.close")
                    self.process.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            # A wedged browser may even have stopped reading the pipe. It has its own session.
            if self.process.poll() is None:
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            self.process.wait()


class Width:
    """What one look at the page found, counted from the browser's own events: never the page's words."""

    def __init__(self, origin):
        self.origin = origin
        self.sessions = set()
        self.frames = {}  # an out-of-process frame's id: its session
        self.loaded = False
        self.errors = self.csp = self.requests = 0

    def allowed(self, url):
        return url.split(":", 1)[0] in ("data", "blob", "about") or url in (
            f"{self.origin}/", f"{self.origin}/f", f"{self.origin}/api/call")

    def event(self, cdp, message):
        method, params, session = message.get("method"), message.get("params") or {}, message.get("sessionId")
        if method == "Target.attachedToTarget" and session in self.sessions:
            child = params.get("sessionId")
            self.sessions.add(child)
            info = params.get("targetInfo") or {}
            if info.get("type") == "iframe":
                self.frames[info.get("targetId")] = child
            for domain in ("Runtime.enable", "Log.enable", "Network.enable", "Page.enable", "Audits.enable"):
                cdp.send(domain, session=child)
            cdp.send("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True},
                     session=child)
            cdp.send("Runtime.runIfWaitingForDebugger", session=child)
            return
        if session not in self.sessions:
            return
        if method == "Page.loadEventFired":
            self.loaded = True
        elif method == "Runtime.exceptionThrown":
            self.errors += 1
        elif method == "Runtime.consoleAPICalled" and params.get("type") in ("error", "assert"):
            self.errors += 1
        elif method == "Log.entryAdded":
            entry = params.get("entry") or {}
            if entry.get("level") == "error":
                if entry.get("source") in ("security", "violation") or "Content Security Policy" in str(entry.get("text")):
                    self.csp += 1
                elif entry.get("source") == "network":
                    self.requests += 1
                else:
                    self.errors += 1
        elif method == "Audits.issueAdded":
            if (params.get("issue") or {}).get("code") == "ContentSecurityPolicyIssue":
                self.csp += 1
        elif method == "Network.requestWillBeSent":
            if not self.allowed(str((params.get("request") or {}).get("url"))):
                self.requests += 1


def open_target(cdp, url, width, height, found):
    """A new tab at `width`, its events going to `found`, navigating to `url`: (its target id, its session)."""
    target = cdp.call("Target.createTarget", {"url": "about:blank"})["targetId"]
    try:
        session = cdp.call("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
        found.sessions.add(session)
        for domain in ("Page.enable", "Runtime.enable", "Log.enable", "Network.enable", "Audits.enable"):
            cdp.call(domain, session=session)
        cdp.call("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True},
                 session=session)
        cdp.call("Emulation.setDeviceMetricsOverride", {"width": width, "height": height, "deviceScaleFactor": 1,
                                                        "mobile": width < 600}, session=session)
        cdp.send("Page.navigate", {"url": url}, session=session)  # the frame waits on us: no blocking
    except BaseException:
        close_target(cdp, target)  # a tab that never opened fully is never left behind
        raise
    return target, session


def close_target(cdp, target):
    try:
        cdp.call("Target.closeTarget", {"targetId": target}, seconds=5)
    except Exception:
        pass


def settle(cdp, watchers, calls, waiting=None, *, local_since=None):
    """Hand the browser's events to every tab's `Width` until the tab `waiting` on (if any) has loaded and the page's
    calls have been quiet a while, or the limits pass."""
    started = time.monotonic()
    end = started + PAGE_LOAD_SECONDS
    since = None if waiting is not None else time.monotonic()
    while time.monotonic() < end:
        # A synchronous button in Dom's own form has already finished by
        # Runtime.evaluate. Drain its browser events, including any errors.
        # If a call overlapped, fall back to the ordinary full quiet period.
        local = local_since is not None and waiting is None and not calls.busy and calls.last <= local_since
        try:
            message = cdp.events.get(timeout=0 if local else 0.1)
        except queue.Empty:
            if local and not calls.busy and calls.last <= local_since:
                since = None  # no idle tail to record for a synchronous action
                break
            message = None
        if message is not None:
            for found in watchers:
                found.event(cdp, message)
        now = time.monotonic()
        if since is None and waiting.loaded:
            since = now
        if since is not None and (now - since > PAGE_QUIET_LIMIT or (
                not calls.busy and now - max(since, calls.last) >= PAGE_SETTLE_SECONDS)):
            break
    if calls.timings is not None:
        finished = time.monotonic()
        # Only the final uninterrupted idle tail counts. A call can reset it after load.
        quiet = max(0, finished - max(since, calls.last)) if since is not None and not calls.busy else 0
        calls.timings["settle"].append(finished - started)
        calls.timings["quiet"].append(quiet)


def look(cdp, origin, width, height, axe, calls):
    """Open the shell at one width, let it settle, run axe-core on the frame in a world of its own (the page's scripts
    can't reach or change it) and take a screenshot."""
    found = Width(origin)
    target = None
    try:
        target, session = open_target(cdp, f"{origin}/", width, height, found)
        settle(cdp, [found], calls, found)
        result = {"width": width, "loaded": found.loaded, "axe": None, "png": None, "hung": False}
        if calls.broken:
            raise Failed("checks")
        try:
            if found.loaded:
                look_closer(cdp, session, found, axe, result)
        except Failed:  # the page stopped answering (a busy loop): its fault, not the check's
            result["hung"] = True
        while True:  # what happened up to now
            try:
                found.event(cdp, cdp.events.get_nowait())
            except queue.Empty:
                break
        result.update(errors=found.errors, csp=found.csp, requests=found.requests)
        return result
    finally:
        if target is not None:
            close_target(cdp, target)


def frame_world(cdp, session, found):
    """A world of Dom's own in the page's frame (the page's scripts can't reach or change it, though it sees and can
    press the same elements): (its context id, the session it is in), or None when the frame isn't there."""
    tree = cdp.call("Page.getFrameTree", session=session)["frameTree"]
    children = tree.get("childFrames") or []
    frame, where = None, session
    if found.frames:  # the frame runs in a process of its own (sandboxed frames do): its target is its frame
        frame, where = next(iter(found.frames.items()))
    elif children:
        frame = children[0]["frame"]["id"]
    elif shell_value(cdp, session, "!!document.querySelector('main#dom-template')"):
        frame = tree["frame"]["id"]
    if frame is None:
        return None
    world = cdp.call("Page.createIsolatedWorld", {"frameId": frame, "worldName": "dom-check"},
                     session=where)["executionContextId"]
    return world, where


def look_closer(cdp, session, found, axe, result):
    """axe-core on the frame, in a world of its own, and the screenshot."""
    if (world := frame_world(cdp, session, found)) is not None:
        context, where = world
        cdp.call("Runtime.evaluate", {"expression": axe, "contextId": context}, session=where)
        checked = cdp.call("Runtime.evaluate", {"expression": AXE_RUN, "contextId": context, "awaitPromise": True,
                                                "returnByValue": True}, session=where, seconds=60)
        value = (checked.get("result") or {}).get("value")
        if isinstance(value, list):
            result["axe"] = [
                {"id": item["id"], "impact": item["impact"], "nodes": int(item["nodes"])}
                for item in value
                if isinstance(item, dict) and RULE.fullmatch(str(item.get("id")))
                and item.get("impact") in IMPACTS and type(item.get("nodes")) is int
            ][:50]
    shot = cdp.call("Page.captureScreenshot", {"format": "png"}, session=session)
    data = base64.b64decode(shot.get("data") or "")
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) <= SHOT_BYTES:
        result["png"] = base64.b64encode(data).decode()


def open_browser(req, work):
    """Headless Chromium with its own sandbox on, driven over its DevTools pipe."""
    browser = req.get("browser") or "/usr/local/bin/chromium"
    home = make_home(os.path.join(work, "browser"))
    command = [browser, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
               "--disable-dev-shm-usage", "--disable-extensions", "--disable-background-networking", "--disable-sync",
               "--hide-scrollbars", "--mute-audio", "--deny-permission-prompts", "--no-proxy-server", "--remote-debugging-pipe",
               f"--user-data-dir={os.path.join(work, 'profile')}", "about:blank"]
    if sys.platform == "darwin":
        # A disposable test profile must not wait for access to the user's login keychain.
        command.insert(1, "--use-mock-keychain")
    return CDP(command, command_env(home), work)


def page(req):
    """The page check: Dom's shell and the plugin's frame, served on loopback in this container (no network), looked
    at in a headless browser with its own sandbox on, at a phone's and a desktop's width. The page's calls go to Dom
    (Calls). Prints the call lines, a line per width (counts, axe-core's findings by rule, the screenshot), then a
    last line of totals."""
    work = req["work"]
    os.makedirs(work, 0o700, exist_ok=True)
    line = sys.stdin.buffer.readline(PAGE_REQUEST_BYTES)
    spec = json.loads(line)
    calls = Calls()
    server, strays = serve_page(spec, calls)
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    cdp = open_browser(req, work)
    try:
        for width, height in PAGE_WIDTHS:  # a line each: a screenshot is up to SHOT_BYTES
            result = look(cdp, origin, width, height, spec["axe"], calls)
            with calls.lock:
                sys.stdout.write(json.dumps({"look": result}) + "\n")
                sys.stdout.flush()
    finally:
        cdp.close()
        server.shutdown()
    with calls.lock:  # a page thread may still be in a call
        calls.broken = True  # and no call after this one is relayed
        sys.stdout.write(json.dumps({"done": True, "calls": calls.count, "strays": len(strays)}) + "\n")
        sys.stdout.flush()
    return None


# ---- accept ----------------------------------------------------------------------------------------------------------

ACCEPT_STEPS = 60
ACCEPT_CALLS = 150  # every viewer's calls together, in one run
ACCEPT_TEXT = 200_000  # of a frame's visible text, per read (a longer one is cut, and says so)
# What a viewer does to press a button: first type a made-up value into each empty text, number or search field and
# text area a person could use (as a person fills a form before pressing Add), firing input and change events, then
# press the button whose label (its text, aria-label or value) is the one the owner's request names, from Dom's own
# world in the frame. Only a control a person could press counts: not disabled (a disabled fieldset included), hidden
# or inert; shown and not see-through; scrolled into view with a box in the viewport; the element at its centre is
# the control itself (nothing over it, nothing clipping it); and a label given only as text must be visible (not in
# transparent ink). Answers "pressed", "unusable" (the button is there but a person couldn't press it) or "missing".
# The label goes in as JSON.
PRESS = """(({label, names, values, target, edit_index, read}) => {
  const norm = (text) => String(text || '').replace(/\\s+/g, ' ').trim();
  const clear = (color) => color === 'transparent' || /^rgba\\(.*,\\s*0(\\.0+)?\\)$/.test(color);
  const usable = (item, byText) => {
    if (item.matches(':disabled') || item.closest('[hidden], [aria-hidden=true], [inert]')) return false;
    const style = getComputedStyle(item);
    if (style.display === 'none' || style.visibility !== 'visible' || style.pointerEvents === 'none') return false;
    if (item.checkVisibility && !item.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) return false;
    if (byText && clear(style.color)) return false;
    item.scrollIntoView({ block: 'center', inline: 'center' });
    const box = item.getBoundingClientRect();
    const left = Math.max(box.left, 0), top = Math.max(box.top, 0);
    const right = Math.min(box.right, innerWidth), bottom = Math.min(box.bottom, innerHeight);
    if (box.width <= 0 || box.height <= 0 || right <= left || bottom <= top) return false;
    const hit = document.elementFromPoint((left + right) / 2, (top + bottom) / 2);
    return hit !== null && (hit === item || item.contains(hit));
  };
  const fields = [...document.querySelectorAll('input:not([type]), input[type=text], input[type=search], input[type=number], textarea, select')];
  const fieldFor = name => fields.find(item => item.name === name && !item.readOnly && usable(item, true));
  if (read) {
    const visible = item => usable(item, true) ? norm(item.innerText) : null;
    const rows = [...document.querySelectorAll('[data-record]')].map(visible);
    const status = document.querySelector('[data-message]');
    const total = document.querySelector('#dom-list-total');
    const footers = [...document.querySelectorAll('#dom-rows tfoot')].map(visible);
    const dropdowns = names.map(name => {
      const field = fieldFor(name);
      if (!field || field.tagName !== 'SELECT' || field.multiple) return null;
      return [...field.options].map(option => {
        if (option.matches(':disabled') || option.closest('[hidden]') ||
            getComputedStyle(option).display === 'none' || option.label !== option.value) return null;
        return option.value;
      });
    });
    return JSON.stringify({rows, total: total && visible(total), footers, dropdowns,
      message: status && visible(status), draft: names.map(name => fieldFor(name)?.value)});
  }
  if (names) {
    if (values) {
      for (const [i, name] of names.entries()) {
        const field = fieldFor(name);
        if (!field) return 'unusable';
        field.value = values[i];
        for (const kind of ['input', 'change']) field.dispatchEvent(new Event(kind, { bubbles: true }));
        if (field.value !== values[i]) return 'unusable';
      }
    }
  } else for (const field of fields) {
    if (field.tagName === 'SELECT' || field.readOnly || field.value || !usable(field, false)) continue;
    field.value = field.type === 'number' ? '1' : 'Sample item';
    for (const kind of ['input', 'change']) field.dispatchEvent(new Event(kind, { bubbles: true }));
  }
  const named = [];
  const root = target === undefined ? document : document.querySelectorAll('#dom-rows > article')[target];
  if (!root) return 'missing';
  for (const item of root.querySelectorAll('button, [role=button], input[type=button], input[type=submit]')) {
    const byName = [item.getAttribute('aria-label'), item.value].some((text) => norm(text) === label);
    if (byName || norm(item.textContent) === label) named.push([item, !byName]);
  }
  const found = edit_index === undefined ? named.find(([item, byText]) => usable(item, byText))
                                         : named.filter(([item, byText]) => usable(item, byText))[edit_index];
  if (!found) return named.length ? 'unusable' : 'missing';
  found[0].click();
  return 'pressed';
})(%s)"""
READ = "document.body ? document.body.innerText : null"


def in_frame(cdp, session, found, expression):
    """`expression`'s value in Dom's own world in the tab's frame, or None when the frame isn't there."""
    world = frame_world(cdp, session, found)
    if world is None:
        return None
    answer = cdp.call("Runtime.evaluate", {"expression": expression, "contextId": world[0], "returnByValue": True},
                      session=world[1])
    return (answer.get("result") or {}).get("value")


def sample_image():
    """A fresh one-pixel PNG, never sent to the check host or to plugin code."""
    import struct
    import zlib

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(b"\x00" + os.urandom(3))) + chunk(b"IEND", b""))
    return base64.b64encode(png).decode()


PICK_FILE = """(() => {
  const input = document.querySelector('#dom-upload');
  if (!input || input.disabled || !input.checkVisibility()) return false;
  const data = Uint8Array.from(atob(%s), c => c.charCodeAt(0));
  const transfer = new DataTransfer();
  transfer.items.add(new File([data], 'sample.png', {type: 'image/png'}));
  input.files = transfer.files;
  input.dispatchEvent(new Event('change', {bubbles: true}));
  return true;
})()"""

def shell_value(cdp, session, expression):
    response = cdp.call("Runtime.evaluate", {"expression": expression, "returnByValue": True}, session=session)
    return (response.get("result") or {}).get("value")


def check_picker(cdp, calls, session, found, step):
    # Exercise cancellation first. Even a request for a confirmation token here is a leak.
    before = calls.count
    for cancel in (True, False):
        if not shell_value(cdp, session, PICK_FILE % json.dumps(sample_image())):
            return False
        settle(cdp, [found], calls)
        if not shell_value(cdp, session, """(() => {
            const img = document.querySelector('#dom-preview'), dialog = document.querySelector('#dom-sheet');
            return !document.querySelector('iframe') && dialog.open && img.checkVisibility() && img.naturalWidth === 1 &&
              dialog.innerText.includes('Manual entry only');
        })()"""):
            return False
        if not step.get("values"):
            shell_value(cdp, session, "document.querySelector('#dom-cancel').click()")
            return calls.count == before and not found.errors and not found.csp
        reviewed = shell_value(cdp, session, """((values) => {
          const inputs = [...document.querySelectorAll('#dom-fields input')];
          if (inputs.length !== values.length) return false;
          inputs.forEach((input, i) => {input.value = '1'; input.value = values[i];});
          document.querySelector('#dom-review').click();
          const summary = document.querySelector('#dom-summary');
          return summary.checkVisibility() && document.querySelector('#dom-recipient').innerText.length > 0 &&
            summary.innerText === inputs.map((input,i) => {
              if (input.inputMode !== 'decimal') return input.name + ': ' + JSON.stringify(values[i]);
              const [units, cents = ''] = values[i].split('.');
              return input.name + ': ' + units + '.' + cents.padEnd(2, '0') + ' units';
            }).join('\\n');
        })(%s)""" % json.dumps(step["values"]))
        if not reviewed or calls.count != before:
            return False
        button = "#dom-cancel" if cancel else "#dom-confirm"
        shell_value(cdp, session, f"document.querySelector('{button}').click()")
        settle(cdp, [found], calls)
        if (cancel and calls.count != before) or shell_value(cdp, session, "document.querySelector('#dom-sheet').open"):
            return False
    return not (found.errors or found.csp)


def accept(req):
    """The acceptance run (dom.desktop.acceptance): the plugin's page as several viewers use it, in a headless
    browser. Dom's script says, step by step, which viewer's tab to open, press (a button, by its label), read (the frame's
    visible text) or close; each viewer has its own shell (`shells`), and their calls go to Dom with the tab and step,
    so Dom answers each from that viewer's chat. Prints the call lines, a line per press and read, then a last line."""
    work = req["work"]
    os.makedirs(work, 0o700, exist_ok=True)
    spec = json.loads(sys.stdin.buffer.readline(PAGE_REQUEST_BYTES))
    # Opt-in synthetic benchmarks only. Record durations without any page, viewer or call data.
    timings = {key: [] for key in ("browser_start", "open", "press", "confirm", "storage_reply", "confirm_reply",
                                   "settle", "quiet", "close", "teardown")} if spec.get("measure") else None
    calls = Calls(ACCEPT_CALLS, timings=timings)
    started = time.monotonic()
    server, strays = serve_page(spec, calls)
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    cdp = open_browser(req, work)
    if timings is not None:
        timings["browser_start"].append(time.monotonic() - started)
    tabs = {}

    def say(line):
        with calls.lock:
            sys.stdout.write(json.dumps(line) + "\n")
            sys.stdout.flush()

    try:
        for index, step in enumerate(spec["steps"][:ACCEPT_STEPS]):
            if calls.broken:
                raise Failed("checks")
            calls.step = index
            tab, do = step["tab"], step["do"]
            started = time.monotonic()
            if do == "open":
                found = Width(origin)
                target, session = open_target(cdp, f"{origin}/{tab}/", 390, 844, found)
                tabs[tab] = (target, session, found)
                settle(cdp, [item[2] for item in tabs.values()], calls, found)
                if timings is not None:
                    timings["open"].append(time.monotonic() - started)
            elif do == "close":
                close_target(cdp, tabs.pop(tab)[0])
                if timings is not None:
                    timings["close"].append(time.monotonic() - started)
            elif do == "picker":
                _, session, found = tabs[tab]
                passed = check_picker(cdp, calls, session, found, step)
                say({"picker": index, "ok": passed and not strays})
            elif do == "press":
                _, session, found = tabs[tab]
                pressed = in_frame(cdp, session, found, PRESS % json.dumps(step))
                # Only a validated upload template has an empty frame. Edit
                # fills fields and Save opens a sheet. The confirmation below
                # writes, and needs the full wait just like every custom frame.
                local = (spec["frame"] == "" and step.get("names") and pressed == "pressed"
                         and step.get("label") in ("Edit", "Save"))
                settle(cdp, [item[2] for item in tabs.values()], calls, local_since=started if local else None)
                if timings is not None:
                    timings["press"].append(time.monotonic() - started)
                if step.get("label") == "Save" and step.get("names"):
                    if shell_value(cdp, session, "document.querySelector('#dom-sheet')?.open"):
                        started = time.monotonic()
                        shell_value(cdp, session, "document.querySelector('#dom-confirm').click()")
                        settle(cdp, [item[2] for item in tabs.values()], calls)
                        if timings is not None:
                            timings["confirm"].append(time.monotonic() - started)
                say({"pressed": index, "found": pressed == "pressed", "unusable": pressed == "unusable"})
            elif do == "read":
                _, session, found = tabs[tab]
                expression = PRESS % json.dumps({**step, "read": True}) if step.get("names") else READ
                text = in_frame(cdp, session, found, expression)
                if not step.get("names"):
                    text = " ".join(text.split()) if isinstance(text, str) else None
                elif not isinstance(text, str):
                    text = None
                say({"read": index, "text": text[:ACCEPT_TEXT] if text is not None else None,
                     "cut": text is not None and len(text) > ACCEPT_TEXT})
    finally:
        started = time.monotonic()
        for target, _, _ in tabs.values():
            close_target(cdp, target)
        cdp.close()
        server.shutdown()
    with calls.lock:  # a page thread may still be in a call
        calls.broken = True  # and no call after this one is relayed
        done = {"done": True, "calls": calls.count, "strays": len(strays)}
        if timings is not None:
            timings["teardown"].append(time.monotonic() - started)
            done["timings"] = timings
        sys.stdout.write(json.dumps(done) + "\n")
        sys.stdout.flush()
    return None


ACTIONS = {"inspect": inspect, "test": start_command, "serve": start_command, "probe": probe, "page": page,
           "accept": accept}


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
