"""The acceptance run (R2): before Dom calls a plugin with a page ready, his own code uses the page the way people
will, and the builder never grades its own work.

It runs after the plugin's trial and page check pass, in the same kind of throwaway check container as the page check
(dom.desktop.checks `run_page`; the browser half is `accept` in check_helper.py), with the plugin's calls answered in
its plugin sandbox (PluginRunner.page_call). The state is throwaway: one JSON blob per chat partition, in memory here,
written by the plugin exactly as a live call writes Dom's store, and split by the very rule live calls use
(runner.storage_partition). Nothing is kept, and nothing but loopback is reached.

The script is derived from the page's manifest, for a page that keeps storage: viewers A and B share a chat, C is in
another one (the page's group scope when it has one). Each "world" starts empty:

1. A presses the page's first button, and the press is kept: A sees it again after reopening the page.
2. B sees A's press, and A sees B's.
3. C, in another chat, never sees or changes A and B's state.
4. A and B, both looking at the same state, press at once: neither press is lost.
5. A's press reaches the plugin but the answer is lost (the connection dropped), and A presses again: it counts once.

What viewers see is compared as text (the frame's visible text), never shown or kept: the receipt says only which step
failed, in Dom's words. A step that could not run (no plugin sandbox, no check container or browser, the run cut off)
makes the result "unverified", never "passed".
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass

from dom import projects
from dom.desktop import checks
from dom.plugins import pages
from dom.plugins.manifest import MAX_PARAMETERS, Plugin
from dom.plugins.runner import PluginBusy, PluginError, PluginsUnavailable, storage_partition

log = logging.getLogger(__name__)

ACCEPT_SECONDS = 300  # the whole run: about fifteen page opens and seven presses
CALL_RESULT = 16 * 1024  # of a tool's text, back to the page (as the page check)
BUSY_TRIES = 20
DROPPED = "The connection dropped. Try again."

PASSED, FAILED, UNVERIFIED, SKIPPED = "passed", "failed", "unverified", "skipped"
# Why it failed, could not run or was not run: keys of projects.ACCEPTANCE_REASONS, which says them in Dom's words.
# What the builder is told to do about a failure, in its fix round (`problem`).
FIXES = {
    "missing_page": "Add the [page] the brief asked for.",
    "no_button": "Give the page a button for its main action, first in the page.",
    "inert": "The page's first button should be its main action, calling a tool that saves with save_storage.",
    "lost_write": "Save with save_storage in the tool the press calls, and have the page show the saved state when it "
                  "opens (call a tool that reads it on dom:ready).",
    "not_shared": "Keep the state per chat, not per viewer: everyone in the chat shares the one storage blob.",
    "leak": "Keep each chat's state in its own storage: never key it by anything the page sends.",
    "lost_update": "Let the tool change the stored state (add one to what is stored), never set a value the page "
                   "worked out from what it showed.",
    "retry": "Send an id with each press and keep it until the call succeeds; have the tool ignore an id it has seen.",
}

# Made-up chats: two groups, two friends' DMs, or the owner's DM (one chat, so C is left out there).
CHATS = {"group": (-1000000000101, -1000000000102), "friend_dm": (71001, 71002), "owner_dm": (70001, None)}


@dataclass(frozen=True)
class Viewer:
    tab: str  # its browser tab and shell: letter and world, such as "a1"
    world: int  # a fresh, empty set of storage blobs
    chat: int
    id: str  # what the page knows the viewer by (dom.viewer.id)


def _scope(plugin: Plugin) -> str:
    """The chat kind the run uses: a group, where viewers share a chat, whenever the page is offered in one."""
    scopes = plugin.manifest.page.scopes
    return "group" if "group" in scopes else scopes[0]


def script(plugin: Plugin) -> tuple[str, dict[str, Viewer], list[dict]]:
    """The run for this page: (its scope, the viewers by tab, the steps). A read step's "name" is what it is called
    in `judge`; a press may "drop" its first call's answer."""
    scope = _scope(plugin)
    first, other = CHATS[scope]
    shared = scope == "group"  # in a DM, B is A again in another tab: only a group has two people in one chat
    viewers: dict[str, Viewer] = {}

    def viewer(letter: str, world: int) -> str:
        who = "a" if letter == "b" and not shared else letter
        chat = other if letter == "c" else first
        tab = f"{letter}{world}"
        viewers[tab] = Viewer(tab, world, chat, f"viewer-{who}-{abs(chat) % 1000}")
        return tab

    a1, b1, a2, b2, a3 = viewer("a", 1), viewer("b", 1), viewer("a", 2), viewer("b", 2), viewer("a", 3)
    c1 = viewer("c", 1) if other is not None else None
    steps: list[dict] = []
    add = lambda do, tab, **more: steps.append({"do": do, "tab": tab, **more})  # noqa: E731

    def look(tab: str, name: str) -> None:
        add("open", tab)
        add("read", tab, name=name)
        add("close", tab)

    # World 1: A's press is kept and shared with B; B's with A; C's chat stays apart.
    look(a1, "a0")
    look(b1, "b0")
    if c1:
        look(c1, "c0")
    add("open", a1)
    add("press", a1, name="press_a")
    add("read", a1, name="a_pressed")
    add("close", a1)
    look(a1, "a1")
    add("open", b1)
    add("read", b1, name="b1")
    add("press", b1, name="press_b")
    add("close", b1)
    look(a1, "a2")
    if c1:
        add("open", c1)
        add("read", c1, name="c1")
        add("press", c1, name="press_c")
        add("close", c1)
        look(a1, "a2_after_c")
    # World 2: A and B both look at the empty state, then press one after the other.
    add("open", a2)
    add("open", b2)
    add("press", a2, name="race_a")
    add("press", b2, name="race_b")
    add("close", a2)
    add("close", b2)
    look(a2, "race")
    # World 3: A's first press reaches the plugin and its answer is lost; A presses again.
    add("open", a3)
    add("press", a3, name="dropped", drop=True)
    add("press", a3, name="retried")
    add("close", a3)
    look(a3, "retry")
    return scope, viewers, steps


