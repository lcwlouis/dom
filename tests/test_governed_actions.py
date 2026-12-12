"""Every governed desktop and Google action goes through DesktopPermissions (K2 design §6.2, §6.3).

The scan finds each call to `run_governed`, `request_approval`, `resolve` and `still_allowed` whose receiver is the
app's `desktop_permissions` (or a local name or `self` attribute bound to it), each `self._check_permission` in the
desktop worker, and each call to the Google tools' `_govern` wrapper. `Path.resolve`, `store.resolve` and the
chat-approval gate's own `request_approval` are not on that receiver, so they are left out. A new site fails this test
until it is listed here, so whoever adds it has to say which action it governs.

The writes themselves are pinned too, so a new one that skips the gates fails here: every Google call that changes
something carries a ticket, and a ticket is minted only where a governed site asks (or for a read).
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
# Every Google call that changes something (file, enclosing function, method). Each carries `ticket=`: the write is
# refused once the switch or the connection its approval was asked for has moved (GoogleIntegration._send).
GOOGLE_WRITES = {
    ("dom/google_files.py", "_make_folder", "POST"),
    ("dom/google_files.py", "perform", "POST"),
    ("dom/google_files.py", "_put", "PUT"),
    ("dom/google_files.py", "add_rows", "POST"),
    ("dom/google_files.py", "add_text", "POST"),
    ("dom/google_tools.py", "perform", "POST"),
    ("dom/google_tools.py", "insert_event", "POST"),
    ("dom/google_tools.py", "work", "PATCH"),
    ("dom/google_tools.py", "work", "DELETE"),
}
# Where a ticket is minted (file, enclosing function). Each is a governed site, or mints one for a read only.
TICKETS = {("dom/booking.py", "_ask"), ("dom/google_tools.py", "_govern"), ("dom/google_tools.py", "next_calendar_events")}
TICKET_READS = {("dom/google_tools.py", "next_calendar_events"): "calendar_read"}
# The actions a variable at a listed site carries, where the variable is not a parameter passed on from another
# listed site: `_create` makes a doc or a sheet.
VARIABLE_ACTIONS = {("dom/google_files.py", "_create"): {"doc_create", "sheet_create"}}


def _is_permissions(value: ast.AST) -> bool:
    """`….desktop_permissions`, or a `DesktopPermissions(...)` made here."""
    return (isinstance(value, ast.Attribute) and value.attr == "desktop_permissions") or (
        isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "DesktopPermissions"
    )


def _self_bound(tree: ast.AST) -> set[str]:
    """Attributes `self.<name>` assigned the permissions anywhere in the module (`self.perms = app.desktop_permissions`)."""
    return {
        target.attr for node in ast.walk(tree) if isinstance(node, ast.Assign) and _is_permissions(node.value)
        for target in node.targets
        if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self"
    }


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
            if isinstance(target, ast.Name) and _is_permissions(value):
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


def _sources():
    for path in sorted((ROOT / "dom").rglob("*.py")):
        yield path.relative_to(ROOT).as_posix(), path.read_text()


def _functions(tree: ast.AST) -> list[ast.AST]:
    """Outermost first: a nested function that sees a call itself names it."""
    return [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]


def _gate(call: ast.Call, perms: set[str], members: set[str]) -> str | None:
    func = call.func
    if isinstance(func, ast.Attribute) and func.attr in GATES:
        receiver = func.value
        if _is_permissions(receiver) or (isinstance(receiver, ast.Name) and receiver.id in perms) or (
            isinstance(receiver, ast.Attribute) and receiver.attr in members
            and isinstance(receiver.value, ast.Name) and receiver.value.id == "self"
        ):
            return func.attr
    elif isinstance(func, ast.Attribute) and func.attr == "_check_permission" and (
        isinstance(func.value, ast.Name) and func.value.id == "self"
    ):
        return "_check_permission"
    elif isinstance(func, ast.Name) and func.id == "_govern":
        return "_govern"
    return None


def governed_sites(sources=None) -> set[tuple[str, str, str, str]]:
    sites = set()
    for relative, source in sources if sources is not None else _sources():
        if relative == "dom/desktop/permissions.py":  # the engine itself: its own `self.resolve` is not a site
            continue
        tree = ast.parse(source)
        members = _self_bound(tree)
        owners: dict[ast.Call, tuple[str, str]] = {}
        for function in _functions(tree):
            perms = _bound_to_permissions(function)
            for node in ast.walk(function):
                if isinstance(node, ast.Call) and (gate := _gate(node, perms, members)) is not None:
                    owners[node] = (function.name, gate)
        for call, (function, gate) in owners.items():
            for action in _actions(call, gate):
                sites.add((relative, function, gate, action))
    return sites


def _google(receiver: ast.AST) -> bool:
    """A GoogleIntegration: the local `g`, or `….google`."""
    return (isinstance(receiver, ast.Name) and receiver.id == "g") or (
        isinstance(receiver, ast.Attribute) and receiver.attr == "google"
    )


def google_writes(sources=None) -> tuple[set[tuple[str, str, str]], set[tuple[str, str]], set[tuple[str, str]]]:
    """Google calls that change something, those of them with no `ticket=`, and where tickets are minted."""
    writes, unticketed, tickets = set(), set(), set()
    for relative, source in sources if sources is not None else _sources():
        if relative == "dom/google.py":  # the client itself
            continue
        owners: dict[ast.Call, str] = {}
        for function in _functions(ast.parse(source)):
            for node in ast.walk(function):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and _google(node.func.value):
                    owners[node] = function.name
        for call, function in owners.items():
            if call.func.attr == "ticket":
                tickets.add((relative, function))
            elif call.func.attr == "call":
                method = call.args[0] if call.args else None
                assert isinstance(method, ast.Constant), f"{relative}: a Google call's method must be written out"
                if method.value != "GET":
                    writes.add((relative, function, method.value))
                    if not any(keyword.arg == "ticket" for keyword in call.keywords):
                        unticketed.add((relative, function))
    return writes, unticketed, tickets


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


def test_every_google_write_is_listed_and_carries_its_ticket():
    writes, unticketed, _ = google_writes()
    assert writes - GOOGLE_WRITES == set(), "a new Google write: govern it, then list it in GOOGLE_WRITES"
    assert GOOGLE_WRITES - writes == set(), "a listed Google write is gone: update GOOGLE_WRITES"
    assert unticketed == set(), "a Google write without a ticket can run whatever the owner decided"


def test_tickets_are_minted_only_where_an_action_is_governed():
    _, _, tickets = google_writes()
    assert tickets == TICKETS, "a new place mints a Google ticket: list it in TICKETS"
    governed = {site[:2] for site in GOVERNED}
    for site in TICKETS:
        assert site in governed or site in TICKET_READS, site


def test_the_scans_see_a_self_attribute_and_an_unticketed_write():
    """The scans themselves: a gate reached through `self.perms`, and a write that skips the ticket."""
    source = (
        "class Thing:\n"
        "    def __init__(self, app):\n"
        "        self.perms = app.desktop_permissions\n"
        "    async def go(self, g):\n"
        "        await self.perms.resolve('upload')\n"
        "        await g.call('POST', 'https://example.invalid')\n"
        "        await self.store.resolve('r', 1)\n"
    )
    assert governed_sites([("dom/thing.py", source)]) == {("dom/thing.py", "go", "resolve", "upload")}
    writes, unticketed, _ = google_writes([("dom/thing.py", source)])
    assert writes == {("dom/thing.py", "go", "POST")} and unticketed == {("dom/thing.py", "go")}
