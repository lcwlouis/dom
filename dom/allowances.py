"""Allowances: a lasting "yes" narrower than a whole kind of action (stage 5 safety spec §4.3).

An allowance is `(kind, subject, target)`, with when and how it was made. `calendar_invite` allows invites to one email
address, `plugin_secret` lets one plugin use one saved secret by name, `site_secret` lets one secret be typed on one
site. Only the owner makes one, from a card or the dashboard: no tool adds, widens or removes one. A reply that read
outside content never uses one; its caller checks that before asking `allowed`.

Free functions over an open `sqlite3.Connection`, the way `dom.active_context.db` does it: writers run inside
`Store.pac_tx` (one `BEGIN IMMEDIATE` transaction), readers through `Store.pac_read`. Nothing here holds a secret's
value: a subject is a secret's name, never what it stands for.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

KINDS = ("calendar_invite", "plugin_secret", "site_secret")
VIAS = ("card", "dashboard", "approval")
SECRET_KINDS = ("plugin_secret", "site_secret")
LABELS = {
    "calendar_invite": "Calendar invites",
    "plugin_secret": "A saved secret for a plugin",
    "site_secret": "A saved secret on a site",
}
MAX_PART = 320  # an email address's longest legal length; names and sites are shorter


def normalise(kind: str, subject: str, target: str) -> tuple[str, str]:
    """The stored form of a subject and target: trimmed, and an invite's address (ASCII, one `@`) lower-cased so the check matches it
    exactly whatever case the card or the event spelled it in. Raises ValueError for anything malformed."""
    if kind not in KINDS:
        raise ValueError(f"Unknown allowance kind: {kind!r}")
    subject, target = (subject or "").strip(), (target or "").strip()
    if kind == "calendar_invite":
        if subject:
            raise ValueError("An invite allowance has no subject.")
        # ASCII only, so lower-casing is plain A-Z: Unicode case rules fold other letters into ASCII ones (the Kelvin
        # sign into k), which would let one address match an allowance made for another.
        if not target.isascii():
            raise ValueError("An invite allowance needs a plain ASCII email address.")
        target = target.lower()
        local, _, domain = target.partition("@")
        if target.count("@") != 1 or not (local and domain) or any(ch.isspace() for ch in target):
            raise ValueError("An invite allowance needs one email address.")
    elif not subject:
        raise ValueError("A secret allowance names the secret.")
    if not target:
        raise ValueError("An allowance needs a target.")
    if len(subject) > MAX_PART or len(target) > MAX_PART:
        raise ValueError("Allowance subject or target is too long.")
    return subject, target


def add(conn: sqlite3.Connection, kind: str, subject: str, target: str, *, via: str, now: datetime | None = None) -> int:
    """Make the allowance, or keep the one already there. Returns its id."""
    if via not in VIAS:
        raise ValueError(f"Unknown allowance source: {via!r}")
    subject, target = normalise(kind, subject, target)
    made = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO allowances (kind, subject, target, made_via, created_at) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(kind, subject, target) DO NOTHING",
        (kind, subject, target, via, made),
    )
    row = conn.execute(
        "SELECT id FROM allowances WHERE kind = ? AND subject = ? AND target = ?", (kind, subject, target),
    ).fetchone()
    return int(row[0])


def allowed(conn: sqlite3.Connection, kind: str, subject: str, target: str) -> bool:
    """Whether this exact allowance exists now. Anything malformed is simply not allowed."""
    try:
        subject, target = normalise(kind, subject, target)
    except ValueError:
        return False
    return conn.execute(
        "SELECT 1 FROM allowances WHERE kind = ? AND subject = ? AND target = ?", (kind, subject, target),
    ).fetchone() is not None


def list_all(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Every allowance, newest first, for the Access list."""
    rows = conn.execute(
        "SELECT id, kind, subject, target, made_via, created_at FROM allowances ORDER BY created_at DESC, id DESC"
    ).fetchall()
    return [
        {
            "id": row[0], "kind": row[1], "label": LABELS.get(row[1], row[1]), "subject": row[2], "target": row[3],
            "made_via": row[4], "created_at": row[5],
        }
        for row in rows
    ]


def remove(conn: sqlite3.Connection, allowance_id: int) -> bool:
    return conn.execute("DELETE FROM allowances WHERE id = ?", (allowance_id,)).rowcount > 0


def remove_for_secret(conn: sqlite3.Connection, name: str) -> int:
    """A deleted secret takes its allowances with it."""
    marks = ", ".join("?" for _ in SECRET_KINDS)
    return conn.execute(
        f"DELETE FROM allowances WHERE kind IN ({marks}) AND subject = ?", (*SECRET_KINDS, name.strip()),
    ).rowcount


def grant_plugin(conn: sqlite3.Connection, plugin: str, names: tuple[str, ...] | list[str], *,
                 now: datetime | None = None) -> None:
    """Approving a plugin version: an allowance for each saved secret it declares, and none left for one it no longer
    declares. One the owner removed comes back only with this new approval, which names it on its card."""
    kept = [name.strip() for name in names]
    marks = ", ".join("?" for _ in kept)
    conn.execute(
        "DELETE FROM allowances WHERE kind = 'plugin_secret' AND target = ?" + (f" AND subject NOT IN ({marks})" if kept else ""),
        (plugin, *kept),
    )
    for name in kept:
        add(conn, "plugin_secret", name, plugin, via="approval", now=now)


def remove_for_plugin(conn: sqlite3.Connection, plugin: str) -> int:
    """A deleted plugin takes its secret allowances with it."""
    return conn.execute("DELETE FROM allowances WHERE kind = 'plugin_secret' AND target = ?", (plugin,)).rowcount


def remove_kind(conn: sqlite3.Connection, kind: str) -> int:
    """Disconnecting Google removes every invite allowance."""
    if kind not in KINDS:
        raise ValueError(f"Unknown allowance kind: {kind!r}")
    return conn.execute("DELETE FROM allowances WHERE kind = ?", (kind,)).rowcount
