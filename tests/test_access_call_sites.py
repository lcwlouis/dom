"""Ask first is read through one gate (K2 design §6.1, §6.3).

`config.ask_first` is read only by dom/access.py, and the opener switches for groups and friends only by dom/config.py,
dom/access.py and the Settings API. A new reader fails this test and has to go through `access.level`. A missed one
would still fail closed (an Ask first switch is stored off), but it would never ask.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SWITCH_READERS = {"dom/config.py", "dom/access.py", "dom/web/model_settings.py"}


def _modules():
    for path in sorted((ROOT / "dom").rglob("*.py")):
        yield path.relative_to(ROOT).as_posix(), ast.parse(path.read_text())


def _is_openers(node: ast.AST, bound: set[str]) -> bool:
    """`….openers`, or a local name assigned from it."""
    return (isinstance(node, ast.Attribute) and node.attr == "openers") or (
        isinstance(node, ast.Name) and node.id in bound
    )


def _opener_switch_reads(tree: ast.AST) -> list[int]:
    lines = []
    scopes = [node for node in ast.walk(tree) if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef))]
    for scope in scopes:
        bound = {
            target.id for node in ast.walk(scope) if isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Attribute) and node.value.attr == "openers"
            for target in node.targets if isinstance(target, ast.Name)
        }
        for node in ast.walk(scope):
            if isinstance(node, ast.Attribute) and node.attr in ("groups", "friends") and _is_openers(node.value, bound):
                lines.append(node.lineno)
            # getattr(config.openers, "groups") reads it as surely
            if (
                isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr"
                and len(node.args) >= 2 and _is_openers(node.args[0], bound)
                and isinstance(node.args[1], ast.Constant) and node.args[1].value in ("groups", "friends")
            ):
                lines.append(node.lineno)
    return sorted(set(lines))


def test_only_the_gate_reads_ask_first():
    readers = {
        path for path, tree in _modules()
        for node in ast.walk(tree) if isinstance(node, ast.Attribute) and node.attr == "ask_first"
    }
    assert readers == {"dom/access.py"}


def test_only_the_gate_config_and_settings_read_the_opener_switches_for_groups_and_friends():
    readers = {path: lines for path, tree in _modules() if (lines := _opener_switch_reads(tree))}
    assert set(readers) <= SWITCH_READERS, readers
    assert "dom/access.py" in readers  # the scan still sees the gate's own reads


def test_the_scan_catches_a_direct_read_and_one_through_a_local_name():
    code = (
        "def a(app):\n    return app.config.openers.groups\n"
        "def b(app):\n    settings = app.config.openers\n    return settings.friends\n"
        "def c(app):\n    return getattr(app.config.openers, 'groups')\n"
        "def d(match):\n    return match.groups()\n"
    )
    assert _opener_switch_reads(ast.parse(code)) == [2, 5, 7]
