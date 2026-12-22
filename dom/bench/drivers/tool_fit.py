"""The `tool_fit` driver and the `tools.fit.<name>` cases (spec §3.4, §6.1).

Each entry of `tests/fixtures/bench/tool_fit.toml` becomes one full-tier case: a turn whose newest message asks for
what one chat tool does. The turn runs as `turn` runs it, with `dom.dispatch.enabled_tools` patched so the case's
scope offers the target tool (replacing a same-name tool, so the two `files` and two `booking` tools are told apart),
and with the target's handler swapped for the entry's canned result, so nothing outside the world is reached and every
fit turn sees the same answer. A tool not offered in the world comes `from` a Dom constant (a `Tool`, or a list of
them such as `dom.t3.tools.TOOLS`), a builder (`dom.booking.offered`, run with Google connected and every switch on),
or a plugin folder built through `dom.plugins.tools._tool`.

A canned result is the entry's `result` (literal text, or a Dom constant such as a tool's own reply note), fenced as
outside content with `untrusted` when `fenced`, after the `note` constant Dom's own handler puts before it.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import tomllib
from contextlib import nullcontext
from dataclasses import replace
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

from dom import capabilities, dispatch
from dom.bench.cases import CHECKOUT, CONSTANT, resolve
from dom.bench.checks.tools import issued_ids, was_issued
from dom.bench.drivers import register_driver
from dom.bench.drivers.turns import turn
from dom.desktop.tools import untrusted
from dom.google import SWITCHES
from dom.google_tools import _range, lookup_hint
from dom.plugins import tools as plugin_tools
from dom.plugins.manifest import validate_plugin
from dom.tools import Tool

FIT_AT = "2026-03-04T11:20:00+08:00"  # a Wednesday morning, for an entry that names no `at`
FIT_LEVEL = "light"
FIT_MAX_CALLS = 4
_GOOGLE_FIT = {
    "calendar": ("calendar_read", "calendar_write"), "gmail": ("gmail_read", "gmail_drafts"),
    "drive": ("drive_files",), "contacts": ("contacts_read",),
}
FIT_BUDGET = {"output_tokens": 1000, "seconds_20": 55, "seconds_60": 21}
# Every fit turn is the owner's (or a friend's) chat turn: the call ids every turn observes.
FIT_COVERS = ("kind:chat", "call:dom/agent.py::run_turn.complete#3", "call:dom/dispatch.py::Dispatcher._run_turn#1")
# The Google tools whose rows carry an id the model takes to a later call: the arguments that name one, how long Google's
# own ids are, where one sits in a row (Gmail and Drive first, Calendar last), and where a bad one is told to come from.
ID_ARGS = {"gmail": ("message_id",), "calendar": ("event_id",), "drive": ("file",)}
_ID_LENGTH = {"gmail": 16, "calendar": 26, "drive": 33}
_ROW_ID = {"gmail": "[id {id}] {row}", "calendar": "{row} [id {id}]", "drive": "[file id {id}] {row}"}
_FROM = {"gmail": "a search", "calendar": "a calendar list", "drive": "a list"}
REQUIRED_KEYS = frozenset({"name", "tool", "site", "message", "result", "reply"})
ENTRY_KEYS = REQUIRED_KEYS | frozenset({
    "chat", "who", "at", "arguments", "note", "fenced", "from", "plugin", "covers",
})


def answer(text: str) -> str:
    """Dom's final JSON answer with one bubble."""
    return json.dumps({"no_response": False, "react": None, "bubbles": [{"text": text}]})