@dataclass
class Run:
    """What the run saw, step by step: Dom's own records of each press and its calls, and each read's text."""

    reads: dict[str, str | None]
    pressed: dict[str, bool]
    oks: dict[str, int]  # calls answered ok, by the name of the press they came in
    writes: dict[str, int]  # calls that changed their chat's blob, by press
    gap: str | None = None


def judge(run: Run, isolated: bool) -> tuple[str, str | None]:
    """The verdict and its reason key: the first step of the script that failed, or unverified when one could not
    run."""
    if run.gap is not None:
        return UNVERIFIED, run.gap
    seen = run.reads
    if any(text is None for text in seen.values()):
        return UNVERIFIED, "incomplete"
    if not run.pressed.get("press_a"):
        return FAILED, "no_button"
    if not run.writes.get("press_a"):
        changed = seen["a_pressed"] != seen["a0"] and run.oks.get("press_a")
        return FAILED, "lost_write" if changed else "inert"
    if seen["a1"] == seen["a0"]:
        return FAILED, "lost_write"
    if seen["b1"] == seen["b0"] or seen["a2"] == seen["a1"]:
        return FAILED, "not_shared"
    if isolated and (seen["c1"] != seen["c0"] or seen["a2_after_c"] != seen["a2"]):
        return FAILED, "leak"
    if seen["race"] != seen["a2"]:
        return FAILED, "lost_update"
    if seen["retry"] != seen["a1"]:
        return FAILED, "retry"
    return PASSED, None


def result(verdict: str, reason: str | None, calls: int = 0) -> dict:
    """The receipt's record of the run: fixed keys only, never the page's text."""
    return {"result": verdict, "reason": reason, "calls": calls}


