"""Dom's test helper for plugin projects. It is on the tests' path, next to Dom's `_dom`, and is never shipped.

A test never imports plugin/main.py. It calls the plugin the way Dom's sandbox does: one request line on stdin to a
fresh `python3 -I -S -B` running plugin/main.py, and one JSON line back.

    import domtest
    domtest.call("tool", "roll", {"sides": 6})       # a tool's text
    domtest.call("command", "roll", "2d6")           # a command's text (scope "owner_dm" unless given)
    domtest.call("panel", "summary")                 # a panel's dict
    domtest.call("self_test")                        # the self-test's text or None
    domtest.call_storage("tool", "add", {"n": 1}, storage={"total": 2})  # (text, the storage it saved or None)
    domtest.call("tool", "now", web={"https://api.example.org/now": "fixtures/sample-1.txt"})  # a network plugin
    domtest.call("self_test", online=True, web={...})  # the self-test as in the owner's live check: online() is True

A network plugin is tested offline: `web` maps each URL it may open to a page saved in the project (Dom's header line
dropped) or to text, and urllib.request.urlopen in the plugin's process serves only those, through unittest.mock;
any other URL raises urllib.error.URLError.

A plugin whose plugin.toml declares secrets gets TRIAL_SECRET for each name from `_dom.secret(name)`, as Dom's trials
do: tests never see a real key.

A plugin that reports an error raises domtest.PluginError with its message, and so does an answer Dom's sandbox would
refuse (over 16 KB, not one JSON line of the right shape, storage that is not JSON within 64 KB). Standard library only.
"""

import json
import os
import subprocess
import sys
import tempfile

LIB = os.path.dirname(os.path.abspath(__file__))  # where `_dom` is
SECONDS = 30
MAX_OUTPUT = 16 * 1024  # as Dom's sandbox: dom.plugins.runner
MAX_STORAGE = 64 * 1024
MAX_STORAGE_DEPTH = 100
_NO_STORAGE = object()
TRIAL_SECRET = "not-a-real-secret-dom-trial"  # as dom.plugins.secrets.TRIAL_SECRET
_BOOT = ("import runpy, sys; sys.path.insert(0, {lib!r}); sys.path.append({folder!r}); {web}"
         "runpy.run_path({main!r}, run_name='__main__')")
_WEB = """
import http.client, io, json, urllib.error, urllib.request
from unittest import mock
with open({pages!r}, encoding="utf-8") as _file:
    _pages = json.load(_file)
class _Page(io.BytesIO):
    def __init__(self, url, data):
        super().__init__(data)
        self.url, self.status, self.code = url, 200, 200
        self.headers = http.client.HTTPMessage()  # as urlopen's: get_content_charset() and friends work
        self.headers["Content-Type"] = "text/plain; charset=utf-8"
    def getcode(self):
        return 200
    def geturl(self):
        return self.url
    def info(self):
        return self.headers
def _open(url, *args, **kwargs):
    address = getattr(url, "full_url", url)
    if address not in _pages:
        raise urllib.error.URLError("no saved page for " + str(address))
    return _Page(address, _pages[address].encode("utf-8"))
mock.patch("urllib.request.urlopen", _open).start()
"""
_HEADER = "# Web text, fetched once by Dom "  # dom.projects.sample_header


class PluginError(Exception):
    """The plugin answered with an error, or no answer Dom's sandbox would accept."""


def _request(kind, name, args, scope):
    if kind == "tool":
        return {"tool": name, "args": {} if args is None else args}
    if kind == "command":
        return {"command": name, "args": "" if args is None else args, "scope": scope}
    if kind == "panel":
        return {"panel": name}
    if kind == "self_test":
        return {"tool": "", "args": {}, "trial": True}
    raise ValueError("kind must be tool, command, panel or self_test")


def _answer(line, structured):
    """The result line, checked as the sandbox checks it: one line, {"ok": true, "result": ...} with text (a dict for
    a panel or the self-test), or {"ok": false, "error": text}."""
    if len(line) > MAX_OUTPUT:
        raise PluginError("Plugin output exceeded 16 KB.")
    if not line.endswith(b"\n") or b"\n" in line[:-1]:
        raise PluginError("Invalid plugin protocol response.")
    try:
        answer = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):
        raise PluginError("Invalid plugin protocol response.") from None
    if isinstance(answer, dict) and answer.get("ok") is True and set(answer) == {"ok", "result"}:
        if isinstance(answer["result"], dict if structured else str):
            return answer["result"]
    if isinstance(answer, dict) and answer.get("ok") is False and set(answer) == {"ok", "error"}:
        if isinstance(answer["error"], str):
            raise PluginError(answer["error"] or "Plugin reported an error.")
    raise PluginError("Invalid plugin protocol response.")