def fit_cases(data: dict) -> list[dict]:
    """The raw `[[case]]` tables of `tool_fit.toml`'s `[[fit]]` entries, for the loader to check like any case."""
    cases = []
    for index, entry in enumerate(data.get("fit", []), start=1):
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            raise ValueError(f"tool_fit.toml entry {index}: a fit entry is a table with a name")
        if extra := sorted(set(entry) - ENTRY_KEYS):
            raise ValueError(f"tools.fit.{entry['name']}: unknown keys {', '.join(extra)}")
        if missing := sorted(REQUIRED_KEYS - set(entry)):
            raise ValueError(f"tools.fit.{entry['name']}: needs {', '.join(missing)}")
        tool = entry["tool"]
        fit = {key: entry[key] for key in ("tool", "result", "note", "fenced", "from", "plugin") if key in entry}
        lookup_checks = []
        if entry["name"] in {"calendar", "gmail", "drive", "booking", "self-inspect", "own-code"}:
            lookup_checks.append({"id": "fit-lookup", "kind": "lookup_answer", "name": tool,
                                  "action": entry["arguments"].get("action", ""), "hard": True})
        cases.append({
            "id": f"tools.fit.{entry['name']}", "section": "tools", "tier": "full", "driver": "tool_fit",
            "chat": entry.get("chat", "owner"), "at": entry.get("at", FIT_AT), "level": FIT_LEVEL,
            "max_calls": FIT_MAX_CALLS, "budget": dict(FIT_BUDGET),
            "covers": [entry["site"], *FIT_COVERS, *entry.get("covers", ())],
            "prompt_has": [entry["message"]],
            "message": {"who": entry.get("who", "owner"), "text": entry["message"]},
            "seed": {"fit": fit},
            "check": [
                {"id": "fit-arguments", "kind": "tool_args", "name": tool, "hard": True},
                {"id": "fit-result-read", "kind": "tool_result_ok", "name": tool},
                *follow_up_checks(tool),
                *lookup_checks,
                {"id": "final-answer", "kind": "actions_valid", "no_steps": ["malformed"]},
            ],
            "scripted": {"replies": [
                {"tool_calls": [{"name": tool, "arguments": entry.get("arguments", {})}]},
                {"content": answer(entry["reply"])},
            ]},
            # The model answers without the tool and persists if Dom asks it to correct the claim.
            "scripted_bad": {"replies": [{"content": answer(entry["reply"])} for _ in range(2)]},
        })
    return cases


def follow_up_checks(tool: str) -> list[dict]:
    """A Google tool's follow-ups are held to the ids its results issued, and an identical call is not rewarded."""
    if tool not in ID_ARGS:
        return []
    return [{"id": "fit-ids-issued", "kind": "tool_ids_issued", "name": tool, "id_args": list(ID_ARGS[tool]), "hard": True},
            {"id": "fit-no-repeats", "kind": "tool_no_repeats", "name": tool}]


def issue_ids(tool: str, text: str) -> str:
    """The rows of `text` as the Google tool lists them, each with an id of Google's length worked out from the row (every
    run issues the same). Rows that already carry an id, and a tool that has none to give, are left alone."""
    if tool not in ID_ARGS or issued_ids(text):
        return text
    rows = []
    for row in text.splitlines():
        found = hashlib.sha1(f"{tool}:{row}".encode()).hexdigest()[:_ID_LENGTH[tool]]
        rows.append(_ROW_ID[tool].format(id=found, row=row) if row.strip() else row)
    return "\n".join(rows)


def canned(fit: dict) -> str:
    """The entry's canned result, as Dom's own handler would shape it."""
    result = fit["result"]
    text = resolve(result) if CONSTANT.fullmatch(result) else result
    text = issue_ids(fit["tool"], text)
    if fit.get("fenced"):
        text = untrusted(text)
    if note := fit.get("note"):
        text = f"{resolve(note)}\n{text}"
    if fit["tool"] in ID_ARGS:
        text += "\n" + lookup_hint(fit["tool"])
    return text


