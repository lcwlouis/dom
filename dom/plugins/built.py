"""The `plugin` receipt check of a plugin build (plugins-as-builds spec §2).

It runs after the tests, in `dom.desktop.build.verify`, on the commit's files alone: the tar the checks already read
out of the project's git objects. It reads `plugin/` from it, validates those bytes on this machine with the same rules
a hand-made plugin meets (`validate_plugin`, which only parses), and then runs the same trial `registry.draft` runs
(`trial.test_run`), in Bubblewrap or, where there is none, in the container runner. Plugin code runs only there:
offline, with disposable empty storage. The result is facts and fixed keys; what the plugin printed is kept for the
card's preview but never becomes a receipt line (dom.projects.plugin_lines).

`lib` is what the plugin project's tests get on their path, in the check container and in the engine's own test runs:
Dom's `_dom` and `domtest`, never shipped with the plugin.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tarfile
import time
from dataclasses import dataclass, field
from importlib.resources import files
from typing import IO

from dom.plugins.manifest import MAX_BYTES, MAX_FILES, MAX_PARAMETERS, Plugin, plain_refusal, read_files, validate_plugin
from dom.plugins.pages import callable_tools
from dom.plugins.runner import PluginBusy, PluginError, PluginRunner, PluginsUnavailable
from dom.plugins.trial import test_run

log = logging.getLogger(__name__)
FOLDER = "plugin/"  # what ships: the plugin's own files in the project
TEST_FILE = re.compile(r"tests/(?:[^/]+/)*test_[^/]*\.py")
TESTS_KEPT = 50  # test files listed on the review page
TESTS_SHOWN = 128 * 1024  # of their text, in all
BUSY_TRIES = 20  # one plugin process at a time: a trial waits up to this many seconds for a call to end


def lib() -> dict[str, str]:
    """The files a plugin project's tests import from Dom: `_dom` as the sandbox mounts it, and `domtest`."""
    package = files("dom.plugins")
    return {
        "_dom/__init__.py": package.joinpath("dom_plugin.py").read_text(encoding="utf-8"),
        "domtest.py": package.joinpath("domtest.py").read_text(encoding="utf-8"),
    }


def read_archive(archive: IO[bytes]) -> tuple[dict[str, bytes], dict[str, str]]:
    """The commit's `plugin/` files, from the start of the checks' tar, and its tests/test_*.py as text for the review
    page (they are never shipped; past TESTS_SHOWN bytes in all, a file's text is left out). Reads at most the plugin
    limits' worth of plugin bytes: more files or bytes are refused, as validate_plugin would."""
    plugin: dict[str, bytes] = {}
    tests: dict[str, str] = {}
    size = shown = 0
    archive.seek(0)
    with tarfile.open(fileobj=archive, mode="r|") as tar:
        for member in tar:
            if TEST_FILE.fullmatch(member.name) and member.isfile() and len(tests) < TESTS_KEPT:
                text = ""
                if shown + member.size <= TESTS_SHOWN and (handle := tar.extractfile(member)) is not None:
                    text = handle.read(member.size).decode("utf-8", errors="replace")
                    shown += member.size
                tests[member.name] = text
            if not member.name.startswith(FOLDER):
                continue
            if not member.isfile() or len(plugin) >= MAX_FILES or size + member.size > MAX_BYTES:
                raise ValueError("Plugins are limited to 15 regular files and 320 KB in total, with a page.")
            handle = tar.extractfile(member)
            data = handle.read(member.size + 1) if handle is not None else b""
            if len(data) != member.size:
                raise ValueError("A plugin file could not be read out of the commit.")
            size += len(data)
            plugin[member.name[len(FOLDER):]] = data
    return plugin, tests


def _problem(error: Exception) -> str:
    """Why plugin/ was refused, for a receipt line: the loader's words, never the plugin's (manifest.plain_refusal)."""
    return plain_refusal(error)


def surfaces(plugin: Plugin) -> dict:
    manifest = plugin.manifest
    return {
        "tools": [tool.name for tool in manifest.tools], "commands": [command.name for command in manifest.commands],
        "panels": [panel.id for panel in manifest.panels], "network": manifest.network, "storage": manifest.storage,
        "page": None if manifest.page is None else {
            "title": manifest.page.title, "scopes": list(manifest.page.scopes), "send": manifest.page.send,
            "uploads": manifest.page.uploads,
        },
    }


@dataclass
class Checked:
    """What the plugin check found: the receipt's `plugin` facts, the plugin when its bytes are valid, and the
    project's tests as text (for the review page, never shipped)."""

    found: dict
    plugin: Plugin | None = None
    tests: dict[str, str] = field(default_factory=dict)
    shots: dict[int, bytes] = field(default_factory=dict)  # the page check's screenshots, by width


