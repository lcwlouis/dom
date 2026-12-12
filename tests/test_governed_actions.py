"""Every governed desktop and Google action goes through DesktopPermissions (K2 design §6.2, §6.3).

The scan finds each call to `run_governed`, `request_approval`, `resolve` and `still_allowed` whose receiver is the
app's `desktop_permissions` (or a local name bound to it), each `self._check_permission` in the desktop worker, and each
call to the Google tools' `_govern` wrapper. `Path.resolve`, `store.resolve` and the chat-approval gate's own
`request_approval` are not on that receiver, so they are left out. A new site fails this test until it is listed here,
so whoever adds it has to say which action it governs.
"""

from __future__ import annotations

import ast
from pathlib import Path

from dom.desktop.permissions import ACTIONS

ROOT = Path(__file__).resolve().parents[1]
GATES = {"run_governed", "request_approval", "resolve", "still_allowed"}

# (file, enclosing function, gate, action). An action passed as a variable is written `=name`.
GOVERNED = {
    ("dom/booking.py", "_pick", "resolve", "booking_confirm"),
    ("dom/booking.py", "_ask", "run_governed", "booking_confirm"),
    ("dom/desktop/worker.py", "_work", "resolve", "upload"),
    ("dom/desktop/worker.py", "_sample_refusal", "resolve", "visit_site"),
    ("dom/desktop/worker.py", "_loop", "_check_permission", "download"),
    ("dom/desktop/worker.py", "_wrap_up", "resolve", "download"),
    ("dom/desktop/worker.py", "_check_permission", "resolve", "=action"),
    ("dom/desktop/worker.py", "_check_permission", "request_approval", "=action"),
    ("dom/desktop/worker.py", "_check_permission", "still_allowed", "=action"),
    ("dom/desktop/worker.py", "_fill_saved_login", "_check_permission", "fill_login"),
    ("dom/desktop/worker.py", "_type_secret", "_check_permission", "type_secret"),
    ("dom/desktop/worker.py", "_owner_tool", "_check_permission", "upload"),
    ("dom/desktop/worker.py", "_open_refusal", "_check_permission", "visit_site"),
    ("dom/desktop/worker.py", "_landing_refusal", "_check_permission", "visit_site"),
    ("dom/desktop/worker.py", "_landing_refusal", "resolve", "visit_site"),
    ("dom/desktop/worker.py", "_may_discover", "resolve", "visit_site"),
    ("dom/google_files.py", "_create", "_govern", "=action"),
    ("dom/google_files.py", "_append", "_govern", "doc_append"),
    ("dom/google_files.py", "_append", "_govern", "sheet_append"),
    ("dom/google_files.py", "_update", "_govern", "sheet_update"),
    ("dom/google_tools.py", "_govern", "run_governed", "=action"),
    ("dom/google_tools.py", "_create_calendar", "_govern", "calendar_create"),
    ("dom/google_tools.py", "_add_event", "_govern", "calendar_add"),
    ("dom/google_tools.py", "_move_event", "_govern", "calendar_move"),
    ("dom/google_tools.py", "_delete_event", "_govern", "calendar_delete"),
    ("dom/google_tools.py", "_draft_mail", "_govern", "gmail_draft"),
    ("dom/guest_desktop.py", "offered", "resolve", "guest_desktop"),
    ("dom/guest_desktop.py", "grant_day_pass", "resolve", "guest_desktop"),
    ("dom/guest_desktop.py", "request", "resolve", "guest_desktop"),
    ("dom/guest_desktop.py", "run_for", "resolve", "guest_desktop"),
    ("dom/guest_desktop.py", "_ask", "request_approval", "guest_desktop"),
    ("dom/guest_desktop.py", "_ask", "still_allowed", "guest_desktop"),
    ("dom/selfwork.py", "plan", "resolve", "background_work"),
    ("dom/selfwork.py", "builds_allowed", "resolve", "build_night"),
    ("dom/selfwork.py", "_run", "resolve", "background_work"),
    ("dom/selfwork.py", "_run", "resolve", "visit_site"),
    ("dom/selfwork.py", "_run", "request_approval", "background_work"),
    ("dom/selfwork.py", "_run", "request_approval", "build_night"),
    ("dom/selfwork.py", "_run", "still_allowed", "=kind"),
    ("dom/selfwork.py", "_build_refusal", "resolve", "build_night"),
}
# The actions a variable at a listed site carries, where the variable is not a parameter passed on from another
# listed site: `_create` makes a doc or a sheet.
VARIABLE_ACTIONS = {("dom/google_files.py", "_create"): {"doc_create", "sheet_create"}}


def _bound_to_permissions(function: ast.AST) -> set[str]:
    """Local names assigned from `….desktop_permissions`, alone or in a tuple."""
    names: set[str] = set()
    for node in ast.walk(function):
        if not isinstance(node, ast.Assign):
            continue
        pairs = []
        for target in node.targets:
            if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                pairs.extend(zip(target.elts, node.value.elts))
            else:
                pairs.append((target, node.value))
        for target, value in pairs:
            if isinstance(target, ast.Name) and isinstance(value, ast.Attribute) and value.attr == "desktop_permissions":
                names.add(target.id)
    return names


def _actions(call: ast.Call, gate: str) -> list[str]:
    keyword = next((k.value for k in call.keywords if k.arg == "action"), None)
    positional = call.args[1:] if gate in ("_check_permission", "_govern") else call.args
    argument = keyword if keyword is not None else positional[0] if positional else None
    assert argument is not None, ast.unparse(call)
    if isinstance(argument, ast.Name):
        return [f"={argument.id}"]
    found = [node.value for node in ast.walk(argument) if isinstance(node, ast.Constant) and isinstance(node.value, str)]
    assert found and set(found) <= set(ACTIONS), ast.unparse(call)
    return found


def governed_sites() -> set[tuple[str, str, str, str]]:
    sites = set()
    for path in sorted((ROOT / "dom").rglob("*.py")):
        relative = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text())
        owners: dict[ast.Call, str] = {}
        functions = [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for function in functions:  # outermost first: a nested function that sees the receiver itself names the call
            perms = _bound_to_permissions(function)
            for node in ast.walk(function):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                gate = None
                if isinstance(func, ast.Attribute) and func.attr in GATES:
                    receiver = func.value
                    if (isinstance(receiver, ast.Attribute) and receiver.attr == "desktop_permissions") or (
                        isinstance(receiver, ast.Name) and receiver.id in perms
                    ):
                        gate = func.attr
                elif (
                    isinstance(func, ast.Attribute) and func.attr == "_check_permission"
                    and isinstance(func.value, ast.Name) and func.value.id == "self"
                ):
                    gate = "_check_permission"
                elif isinstance(func, ast.Name) and func.id == "_govern":
                    gate = "_govern"
                if gate is not None:
                    owners[node] = (function.name, gate)
        for call, (function, gate) in owners.items():
            for action in _actions(call, gate):
                sites.add((relative, function, gate, action))
    return sites


def test_every_governed_call_site_is_listed():
    found = governed_sites()
    assert found - GOVERNED == set(), "a new governed call site: list it in GOVERNED with the action it governs"
    assert GOVERNED - found == set(), "a listed governed call site is gone: update GOVERNED"


def test_every_desktop_action_has_a_governed_site():
    covered = {action for *_, action in GOVERNED if not action.startswith("=")}
    for (path, function), actions in VARIABLE_ACTIONS.items():
        assert any(site[:2] == (path, function) for site in GOVERNED)
        covered |= actions
    assert set(ACTIONS) - covered == set()
