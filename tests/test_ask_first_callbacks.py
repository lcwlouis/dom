"""The buttons on an Ask first card fit Telegram's 64-byte callback data (K2 design §7.4), and no code path approves
an opener card without a decision (§4, §9.1)."""

from __future__ import annotations

import ast
import re
from pathlib import Path

from dom import public_id
from dom.proposals import buttons
from dom.review import digest

ROOT = Path(__file__).resolve().parents[1]
CALLBACK_LIMIT = 64


def test_the_longest_opener_card_buttons_fit():
    longest_id = "p" + "f" * 15
    assert public_id.kind_of(longest_id) == "p"
    revision = digest("proposal", 2**63 - 1, "cross_chat", "x" * 64, "y" * 200, {"z": "w" * 1000}, None)
    assert len(revision) == 16
    for button in buttons(longest_id, revision):
        assert len(button.callback_data.encode()) <= CALLBACK_LIMIT, button.callback_data
    assert len(buttons(longest_id, revision)[0].callback_data.encode()) == 42


def test_the_longest_desktop_and_google_card_buttons_fit():
    request_id = 2**63 - 1  # the largest SQLite key: 19 digits
    token = "f" * 20  # secrets.token_hex(10)
    for decision in ("once", "always", "session", "invites", "reject"):
        data = f"dperm:{decision}:{request_id}:{token}"
        assert len(data.encode()) <= CALLBACK_LIMIT, data
    assert len(f"dperm:invites:{request_id}:{token}".encode()) == 54


# Every function that can move a proposal to approved, or move a message for another chat from waiting for its card
# to queued. Each is reached only from a decision the owner made (a button, the dashboard), or files a card already
# approved on purpose, which an opener body refuses (`create_cross_chat_card`). A new one fails here and has to say why
# it is safe.
APPROVERS = {
    ("dom/store/proposals.py", "decide_proposal"),  # the claim of every proposal decision, revision checked
    ("dom/store/proposals.py", "create_cross_chat_card"),  # auto_approved: /relay and undo sends; never an opener
    ("dom/store/jobs.py", "approve_job_proposal"),  # a job card's Approve
    ("dom/store/tasks.py", "decide_plugin"),  # a plugin's review: Approve
    ("dom/active_context/drafting.py", "decide"),  # an activity sentence's Approve
    ("dom/active_context/learning.py", "decide"),  # Let a chat hear more: the owner's Allow
    ("dom/active_context/control.py", "try_again"),  # the owner's Allow on the activity page, closing its card
    ("dom/cross_chat.py", "approved"),  # queues a message whose card the owner approved
}


APPROVING_UPDATE = re.compile(r"UPDATE proposals SET status = (?:\?|'approved')")


def _entry_points(tree: ast.Module):
    """Module functions and methods: a nested helper is reported as the function it belongs to."""
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node
        elif isinstance(node, ast.ClassDef):
            yield from (item for item in node.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)))


def _approvers() -> set[tuple[str, str]]:
    found = set()
    for path in sorted((ROOT / "dom").rglob("*.py")):
        relative = path.relative_to(ROOT).as_posix()
        for function in _entry_points(ast.parse(path.read_text())):
            for node in ast.walk(function):
                text = node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""
                inserts = "INSERT INTO proposals" in text and "status" in text.split("VALUES")[0]
                queues = (
                    isinstance(node, ast.Call) and len(node.args) >= 3
                    and all(isinstance(arg, ast.Constant) for arg in node.args[1:3])
                    and [arg.value for arg in node.args[1:3]] == ["awaiting_approval", "queued"]
                )
                if APPROVING_UPDATE.search(text) or inserts or queues:
                    found.add((relative, function.name))
    return found


def test_only_known_decision_paths_approve():
    found = _approvers()
    assert found - APPROVERS == set(), "a new path approves a proposal or queues a card's message"


def test_queueing_an_approved_card_is_reached_only_from_a_decision():
    """`CrossChat.approved` is called by the decide path and by the worker settling a card whose proposal a decision
    already approved, and from nowhere else."""
    callers = set()
    for path in sorted((ROOT / "dom").rglob("*.py")):
        relative = path.relative_to(ROOT).as_posix()
        for function in _entry_points(ast.parse(path.read_text())):
            for node in ast.walk(function):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "approved"):
                    continue
                receiver = ast.unparse(node.func.value)
                if "cross_chat" in receiver or (relative == "dom/cross_chat.py" and receiver == "self"):
                    callers.add((relative, function.name))
    assert callers == {("dom/proposals.py", "_decide_reviewed"), ("dom/cross_chat.py", "_settle")}


def test_the_approver_scan_still_sees_every_listed_path():
    assert _approvers() == APPROVERS