async def run(runner, plugin: Plugin, user: tuple[int, int], plugins, *, wants_page: bool = False,
              partition=storage_partition) -> dict | None:
    """The acceptance run of a plugin whose trial and page check passed. None when it has nothing to accept (no page,
    and none was asked for). `runner` starts the check container (checks.Docker); `plugins` is the plugin runner the
    calls run in. `partition` is the storage rule under test: live calls' own, unless a test swaps it."""
    page = plugin.manifest.page
    if page is None:
        return result(FAILED, "missing_page") if wants_page else None
    if not plugin.manifest.storage:
        return result(SKIPPED, "stateless")
    if plugins is None:
        return result(UNVERIFIED, "no_sandbox")
    if runner is None:
        return result(UNVERIFIED, "no_browser")
    try:
        frame = pages.frame_document(plugin)
    except ValueError:
        return result(UNVERIFIED, "incomplete")  # the page check refuses such a page first
    scope, viewers, steps = script(plugin)
    shells = {tab: pages.shell_document(page.title, f"/{tab}/f", {
        "call": f"/{tab}/api/call", "viewer": {"scope": scope, "owner": scope == "owner_dm", "id": viewer.id}})
        for tab, viewer in viewers.items()}
    spec = {"shells": shells, "shell_csp": pages.shell_csp("'self'"), "frame": frame,
            "frame_csp": f"{pages.FRAME_CSP}; sandbox {pages.SANDBOX}",
            "steps": [{"do": step["do"], "tab": step["tab"]} for step in steps]}
    tools = pages.callable_tools(plugin, scope)
    blobs: dict[tuple[int, int | None], str] = {}
    seen = Run(reads={}, pressed={}, oks={}, writes={})

    async def call(viewer: Viewer, tool: object, args: object) -> tuple[bool, str, bool]:
        """(ok, text, whether the chat's blob changed): the viewer's call, in their chat's blob."""
        if not isinstance(tool, str) or tool not in tools:
            return False, "This tool is not offered here.", False
        if not isinstance(args, dict) or len(json.dumps(args, ensure_ascii=False).encode("utf-8")) > MAX_PARAMETERS:
            return False, "A call's args must be an object of at most 4 KB.", False
        key = (viewer.world, partition(scope, viewer.chat))
        before = blobs.get(key)
        storage = (lambda: blobs.get(key), lambda value: blobs.__setitem__(key, value))
        for _ in range(BUSY_TRIES):
            try:
                text = await asyncio.to_thread(plugins.page_call, plugin, tool, args, storage)
            except PluginBusy:
                await asyncio.sleep(1)
                continue
            except PluginsUnavailable:
                seen.gap = seen.gap or "no_sandbox"
                return False, "The plugin sandbox is not available.", False
            except PluginError as error:
                return False, str(error)[:300] or "The call failed.", False
            return True, str(text)[:CALL_RESULT], blobs.get(key) != before
        seen.gap = seen.gap or "no_sandbox"
        return False, "The plugin sandbox stayed busy.", False

    calls = 0
    dropped: set[int] = set()
    try:
        if prepare := getattr(runner, "prepare", None):
            await prepare()
        handle = await runner.start("accept", {"action": "accept"}, user=user, stdin=asyncio.subprocess.PIPE,
                                    limit=ACCEPT_SECONDS)
    except checks.CheckError:
        return result(UNVERIFIED, "no_browser")
    try:
        stdin = handle.process.stdin
        stdin.write(json.dumps(spec).encode() + b"\n")
        await stdin.drain()
        end = time.monotonic() + ACCEPT_SECONDS
        while True:
            answer = await checks._line(handle, max(1.0, end - time.monotonic()))
            if isinstance(request := answer.get("call"), dict):
                index, viewer = request.get("step"), viewers.get(request.get("tab"))
                step = steps[index] if type(index) is int and 0 <= index < len(steps) else None
                if viewer is None or step is None or step["tab"] != viewer.tab:
                    ok, text, wrote = False, "The call failed.", False
                else:
                    ok, text, wrote = await call(viewer, request.get("tool"), request.get("args"))
                    if "name" in step and step["do"] == "press":
                        seen.oks[step["name"]] = seen.oks.get(step["name"], 0) + ok
                        seen.writes[step["name"]] = seen.writes.get(step["name"], 0) + wrote
                    if step.get("drop") and index not in dropped:  # it ran; the page hears the line went down
                        dropped.add(index)
                        ok, text = False, DROPPED
                calls += 1
                stdin.write(json.dumps({"id": request.get("id"), "ok": ok, "result" if ok else "error": text}).encode()
                            + b"\n")
                await stdin.drain()
            elif type(index := answer.get("pressed")) is int and 0 <= index < len(steps):
                if name := steps[index].get("name"):
                    seen.pressed[name] = answer.get("found") is True
            elif type(index := answer.get("read")) is int and 0 <= index < len(steps):
                if name := steps[index].get("name"):
                    seen.reads[name] = answer["text"] if isinstance(answer.get("text"), str) else None
            elif answer.get("done") is True:
                break
            else:
                raise checks._failure(answer)
    except checks.CheckError as error:
        log.info("plugin %s: the acceptance run stopped (%s)", plugin.manifest.name, error.key)
        return result(UNVERIFIED, "no_browser" if error.key == "runner" else "incomplete", calls)
    except (BrokenPipeError, ConnectionResetError):
        return result(UNVERIFIED, "incomplete", calls)
    finally:
        await runner.stop(handle)
    expected = [step["name"] for step in steps if "name" in step and step["do"] == "read"]
    if any(name not in seen.reads for name in expected):
        seen.gap = seen.gap or "incomplete"
    verdict, reason = judge(seen, isolated=any(viewer.tab.startswith("c") for viewer in viewers.values()))
    return result(verdict, reason, calls)


def problem(found: dict | None) -> str | None:
    """A failed run, for the builder's fix round: what failed and what to do about it. None unless it failed (an
    unverified run is not the builder's to fix)."""
    if not isinstance(found, dict) or found.get("result") != FAILED:
        return None
    reason = found.get("reason")
    return (f"Dom's acceptance run, which uses the page as several viewers in two chats, failed: "
            f"{projects.ACCEPTANCE_REASONS.get(reason, 'a step failed')}. {FIXES.get(reason, '')}").strip()


def passes(found: object) -> bool:
    """Whether a receipt's acceptance record lets the plugin be called ready: passed, or nothing to accept (no state
    to share). Unverified is never a pass."""
    return isinstance(found, dict) and found.get("result") in (PASSED, SKIPPED)
