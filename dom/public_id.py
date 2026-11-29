"""Opaque public ids: how a row is named once its name leaves Dom (a Telegram button, a link, an API id, a model
argument, a folder name).

A public id is a kind letter and 15 random lowercase hex characters (60 bits), for example ``p3f9a0c71b2e4d58``. The
database makes it (migration 0047 backfills and a trigger fills every new row), the integer key stays the internal key
for joins and foreign keys, and only the edges translate: ``Store.resolve`` turns what came in into the key,
``Store.public_id`` turns a key into what goes out.

An id is never all digits, so ``^\\d+$`` always means a legacy integer from a button or link sent before the update.
``Store.resolve`` honours such an integer only up to the table's ``id_cutover`` (the largest id when the migration
ran): a number this code never issued, after a restore from a backup or on another home, names nothing.
"""

from __future__ import annotations

import re

# kind letter -> table
KINDS = {
    "p": "proposals", "d": "desktop_tasks", "s": "self_tasks", "r": "reminders",
    "g": "goals", "n": "noticings", "k": "secret_requests",
}
OUT_OF_DATE = "This button is out of date"  # the toast for a button whose id resolves to nothing
GONE = "(gone)"  # what a message or an event says for a row that no longer exists: never its integer key
LEGACY_MAX_DIGITS = 19  # a SQLite integer key never has more

_PUBLIC = re.compile(r"([a-z])[0-9a-f]{15}")
_LEGACY = re.compile(r"[0-9]{1,%d}" % LEGACY_MAX_DIGITS)


def kind_of(raw: object) -> str | None:
    """The kind letter of a public id, or None for anything else (a legacy integer included)."""
    found = _PUBLIC.fullmatch(raw) if isinstance(raw, str) else None
    return found.group(1) if found and found.group(1) in KINDS else None


def parse(kind: str, raw: object) -> str | int | None:
    """What `raw` is, for a row of `kind`: its public id (a string), a legacy integer, or None for junk and for an
    id of another kind. Nothing here touches the database; `Store.resolve` finishes the job."""
    if isinstance(raw, int) and not isinstance(raw, bool):
        raw = str(raw)
    if not isinstance(raw, str):
        return None
    if kind_of(raw) == kind:
        return raw
    if _LEGACY.fullmatch(raw) and 0 < int(raw) < 2**63:
        return int(raw)
    return None
