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
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from dom.desktop.permissions import ACTIONS

ROOT = Path(__file__).resolve().parents[1]
GATES = {"run_governed", "request_approval", "resolve", "still_allowed"}

# (file, enclosing function, gate, action). An action passed as a variable is written `=name`.
GOVERNED = {
    ("dom/booking.py", "_pick", "resolve", "booking_confirm"),
    ("dom/booking.py", "_ask", "run_governed", "booking_confirm"),
    # Recheck revocation before showing an existing capture. This does not visit the site.
    ("dom/desktop/inspection.py", "read_screen", "resolve", "visit_site"),
    ("dom/desktop/worker.py", "upload_allowed", "resolve", "upload"),
    ("dom/desktop/worker.py", "_sample_refusal", "resolve", "visit_site"),
    ("dom/desktop/worker.py", "_signature", "resolve", "visit_site"),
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
TICKET_READS = {
    ("dom/google_tools.py", "next_calendar_events"): {"calendar_read"},
    ("dom/group_mail.py", "start"): {"gmail_read"},
    ("dom/today_mail.py", "read"): {"gmail_read"},
    ("dom/today_google.py", "_discover"): {"calendar_list"},
    ("dom/today_google.py", "_gate"): {"tasks_read", "calendar_list", "calendar_read"},
    ("dom/web/api_today.py", "_source"): {"gmail_read", "tasks_read", "calendar_list", "calendar_read"},
}
TICKETS = {("dom/booking.py", "_ask"), ("dom/google_tools.py", "_govern"), *TICKET_READS}
# The actions a variable at a listed site carries, where the variable is not a parameter passed on from another
# listed site: `_create` makes a doc or a sheet.
VARIABLE_ACTIONS = {("dom/google_files.py", "_create"): {"doc_create", "sheet_create"}}


@dataclass(frozen=True)
class Receiver:
    """How a scan knows the object a call is made on: made here (`made`), a parameter annotated with its type, a name
    always taken as it, or a local name or `self` attribute bound to any of those (followed through each other, and
    seen from functions nested inside)."""

    made: Callable[[ast.AST], bool]
    type_name: str
    names: frozenset[str] = frozenset()


PERMISSIONS = Receiver(
    lambda value: (isinstance(value, ast.Attribute) and value.attr == "desktop_permissions")
    or (isinstance(value, ast.Call) and _name(value.func) == "DesktopPermissions"),
    "DesktopPermissions",
)
GOOGLE = Receiver(
    lambda value: (isinstance(value, ast.Attribute) and value.attr == "google")
    or (isinstance(value, ast.Call) and _name(value.func) == "GoogleIntegration"),
    "GoogleIntegration", frozenset({"g"}),
)


def _name(func: ast.AST) -> str:
    return func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""


def _self_attr(node: ast.AST) -> str | None:
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self":
        return node.attr
    return None


def _pairs(node: ast.AST):
    """(target, value) of an assignment, a tuple assignment taken element by element."""
    if isinstance(node, ast.Assign):
        for target in node.targets:
            if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                yield from zip(target.elts, node.value.elts)
            else:
                yield target, node.value
    elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
        yield node.target, node.value


def _annotated(annotation: ast.AST | None, type_name: str) -> bool:
    """Whether the annotation names the type, quoted too (`"GoogleIntegration | None"`)."""
    if annotation is None:
        return False
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        try:
            annotation = ast.parse(annotation.value, mode="eval")
        except SyntaxError:
            return False
    return any(_name(node) == type_name for node in ast.walk(annotation))


def _is(value: ast.AST, receiver: Receiver, members: set[str], names: set[str]) -> bool:
    return receiver.made(value) or (isinstance(value, ast.Name) and value.id in names | receiver.names) or (
        _self_attr(value) in members
    )


def _members(tree: ast.AST, receiver: Receiver) -> set[str]:
    """`self` attributes bound to the receiver anywhere in the module (`self.perms = …`, `self.perms: X = …`), or to
    another such attribute."""
    members: set[str] = set()
    while True:
        found = members | {
            attr for node in ast.walk(tree) for target, value in _pairs(node)
            if (attr := _self_attr(target)) is not None and _is(value, receiver, members, set())
        }
        if found == members:
            return members
        members = found


def _bound(function: ast.AST, receiver: Receiver, members: set[str], seen: frozenset[str]) -> frozenset[str]:
    """The names bound to the receiver in `function`: those seen from around it, its annotated parameters, and its
    local names (`p = self.perms`, `perms: X = app.desktop_permissions`, tuples too)."""
    arguments = function.args
    names = set(seen) | {
        argument.arg for argument in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
        if _annotated(argument.annotation, receiver.type_name)
    }
    while True:
        found = names | {
            target.id for node in ast.walk(function) for target, value in _pairs(node)
            if isinstance(target, ast.Name) and _is(value, receiver, members, names)
        }
        if found == names:
            return frozenset(names)
        names = found


def _calls(tree: ast.AST, receiver: Receiver):
    """Each call inside a function, with that innermost function's name and the test for the receiver there."""
    members = _members(tree, receiver)

    def visit(node: ast.AST, function: str | None, names: frozenset[str]):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield from visit(child, child.name, _bound(child, receiver, members, names))
                continue
            if isinstance(child, ast.Call) and function is not None:
                yield child, function, lambda value, names=names: _is(value, receiver, members, set(names))
            yield from visit(child, function, names)

    yield from visit(tree, None, frozenset())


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


def _gate(call: ast.Call, permissions: Callable[[ast.AST], bool]) -> str | None:
    func = call.func
    if isinstance(func, ast.Attribute) and func.attr in GATES and permissions(func.value):
        return func.attr
    if isinstance(func, ast.Attribute) and func.attr == "_check_permission" and _self_attr(func) is not None:
        return "_check_permission"
    if isinstance(func, ast.Name) and func.id == "_govern":
        return "_govern"
    return None


def governed_sites(sources=None) -> set[tuple[str, str, str, str]]:
    sites = set()
    for relative, source in sources if sources is not None else _sources():
        if relative == "dom/desktop/permissions.py":  # the engine itself: its own `self.resolve` is not a site
            continue
        for call, function, permissions in _calls(ast.parse(source), PERMISSIONS):
            if (gate := _gate(call, permissions)) is not None:
                sites |= {(relative, function, gate, action) for action in _actions(call, gate)}
    return sites


def google_writes(sources=None) -> tuple[set[tuple[str, str, str]], set[tuple[str, str]], set[tuple[str, str]]]:
    """Google calls that change something, those of them with no `ticket=`, and where tickets are minted."""
    writes, unticketed, tickets = set(), set(), set()
    for relative, source in sources if sources is not None else _sources():
        if relative == "dom/google.py":  # the client itself
            continue
        for call, function, google in _calls(ast.parse(source), GOOGLE):
            if not (isinstance(call.func, ast.Attribute) and google(call.func.value)):
                continue
            if call.func.attr == "ticket":
                site = (relative, function)
                tickets.add(site)
                if site in TICKET_READS and call.args and isinstance(call.args[0], ast.Constant):
                    assert call.args[0].value in TICKET_READS[site], site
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


def test_today_tickets_cover_only_the_listed_read_switches():
    from dom.google import SWITCHES, SWITCH_ACTIONS
    from dom.today_google import SOURCES
    from dom.web.api_today import GOOGLE_SWITCHES

    for site, switches in TICKET_READS.items():
        assert switches <= SWITCHES.keys() and switches.isdisjoint(SWITCH_ACTIONS), site
    assert set().union(*SOURCES.values()) == TICKET_READS["dom/today_google.py", "_gate"]
    assert set().union(*GOOGLE_SWITCHES.values()) == TICKET_READS["dom/web/api_today.py", "_source"]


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


@pytest.mark.parametrize("setup, use", [
    ("self.perms: DesktopPermissions = app.desktop_permissions", "await self.perms.resolve('upload')"),
    ("self.perms = app.desktop_permissions", "p = self.perms\n        await p.resolve('upload')"),
    ("self.perms = app.desktop_permissions\n        self.again = self.perms", "await self.again.resolve('upload')"),
    ("pass", "perms: DesktopPermissions = self.app.desktop_permissions\n        await perms.resolve('upload')"),
    ("pass", "async def later():\n            await held.resolve('upload')\n        held = self.app.desktop_permissions"),
])
def test_the_governed_scan_follows_the_permissions_however_they_are_held(setup, use):
    source = (
        "class Thing:\n"
        f"    def __init__(self, app):\n        {setup}\n"
        f"    async def go(self):\n        {use}\n"
    )
    found = governed_sites([("dom/thing.py", source)])
    assert {(gate, action) for _, _, gate, action in found} == {("resolve", "upload")}, use


@pytest.mark.parametrize("source", [
    "async def go(app):\n    client = app.google\n    await client.call('POST', 'u')\n",
    "async def go(gi: GoogleIntegration):\n    await gi.call('DELETE', 'u')\n",
    "async def go(gi: 'GoogleIntegration | None'):\n    await gi.call('PATCH', 'u')\n",
    "class Thing:\n    def __init__(self, app):\n        self.client = app.google\n"
    "    async def go(self):\n        await self.client.call('PUT', 'u')\n",
    "async def go(app):\n    client = GoogleIntegration(app)\n    async def later():\n        await client.call('POST', 'u')\n",
])
def test_the_google_scan_sees_a_client_by_any_name(source):
    writes, unticketed, _ = google_writes([("dom/thing.py", source)])
    assert len(writes) == 1 and len(unticketed) == 1, source
