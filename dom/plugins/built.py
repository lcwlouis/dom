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
import re
import tarfile
import time
from dataclasses import dataclass, field
from importlib.resources import files
from typing import IO

from dom.plugins.manifest import MAX_BYTES, MAX_FILES, MAX_PARAMETERS, Plugin, validate_plugin
from dom.plugins.pages import callable_tools
from dom.plugins.runner import PluginBusy, PluginError, PluginRunner, PluginsUnavailable
from dom.plugins.trial import test_run
from dom.skills import _visible

log = logging.getLogger(__name__)
FOLDER = "plugin/"  # what ships: the plugin's own files in the project
TEST_FILE = re.compile(r"tests/(?:[^/]+/)*test_[^/]*\.py")
TESTS_KEPT = 50  # test files listed on the review page
TESTS_SHOWN = 128 * 1024  # of their text, in all
BUSY_TRIES = 20  # one plugin process at a time: a trial waits up to this many seconds for a call to end
PROBLEM_LIMIT = 160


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


QUOTED = re.compile(r"""(["'`]).*?(?:\1|$)""")
DETAIL = re.compile(r":\s.*")
LONG_WORD = re.compile(r"\S{33,}")


def _problem(error: Exception) -> str:
    """Why plugin/ was refused, for a receipt line. The plugin rules' words stay; what the engine wrote does not: quoted
    text and anything after a colon (the names of unknown keys, the place of a TOML error) are cut, and so is any word
    longer than a plugin name. So no instruction or link written into plugin.toml becomes Dom's words."""
    text = " ".join("".join(char if _visible(char) else " " for char in str(error)).split())
    text = LONG_WORD.sub("…", DETAIL.sub("", QUOTED.sub("…", text))).strip()
    return text[:PROBLEM_LIMIT] or "it was refused"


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
    for attempt in range(BUSY_TRIES):
        try:
            found["trial"] = test_run(runner, plugin)
            break
        except PluginBusy:
            sleep(1)
        except PluginsUnavailable as error:
            log.warning("the plugin check of %s could not run its trial (%s)", name, error)
            found["error"] = "unavailable"
            return checked
    else:
        found["error"] = "busy"
        return checked
    trial = found["trial"]
    if trial["error"] is not None:
        found["error"] = "trial"
    elif trial["label"] != "self-test":
        found["error"] = "no_self_test"
    return checked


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
