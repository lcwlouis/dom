"""Dom's test helper for plugin projects. It is on the tests' path, next to Dom's `_dom`, and is never shipped.

A test never imports plugin/main.py. It calls the plugin the way Dom's sandbox does: one request line on stdin to a
fresh `python3 -I -S -B` running plugin/main.py, and one JSON line back.

    import domtest
    domtest.call("tool", "roll", {"sides": 6})       # a tool's text
    domtest.call("command", "roll", "2d6")           # a command's text (scope "owner_dm" unless given)
    domtest.call("panel", "summary")                 # a panel's dict
    domtest.call("self_test")                        # the self-test's text or None
    domtest.call_storage("tool", "add", {"n": 1}, storage={"total": 2})  # (text, the storage it saved or None)

A plugin that reports an error raises domtest.PluginError with its message. Standard library only.
"""

import json
import os
import subprocess
import sys

LIB = os.path.dirname(os.path.abspath(__file__))  # where `_dom` is
SECONDS = 30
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


def _exchange(request, folder):
    folder = os.path.abspath(folder)
    boot = _BOOT.format(lib=LIB, folder=folder, main=os.path.join(folder, "main.py"))
    # -B: no __pycache__ in plugin/, which would be committed and then refused as not plugin source.
    done = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", boot], input=json.dumps(request) + "\n",
                          capture_output=True, text=True, timeout=SECONDS, cwd=folder, env={"PATH": "/usr/bin:/bin"})
    lines = done.stdout.splitlines()
    if done.returncode or not lines:
        raise PluginError(f"the plugin process failed (exit {done.returncode}): {done.stderr[-1000:]}")
    answer = json.loads(lines[0])
    if answer.get("ok") is not True:
        raise PluginError(answer.get("error") or "the plugin reported an error")
    stored = json.loads(lines[1]) if len(lines) > 1 else _NO_STORAGE
    return answer["result"], stored


def call(kind, name=None, args=None, *, scope="owner_dm", folder="plugin"):
    """Call the plugin in `folder` (plugin/ of the project the tests run in) once; return its result."""
    result, _ = _exchange(_request(kind, name, args, scope), folder)
    if kind == "self_test":
        if not result.get("self_test"):
            raise PluginError("the plugin has no self_test")
        return result["output"]
    return result


def call_storage(kind, name=None, args=None, *, storage=None, scope="owner_dm", folder="plugin"):
    """As call, for a plugin with storage = true: it gets `storage` and the result comes with what it saved (None when
    it saved nothing)."""
    result, stored = _exchange({**_request(kind, name, args, scope), "storage": storage}, folder)
    if kind == "self_test":
        result = result["output"]
    return result, None if stored is _NO_STORAGE else stored
