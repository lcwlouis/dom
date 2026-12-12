"""Tools that put something in the chat themselves (`Tool.speaks_here`) are refused on a turn whose reply waits for
the owner's approval: an opener under Ask first (K2). A button, a booking's answer or a desktop task's result would
otherwise reach the chat before the owner saw the card, and stay there whatever he decides.

The scan finds every function that hands the turn's chat (`ctx.chat_id`) to something that sends, tells, posts,
shares, enqueues or asks. Each is listed with the tool it serves; a tool offered outside the owner's DM must then be
marked `speaks_here`. A new one fails this test until it is listed, so whoever adds it has to say which it is.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

from dom.agent import ASKING_FIRST_REFUSAL, execute_tool_call
from dom.tools import Tool, TurnCtx
from tghelpers import GROUP, OWNER

ROOT = Path(__file__).resolve().parents[1]
SENDS = re.compile(r"^_?(send|tell|post|share$|deliver|perform|enqueue|ask$)|notice")

# (file, function) → the tool it serves, for each function that hands the turn's chat to something that posts there.
POSTS_HERE = {
    ("dom/booking.py", "_ask"): "booking",
    ("dom/booking.py", "declined"): "booking",
    ("dom/booking.py", "run"): "booking",
    ("dom/guest_desktop.py", "request"): "request_guest_desktop",
    ("dom/plugins/tools.py", "_share_page"): "share_plugin_page",
}
# The same, for tools that are no concern here, and why.
ELSEWHERE = {
    ("dom/tools.py", "_start_desktop_task"): "owner's DM only",
    ("dom/tools.py", "_write_brief"): "owner's DM only",
    ("dom/tools.py", "_tell_owner"): "goes to the owner's DM, never to this chat",
}


def _is_ctx_chat(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute) and node.attr == "chat_id"
        and isinstance(node.value, ast.Name) and node.value.id == "ctx"
    )


def _name(func: ast.AST) -> str:
    return func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""


def speaking_sites(sources=None) -> set[tuple[str, str]]:
    sites = set()
    if sources is None:
        sources = [(path.relative_to(ROOT).as_posix(), path.read_text()) for path in sorted((ROOT / "dom").rglob("*.py"))]
    for relative, source in sources:
        owners: dict[ast.Call, str] = {}
        for function in [n for n in ast.walk(ast.parse(source)) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            for node in ast.walk(function):  # outermost first: the innermost function names the call
                if isinstance(node, ast.Call):
                    owners[node] = function.name
        for call, function in owners.items():
            arguments = [*call.args, *(keyword.value for keyword in call.keywords)]
            if SENDS.search(_name(call.func)) and any(_is_ctx_chat(argument) for argument in arguments):
                sites.add((relative, function))
    return sites


def _tool_definitions() -> dict[str, list[ast.Call]]:
    """Each `Tool(...)` written in dom/, by its name."""
    found: dict[str, list[ast.Call]] = {}
    for path in sorted((ROOT / "dom").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and _name(node.func) == "Tool":
                name = next((k.value for k in node.keywords if k.arg == "name"), None)
                if isinstance(name, ast.Constant):
                    found.setdefault(name.value, []).append(node)
    return found


def _scopes(call: ast.Call) -> set[str]:
    value = next(k.value for k in call.keywords if k.arg == "scopes")
    return {item.value for item in value.elts}  # type: ignore[attr-defined]


def _speaks_here(call: ast.Call) -> bool:
    value = next((k.value for k in call.keywords if k.arg == "speaks_here"), None)
    return isinstance(value, ast.Constant) and value.value is True


def test_every_function_that_posts_in_the_turns_chat_is_listed():
    found = speaking_sites()
    listed = set(POSTS_HERE) | set(ELSEWHERE)
    assert found - listed == set(), "a new tool posts in the chat: list it in POSTS_HERE and mark it speaks_here"
    assert listed - found == set(), "a listed site is gone: update POSTS_HERE or ELSEWHERE"


def test_each_tool_that_posts_outside_the_owners_dm_is_marked():
    definitions = _tool_definitions()
    for name in set(POSTS_HERE.values()):
        shared = [call for call in definitions[name] if _scopes(call) - {"owner_dm"}]
        assert shared, name
        assert all(_speaks_here(call) for call in shared), f"{name} posts in the chat: mark it speaks_here=True"


def test_the_scan_sees_a_new_post():
    source = "async def _wave(args, ctx):\n    await notice.send_notice(ctx.app, ctx.chat_id, 'hi')\n"
    assert speaking_sites([("dom/wave.py", source)]) == {("dom/wave.py", "_wave")}


async def _ran(make_app, *, asking_first: bool, speaks_here: bool) -> tuple[str, list]:
    app = make_app()
    ran = []

    async def handler(args, ctx):
        ran.append(args)
        return "Posted."

    tool = Tool(name="wave", description="", schema={"type": "object"}, handler=handler, scopes={"group"},
                speaks_here=speaks_here)
    ctx = TurnCtx("group", GROUP, None, app.home, app.store, OWNER, app=app, asking_first=asking_first)
    result = await execute_tool_call({"function": {"name": "wave", "arguments": json.dumps({})}}, {"wave": tool}, ctx)
    return result, ran


async def test_a_tool_that_speaks_here_is_refused_where_it_runs_while_asking_first(make_app):
    assert await _ran(make_app, asking_first=True, speaks_here=True) == (ASKING_FIRST_REFUSAL, [])
    assert await _ran(make_app, asking_first=False, speaks_here=True) == ("Posted.", [{}])
    assert await _ran(make_app, asking_first=True, speaks_here=False) == ("Posted.", [{}])