def _no_constant(value):
    raise ValueError("Invalid JSON constant " + value)


def _storage(line):
    """What the plugin saved, checked as the sandbox checks it: one line of JSON, 64 KB, 100 levels deep at most."""
    if len(line) > MAX_STORAGE + 1:
        raise PluginError("Plugin storage exceeded 64 KB.")
    if not line.endswith(b"\n") or b"\n" in line[:-1]:
        raise PluginError("Invalid plugin storage response.")
    try:
        value = json.loads(line[:-1].decode("utf-8"), parse_constant=_no_constant)
        size = len(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8"))
    except (ValueError, RecursionError):
        raise PluginError("Plugin storage must be valid JSON.") from None
    if size > MAX_STORAGE:
        raise PluginError("Plugin storage exceeded 64 KB.")
    pending = [(value, 0)]
    while pending:
        item, depth = pending.pop()
        if isinstance(item, (dict, list)):
            if depth >= MAX_STORAGE_DEPTH:
                raise PluginError("Plugin storage exceeded 100 nested objects or arrays.")
            pending.extend((child, depth + 1) for child in (item.values() if isinstance(item, dict) else item))
    return value


def _page(value):
    """A saved page's text: a path in the project (Dom's header line dropped), or the text itself."""
    if os.path.isfile(value):
        with open(value, encoding="utf-8") as file:
            text = file.read()
        return text.split("\n", 1)[1] if text.startswith(_HEADER) else text
    return value


def _run(boot, request, folder):
    # -B: no __pycache__ in plugin/, which would be committed and then refused as not plugin source.
    return subprocess.run([sys.executable, "-I", "-S", "-B", "-c", boot], input=(json.dumps(request) + "\n").encode(),
                          capture_output=True, timeout=SECONDS, cwd=folder, env={"PATH": "/usr/bin:/bin"})


def _secrets(folder):
    """The fake value for each saved secret plugin.toml declares, as a trial hands them."""
    try:
        import tomllib
        with open(os.path.join(folder, "plugin.toml"), "rb") as file:
            names = tomllib.load(file).get("secrets", [])
    except (ImportError, OSError, ValueError):
        return {}
    return {name: TRIAL_SECRET for name in names if isinstance(name, str)} if isinstance(names, list) else {}


def _exchange(request, folder, structured, storage, web=None):
    folder = os.path.abspath(folder)
    if secrets := _secrets(folder):
        request = {**request, "secrets": secrets}
    main = os.path.join(folder, "main.py")
    if not web:
        done = _run(_BOOT.format(lib=LIB, folder=folder, web="", main=main), request, folder)
    else:
        with tempfile.TemporaryDirectory(prefix="domtest-") as directory:
            pages = os.path.join(directory, "pages.json")
            with open(pages, "w", encoding="utf-8") as file:
                json.dump({url: _page(value) for url, value in web.items()}, file)
            boot = _BOOT.format(lib=LIB, folder=folder, web="exec({!r}); ".format(_WEB.format(pages=pages)), main=main)
            done = _run(boot, request, folder)
    if len(done.stdout) > MAX_OUTPUT + (MAX_STORAGE + 1 if storage else 0):
        raise PluginError("Plugin output exceeded 16 KB.")
    if done.returncode:
        raise PluginError("the plugin process failed (exit {}): {}".format(
            done.returncode, done.stderr[-1000:].decode("utf-8", "replace")))
    if not storage:
        return _answer(done.stdout, structured), _NO_STORAGE
    first, separator, stored = done.stdout.partition(b"\n")
    result = _answer(first + separator, structured)
    return result, (_storage(stored) if stored else _NO_STORAGE)


def call(kind, name=None, args=None, *, scope="owner_dm", folder="plugin", web=None, online=False):
    """Call the plugin in `folder` (plugin/ of the project the tests run in) once; return its result. `web` serves
    saved pages to urlopen, for a network plugin. `online` runs the self-test as the owner's live check does, where
    `_dom.online()` is true (still offline here: give `web` the pages its real fetch opens)."""
    request = _request(kind, name, args, scope) | ({"online": True} if online else {})
    result, _ = _exchange(request, folder, kind in ("panel", "self_test"), False, web)
    if kind == "self_test":
        if not result.get("self_test"):
            raise PluginError("the plugin has no self_test")
        return result["output"]
    return result


def call_storage(kind, name=None, args=None, *, storage=None, scope="owner_dm", folder="plugin"):
    """As call, for a plugin with storage = true: it gets `storage` and the result comes with what it saved (None when
    it saved nothing)."""
    result, stored = _exchange({**_request(kind, name, args, scope), "storage": storage}, folder,
                               kind in ("panel", "self_test"), True)
    if kind == "self_test":
        result = result["output"]
    return result, None if stored is _NO_STORAGE else stored