def check(runner: PluginRunner | None, archive: IO[bytes], name: str, *, sleep=time.sleep) -> Checked:
    """The plugin check on the commit's tar. Blocks: call it through a thread."""
    found: dict = {"name": name, "error": None}
    try:
        files_found, tests = read_archive(archive)
        plugin = validate_plugin(name, files_found)
    except (ValueError, tarfile.TarError, OSError, RecursionError) as error:
        found.update(error="invalid", problem=_problem(error))
        return Checked(found)
    found["tests"] = len(tests)
    checked = Checked(found, plugin, tests)
    found.update(hash=plugin.hash, files=len(plugin.files), bytes=sum(map(len, plugin.files.values())),
                 surfaces=surfaces(plugin))
    if not found["tests"]:
        found["error"] = "no_tests"
        return checked
    if runner is None:
        found["error"] = "unavailable"
        return checked
    found["runner"] = runner.kind
    trial(runner, plugin, found, sleep=sleep)
    return checked


def trial(runner: PluginRunner, plugin: Plugin, found: dict, *, sleep=time.sleep) -> None:
    """The trial of a valid plugin, as `registry.draft` runs it, into `found`: its `trial`, and `error` when it could
    not run ("unavailable", "busy") or did not pass ("trial", "no_self_test"). Blocks: call it through a thread."""
    for attempt in range(BUSY_TRIES):
        try:
            found["trial"] = test_run(runner, plugin)
            break
        except PluginBusy:
            sleep(1)
        except PluginsUnavailable as error:
            log.warning("the plugin check of %s could not run its trial (%s)", plugin.manifest.name, error)
            found["error"] = "unavailable"
            return
    else:
        found["error"] = "busy"
        return
    result = found["trial"]
    if result["error"] is not None:
        found["error"] = "trial"
    elif result["label"] != "self-test":
        found["error"] = "no_self_test"


# ---- the same checks on the working files, while the build is still on (dom.desktop.build.self_check) ---------------


def _open_below(root: int, parts: tuple[str, ...]) -> int:
    """A folder below an open one, each part opened without following a link. OSError when one is missing."""
    fd = os.dup(root)
    try:
        for part in parts:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def read_working(project: int, name: str) -> Plugin:
    """The plugin as the build left plugin/ in its project folder (an open descriptor), through the loader's own rules
    (manifest.read_files and validate_plugin): ValueError says exactly why it would be refused. Blocks."""
    try:
        folder = _open_below(project, ("plugin",))
    except FileNotFoundError:
        raise ValueError("There is no plugin/ folder in the project.") from None
    except NotADirectoryError:
        raise ValueError("plugin/ must be a folder, not a file or a link.") from None
    try:
        return validate_plugin(name, read_files(folder))
    finally:
        os.close(folder)


WALK_LIMIT = 2000  # entries looked at under tests/


def working_tests(project: int) -> int:
    """How many tests/test_*.py files the project folder (an open descriptor) has, as the receipt counts them; links
    are not followed. Blocks."""
    try:
        top = _open_below(project, ("tests",))
    except OSError:
        return 0
    count = seen = 0
    stack = [(top, "tests/")]
    try:
        while stack:
            folder, prefix = stack.pop()
            try:
                with os.scandir(folder) as listing:
                    for entry in listing:
                        seen += 1
                        if seen > WALK_LIMIT:
                            return count
                        if entry.is_dir(follow_symlinks=False):
                            try:
                                child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
                            except OSError:
                                continue
                            stack.append((child, f"{prefix}{entry.name}/"))
                        elif entry.is_file(follow_symlinks=False) and TEST_FILE.fullmatch(prefix + entry.name):
                            count += 1
            finally:
                os.close(folder)
    finally:
        for folder, _ in stack:
            os.close(folder)
    return count


CALL_RESULT = 16 * 1024  # of a tool's text, back to the page


def page_caller(runner: PluginRunner | None, plugin: Plugin):
    """What answers a page's calls in the page check: one of the plugin's own tools offered in the page's first scope,
    run offline on the staged bytes with disposable empty storage (PluginRunner.page_call). (ok, text)."""
    assert plugin.manifest.page is not None
    tools = callable_tools(plugin, plugin.manifest.page.scopes[0])

    async def call(tool: object, args: object) -> tuple[bool, str]:
        if not isinstance(tool, str) or tool not in tools:
            return False, "This tool is not offered here."
        if not isinstance(args, dict) or len(json.dumps(args, ensure_ascii=False).encode("utf-8")) > MAX_PARAMETERS:
            return False, "A call's args must be an object of at most 4 KB."
        if runner is None:
            return False, "The plugin sandbox is not available."
        for attempt in range(BUSY_TRIES):
            try:
                result = await asyncio.to_thread(runner.page_call, plugin, tool, args)
            except PluginBusy:
                await asyncio.sleep(1)
                continue
            except PluginError as error:
                return False, str(error)[:300] or "The call failed."
            return True, str(result)[:CALL_RESULT]
        return False, "The plugin sandbox stayed busy."

    return call
