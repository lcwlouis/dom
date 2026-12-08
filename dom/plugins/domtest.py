"""Dom's test helper for plugin projects. It is on the tests' path, next to Dom's `_dom`, and is never shipped.

A test never imports plugin/main.py. It calls the plugin the way Dom's sandbox does: one request line on stdin to a
fresh `python3 -I -S -B` running plugin/main.py, and one JSON line back.

    import domtest
    domtest.call("tool", "roll", {"sides": 6})       # a tool's text
    domtest.call("command", "roll", "2d6")           # a command's text (scope "owner_dm" unless given)
    domtest.call("panel", "summary")                 # a panel's dict
    domtest.call("self_test")                        # the self-test's text or None
    domtest.call_storage("tool", "add", {"n": 1}, storage={"total": 2})  # (text, the storage it saved or None)

A plugin that reports an error raises domtest.PluginError with its message, and so does an answer Dom's sandbox would
refuse (over 16 KB, not one JSON line of the right shape, storage that is not JSON within 64 KB). Standard library only.
"""

import json
import os
import subprocess
import sys

LIB = os.path.dirname(os.path.abspath(__file__))  # where `_dom` is
SECONDS = 30
MAX_OUTPUT = 16 * 1024  # as Dom's sandbox: dom.plugins.runner
MAX_STORAGE = 64 * 1024
MAX_STORAGE_DEPTH = 100
_NO_STORAGE = object()
_BOOT = ("import runpy, sys; sys.path.insert(0, {lib!r}); sys.path.append({folder!r}); "
         "runpy.run_path({main!r}, run_name='__main__')")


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


def _exchange(request, folder, structured, storage):
    folder = os.path.abspath(folder)
    boot = _BOOT.format(lib=LIB, folder=folder, main=os.path.join(folder, "main.py"))
    # -B: no __pycache__ in plugin/, which would be committed and then refused as not plugin source.
    done = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", boot], input=(json.dumps(request) + "\n").encode(),
                          capture_output=True, timeout=SECONDS, cwd=folder, env={"PATH": "/usr/bin:/bin"})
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


def call(kind, name=None, args=None, *, scope="owner_dm", folder="plugin"):
    """Call the plugin in `folder` (plugin/ of the project the tests run in) once; return its result."""
    result, _ = _exchange(_request(kind, name, args, scope), folder, kind in ("panel", "self_test"), False)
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
