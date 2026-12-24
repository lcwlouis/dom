"""Tools that put something in the chat themselves (`Tool.speaks_here`) are refused on a turn whose reply waits for
the owner's approval: an opener under Ask first (K2). A button, a booking's answer or a desktop task's result would
otherwise reach the chat before the owner saw the card, and stay there whatever he decides.

The scan finds every function that hands the turn's chat (`ctx.chat_id`, a local name bound to it, or any expression
of it such as `int(ctx.chat_id)`) to something that sends, tells, posts, shares, enqueues, starts, asks, reacts,
copies, forwards, pins or edits. Each is listed with the tool it serves; a tool offered outside the owner's DM must then be
marked `speaks_here`. A new one fails this test until it is listed, so whoever adds it has to say which it is.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

from dom.agent import ASKING_FIRST_REFUSAL, execute_tool_call
from dom.tools import Tool, TurnCtx
from tghelpers import GROUP, OWNER

ROOT = Path(__file__).resolve().parents[1]
SENDS = re.compile(r"^_?(send|tell|post|share$|deliver|perform|enqueue|ask$|start$|copy|forward|pin|edit)|notice|react")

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
    ("dom/files_tools.py", "_send"): "owner's DM only: the files tool other chats get has no send",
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


def _aliases(function: ast.AST) -> set[str]:
    """Local names bound to the turn's chat in `function` (or a function inside it), followed through each other."""
    names: set[str] = set()
    while True:
        found = set(names)
        for node in ast.walk(function):
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None and _is_chat(node.value, names):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                found |= {name.id for target in targets for name in ast.walk(target) if isinstance(name, ast.Name)}
        if found == names:
            return names
        names = found


def _is_chat(expression: ast.AST, aliases: set[str]) -> bool:
    """The turn's chat id itself: `ctx.chat_id`, a name bound to it, `int(…)` or `str(…)` of one, or a choice of them."""
    if _is_ctx_chat(expression) or (isinstance(expression, ast.Name) and expression.id in aliases):
        return True
    if isinstance(expression, ast.Call) and _name(expression.func) in ("int", "str") and expression.args:
        return _is_chat(expression.args[0], aliases)
    if isinstance(expression, ast.IfExp):
        return _is_chat(expression.body, aliases) or _is_chat(expression.orelse, aliases)
    return False


def speaking_sites(sources=None) -> set[tuple[str, str]]:
    sites = set()
    if sources is None:
        sources = [(path.relative_to(ROOT).as_posix(), path.read_text()) for path in sorted((ROOT / "dom").rglob("*.py"))]
    for relative, source in sources:
        owners: dict[ast.Call, str] = {}
        speaking: set[ast.Call] = set()
        for function in [n for n in ast.walk(ast.parse(source)) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            aliases = _aliases(function)
            for node in ast.walk(function):  # outermost first: the innermost function names the call
                if isinstance(node, ast.Call):
                    owners[node] = function.name
                    arguments = [*node.args, *(keyword.value for keyword in node.keywords)]
                    if SENDS.search(_name(node.func)) and any(_is_chat(argument, aliases) for argument in arguments):
                        speaking.add(node)
        sites |= {(relative, owners[call]) for call in speaking}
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


@pytest.mark.parametrize("body", [
    "await notice.send_notice(ctx.app, ctx.chat_id, 'hi')",
    "chat = ctx.chat_id\n    await app.bot.send_message(chat, 'hi')",
    "chat: int = int(ctx.chat_id)\n    target = chat\n    await app.bot.send_message(target, 'hi')",
    "await app.bot.send_message(int(ctx.chat_id), 'hi')",
    "await app.bot.set_message_reaction(ctx.chat_id, 1, [])",
    "await app.bot.copy_message(ctx.chat_id, 1, 2)",
    "await app.bot.forward_message(ctx.chat_id, 1, 2)",
    "await app.bot.pin_chat_message(ctx.chat_id, 1)",
    "await app.bot.edit_message_text('hi', chat_id=ctx.chat_id, message_id=1)",
    "worker.start(ctx.chat_id)",
    "async def later():\n        await app.bot.send_message(ctx.chat_id, 'hi')\n    spawn(later())",
])
def test_the_scan_sees_a_new_post(body):
    source = f"async def _wave(args, ctx):\n    {body}\n"
    found = speaking_sites([("dom/wave.py", source)])
    assert found and {path for path, _ in found} == {"dom/wave.py"}, body


def test_the_scan_leaves_reads_of_the_chat_alone():
    source = "async def _look(args, ctx):\n    name = await store.latest_sender_name(ctx.chat_id, 1)\n"
    assert speaking_sites([("dom/look.py", source)]) == set()


async def _ran(make_app, *, may: list[bool] | None, speaks_here: bool) -> tuple[str, list]:
    app = make_app()
    ran = []

    async def handler(args, ctx):
        ran.append(args)
        return "Posted."

    tool = Tool(name="wave", description="", schema={"type": "object"}, handler=handler, scopes={"group"},
                speaks_here=speaks_here)
    live = None if may is None else (lambda: may[0])
    ctx = TurnCtx("group", GROUP, None, app.home, app.store, OWNER, app=app, may_speak_here=live)
    result = await execute_tool_call({"function": {"name": "wave", "arguments": json.dumps({})}}, {"wave": tool}, ctx)
    return result, ran


async def test_a_tool_that_speaks_here_is_refused_where_it_runs_while_it_may_not(make_app):
    assert await _ran(make_app, may=[False], speaks_here=True) == (ASKING_FIRST_REFUSAL, [])
    assert await _ran(make_app, may=[True], speaks_here=True) == ("Posted.", [{}])
    assert await _ran(make_app, may=None, speaks_here=True) == ("Posted.", [{}])  # an ordinary turn
    assert await _ran(make_app, may=[False], speaks_here=False) == ("Posted.", [{}])