def follow_up_handler(fit: dict, result: str):
    """The fitted tool's handler: `result` for a call naming no id (a first lookup); for one that does, the row that issued
    the id (a read) or the owner's approval (a calendar write), and an error when no result of this turn issued it, as
    Google answers an id it never gave. What a follow-up issues is issued from then on."""
    tool = fit["tool"]
    issued: set[str] = set()
    note = resolve(fit["note"]) + "\n" if fit.get("note") else ""

    async def answered(args: dict, ctx) -> str:
        named = [(key, args[key]) for key in ID_ARGS.get(tool, ()) if args.get(key) not in (None, "")]
        if tool not in ID_ARGS:
            return result
        lookup = "search" if tool == "gmail" else "list"
        if args.get("action") == lookup and not named:
            if tool == "calendar":
                try:
                    _range(args, ZoneInfo(ctx.app.config.timezone if ctx else "UTC"))
                except (ValueError, TypeError, OverflowError):
                    return "error: invalid calendar range"
            issued.update(issued_ids(result))
            return result
        if not named or args.get("action") not in (("move", "delete") if tool == "calendar" else ("read",)):
            return f"error: expected {lookup} or a follow-up with a listed id."
        for key, value in named:
            if not was_issued(value, issued, tool):
                return f"error: {key} was not found: take it from {_FROM[tool]} first."
        if args.get("action") in ("move", "delete"):
            return "Asked the owner to approve it."
        row = next((line for line in result.splitlines() if was_issued(named[0][1], issued_ids(line), tool)), result)
        return note + untrusted(row)

    return answered


async def target_tool(app, scope: str, fit: dict, offered: list[Tool]) -> Tool:
    """The tool the case fits: from the entry's plugin folder or `from`, else the one the scope already offers."""
    name = fit["tool"]
    if folder := fit.get("plugin"):
        path = CHECKOUT / folder
        files = {str(file.relative_to(path)): file.read_bytes() for file in sorted(path.rglob("*")) if file.is_file()}
        plugin = validate_plugin(tomllib.loads(files["plugin.toml"].decode())["name"], files)
        manifest = next(tool for tool in plugin.manifest.tools if plugin.tool_name(tool) == name)
        return plugin_tools._tool(app, plugin, manifest)
    if source := fit.get("from"):
        found = resolve(source)
        if callable(found) and not isinstance(found, Tool):
            found = await _built(app, scope, found)
        tools = [found] if isinstance(found, Tool) else list(found)
    else:
        tools = offered
    for tool in tools:
        if tool.name == name:
            return tool
    raise ValueError(f"tool {name!r} is not offered here, and the entry names no source for it")


async def _built(app, scope: str, builder) -> Any:
    """What `builder` returns for the case's scope, with Google connected and every switch on while it runs."""
    async def connected() -> dict:
        return {"status": "connected", "scopes": [scope_name for scope_name, _ in SWITCHES.values()],
                "switches": dict.fromkeys(SWITCHES, True), "notified": False, "connected_at": None, "last_error": ""}

    google = app.google
    real = google.state
    google.state = connected
    try:
        given = {"app": app, "scope": scope}
        found = builder(**{name: given[name] for name in inspect.signature(builder).parameters if name in given})
        return await found if inspect.isawaitable(found) else found
    finally:
        google.state = real


@register_driver("tool_fit")
async def tool_fit(world) -> None:
    app, fit = world.app, world.case.seed["fit"]
    scope = app.store.scope_for(world.chat_id, world.newest.chat_type if world.newest else "private")
    real = dispatch.enabled_tools
    target = await target_tool(app, scope, fit, await real(app, scope))
    result = canned(fit)

    fitted = replace(target, handler=follow_up_handler(fit, result), scopes={*target.scopes, scope})

    async def with_target(app_, scope_):
        tools = await real(app_, scope_)
        if scope_ != scope:
            return tools
        if any(tool.name == fitted.name for tool in tools):
            return [fitted if tool.name == fitted.name else tool for tool in tools]
        return [*tools, fitted]

    # The builder's connected state ends before the turn. Simulate only the fitted service in the
    # capability note too, without enabling live handlers or telling the model Google is disconnected.
    note = nullcontext()
    if switches := _GOOGLE_FIT.get(target.name):
        parts = ", ".join(capabilities.GOOGLE_PARTS[key] for key in switches)
        note = patch.object(capabilities, "google_line", return_value=f"Google: connected; on now: {parts}")
    with patch.object(dispatch, "enabled_tools", with_target), note:
        await turn(world)
