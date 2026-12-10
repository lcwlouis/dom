"""The importer in layered mode (spec §4.3): each approved imported fact is filed on the owner's page as one
`import` change unit, Only your DM, Recalled when needed. Filing needs no model call: the owner already approved each
fact. A filed fact that reads like a schedule ("every Monday at 9am send me a news brief") then gets one model call, only
for those, that proposes the same reminder or scheduled-job card as the legacy organizer (Waiting for you).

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
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from dom.capabilities import states_own_capability
from dom.memory import db, engine, screen
from dom.notice import send_notice
from dom.usage import ModelCallSkipped

if TYPE_CHECKING:
    from dom.memory_import import MemoryImport

log = logging.getLogger(__name__)


def file_items(
    conn: sqlite3.Connection, owner_id: int, items: list[dict[str, Any]], config: Any, staged_key: str, done_key: str,
    done: set[str],
) -> dict[str, Any]:
    from dom.memory_import import SCHEDULE_HINT, _dump_staged, _key  # the queue's own format

    unit = engine.open_unit(conn, "import", "Filed imported facts", reason=f"{len(items)} approved imported facts")
    page = db.owner_entity(conn, owner_id)
    filed = refused = 0
    scheduled: list[dict[str, Any]] = []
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
                if SCHEDULE_HINT.search(text):
                    scheduled.append(item)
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
    return {"filed": filed, "refused": refused, "scheduled": scheduled}


async def propose_schedules(memory_import: MemoryImport, items: list[dict[str, Any]]) -> dict[str, int]:
    """One model call over the filed facts that read like a schedule: each reminder or routine it finds becomes a card in
    Waiting for you (never approved on its own, and a repeat of a card already waiting is not made twice). A call that
    fails or is held back leaves the facts filed and says so in the notice (`failed`)."""
    from dom.memory_import import _SCHEDULE_SYSTEM, reminder_spec

    app = memory_import.app
    tz = ZoneInfo(app.config.timezone)
    prompt = (
        f"Current local time: {app.dispatch.now().astimezone(tz).strftime('%Y-%m-%d %H:%M %Z')} (timezone: {app.config.timezone})\n\n"
        "<imported_facts>\n" + "\n".join(f"{n}. {escape(item['text'])}" for n, item in enumerate(items, 1))
        + "\n</imported_facts>"
    )
    try:
        plan = await memory_import.ask(_SCHEDULE_SYSTEM, prompt)
    except ModelCallSkipped:
        return {"reminders": 0, "jobs": 0, "failed": 1}
    except Exception:
        log.exception("layered import could not look for reminders")
        return {"reminders": 0, "jobs": 0, "failed": 1}
    counts = {"reminders": 0, "jobs": 0, "failed": 0}
    raw = plan.get("reminders")
    for entry in raw if isinstance(raw, list) else ():
        spec = reminder_spec(entry)
        listed = entry.get("facts") if spec else None
        numbers = [n for n in listed if type(n) is int and 1 <= n <= len(items)] if isinstance(listed, list) else []
        if not numbers:  # a card must come from a fact the owner approved
            continue
        source = str(items[numbers[0] - 1].get("source") or "import:other")
        try:
            result = await app.dispatch.reminders.propose_import(**spec, source=source)
        except ValueError:
            continue
        except Exception:
            log.exception("layered import could not propose a reminder")
            continue
        if result == "proposed":
            counts["jobs" if app.config.jobs.enabled and spec["assistant_task"] is True else "reminders"] += 1
    return counts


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
    cards = {"reminders": 0, "jobs": 0, "failed": 0}
    if result["scheduled"]:
        cards = await propose_schedules(memory_import, result["scheduled"])
    if cards["reminders"]:
        lines.append(f"Proposed {cards['reminders']} reminder{'s' if cards['reminders'] != 1 else ''} in Waiting for you")
    if cards["jobs"]:
        lines.append(f"Proposed {cards['jobs']} scheduled job{'s' if cards['jobs'] != 1 else ''} in Waiting for you")
    if cards["failed"]:
        lines.append(f"Couldn't check {len(result['scheduled'])} fact(s) for reminders or routines just now; they are filed as facts only")
    try:
        await send_notice(app, app.owner_id, "📥 Import filed:", lines,
                          path="/app/waiting" if cards["reminders"] or cards["jobs"] else "/app/memory", disable_notification=True)
    except Exception:
        log.exception("could not tell the owner the import was filed")
    return {"placed": result["filed"], "remaining": 0, "full": {}, "stuck": 0}
