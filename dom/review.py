"""Review references: a decision names the exact version of an item the owner was shown.

Every reviewable item the dashboard or Telegram shows carries a revision, a short hash of what the owner reviewed: its
content and, for a message, where it goes. A decision sends that revision back, and the store compares it with the
item as it stands inside the same transaction that claims it, so an item that changed since the owner looked is never
approved. A decision with no revision (a Telegram button or an open dashboard page from before revisions) gets the same
answer: review the current version.

`SERVER` marks a decision Dom's own code makes without an owner review to compare (the memory doctor filing the change
the owner chose on its card, an expiry, a send the owner said "don't do that" to); it skips the comparison.
"""

from __future__ import annotations

import base64
import enum
import hashlib
import json
import sqlite3
from collections.abc import Mapping
from typing import Any

CHANGED = "This changed since you looked, or this view is out of date. Review the current version."


class Unreviewed(enum.Enum):
    SERVER = "server"


SERVER = Unreviewed.SERVER
Revision = str | None | Unreviewed  # what a decision brings back: a revision, nothing (an old button or page), or SERVER


class ReviewChanged(Exception):
    """The item is not the version the decision names. Raised inside the claim's transaction, so nothing is written."""

    def __init__(self, message: str = CHANGED) -> None:
        super().__init__(message)


class SettingsChanged(ReviewChanged):
    """The item reads as the owner reviewed it, but the settings it would be carried out under changed since (a
    subscription build's coding agent and its rules, dom.projects.policy_change). Raised inside the claim's
    transaction like ReviewChanged; the message tells the owner what changed, and they are asked again."""


def digest(kind: str, *values: Any) -> str:
    """16 URL-safe characters (96 bits): small enough for Telegram's 64-byte callback data next to a public id."""
    payload = json.dumps([kind, *values], sort_keys=True, separators=(",", ":"), default=str).encode()
    return base64.urlsafe_b64encode(hashlib.sha256(payload).digest()[:12]).decode()


def matches(expected: Revision, current: str) -> bool:
    return expected is SERVER or expected == current


def require(expected: Revision, current: str) -> None:
    if not matches(expected, current):
        raise ReviewChanged()


def proposal_revision(conn: sqlite3.Connection, row: Mapping) -> str:
    """A pending proposal as the owner reviews it: its kind, title and body, and for a message to another chat the
    queued delivery itself (the words that go and the chat they go to). A job's preview is left out: it is a trial
    run's result, not what approving it schedules, and a preview is saved onto the card while it waits. A body that
    does not parse is hashed as it is stored, so one bad row never stops a listing."""
    content: Any = row["body_json"]
    try:
        body = json.loads(content)
    except (TypeError, ValueError):
        body = None
    delivery = None
    if isinstance(body, dict):
        if row["kind"] == "job":
            body.pop("preview", None)
            content = body
        if row["kind"] == "cross_chat" and body.get("item_id") is not None:
            found = conn.execute(
                "SELECT kind, source_chat_id, target_chat_id, text FROM cross_chat WHERE id = ?", (body["item_id"],),
            ).fetchone()
            delivery = list(found) if found is not None else None
    return digest("proposal", row["id"], row["kind"], row["created_at"], row["title"], content, delivery)


def check_proposal(conn: sqlite3.Connection, proposal_id: int, expected: Revision) -> sqlite3.Row | None:
    """The pending proposal, once its revision is the one the decision names; None when it is no longer pending.
    Call inside the transaction that claims it."""
    row = conn.execute("SELECT * FROM proposals WHERE id = ? AND status = 'pending'", (proposal_id,)).fetchone()
    if row is not None:
        require(expected, proposal_revision(conn, row))
    return row


# Desktop permission requests and noticings are filed once and their reviewable columns are never rewritten (only
# status, outcome and card bookkeeping change), so the id alone already names exactly what was shown: a decision
# without a revision is proven to concern the current content. A revision, when sent, is still compared.


def permission_revision(row: Mapping) -> str:
    return digest("permission", *(row[key] for key in ("id", "task_id", "self_task_id", "action", "site", "detail", "created_at")))


def noticing_revision(row: Mapping) -> str:
    return digest("noticing", *(row[key] for key in ("id", "kind", "title", "body", "action_kind", "action_payload_json", "created_at")))


def policy_revision(action: str, policy: str, updated_at: str | None) -> str:
    """One desktop or Google action's level as Settings shows it: the stored policy (or the default when none is
    stored) and when it was last set. Per action, so saving one never conflicts with another."""
    return digest("policy", action, policy, updated_at)
