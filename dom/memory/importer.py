"""The importer in layered mode (spec §4.3): each approved imported fact is filed on the owner's page as one
`import` change unit, Only your DM, Recalled when needed. No model call: the owner already approved each fact.

A fact that looks like a password or key is never written: its Inbox card says so without its words. A line about
what Dom himself can do is never a fact either; it gets a refused card too. The queue (`import:staged`) is emptied in
the same transaction, and each filed fact is recorded as done, so `dom memory requeue-import` never queues it again
(that command leaves out a secret on its own, since its words are never stored as done).
"""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import TYPE_CHECKING, Any

from dom.capabilities import states_own_capability
from dom.memory import db, engine, screen
from dom.notice import send_notice

if TYPE_CHECKING:
    from dom.memory_import import MemoryImport

log = logging.getLogger(__name__)


def file_items(
    conn: sqlite3.Connection, owner_id: int, items: list[dict[str, Any]], config: Any, staged_key: str, done_key: str,
    done: set[str],
) -> dict[str, int]:
    from dom.memory_import import _dump_staged, _key  # the queue's own format

    unit = engine.open_unit(conn, "import", "Filed imported facts", reason=f"{len(items)} approved imported facts")
    page = db.owner_entity(conn, owner_id)
    filed = refused = 0
    for item in items:
        text, source = item["text"], str(item.get("source") or "import:other")
        why = ""
        secret = screen.looks_secret(text, config)
        if secret:
            why, shown = "It looks like a password or key, so Dom didn't keep it", screen.HELD_BACK
        elif states_own_capability(text):
            why, shown = "It is about what Dom can do, which his code states fresh every turn", text
        if not why:
            try:
                unit.add(page, text, voice="said", source_kind="import", import_batch_id=source, layer="warm",
                         reason=f"Imported from {source.removeprefix('import:')}")
                filed += 1
            except engine.Refused as refusal:
                why, shown = f"Dom couldn't file it ({refusal.args[0] if refusal.args else 'refused'})", text
        if why:
            unit.inbox_create("import_fact", shown[:1000], why, state="refused", import_batch_id=source,
                              candidate_entity_id=page)
            refused += 1
        if not secret:  # a secret's words are kept nowhere, not even as done: requeue leaves it out by itself
            done.add(_key(text))
    for key, value in ((staged_key, _dump_staged([])), (done_key, json.dumps(sorted(done)))):
        conn.execute(
            "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
            "value = excluded.value, updated_at = excluded.updated_at", (key, value, db.now()),
        )
    engine.drop_if_empty(unit)
    return {"filed": filed, "refused": refused}


async def organize(memory_import: MemoryImport) -> dict[str, Any]:
    """`MemoryImport.organize_downtime` in layered mode: file the whole queue at once."""
    from dom.memory_import import DONE_KEY, STAGED_KEY, _done_keys

    app = memory_import.app
    owner_id = int(app.config.owner_id)  # type: ignore[arg-type]
    async with memory_import._lock:
        items = await memory_import.staged()
        if not items:
            return {"placed": 0, "remaining": 0, "full": {}, "stuck": 0}
        done = _done_keys(await app.store.kv_get(DONE_KEY))
        result = await app.store.pac_tx(file_items, owner_id, items, app.config, STAGED_KEY, DONE_KEY, done)
    lines = [f"Filed {result['filed']} imported fact(s) on your page"]
    if result["refused"]:
        lines.append(f"{result['refused']} held back (see the Inbox)")
    try:
        await send_notice(app, app.owner_id, "📥 Import filed:", lines, path="/app/memory", disable_notification=True)
    except Exception:
        log.exception("could not tell the owner the import was filed")
    return {"placed": result["filed"], "remaining": 0, "full": {}, "stuck": 0}
