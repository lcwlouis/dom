"""The background drivers: Dom's own model work outside a reply turn, through its production entry point (spec §3.4).

`reminder` styles the case's one seeded reminder with `Reminders._in_character(owner, text, due_at)`, as
`Reminders._deliver` calls it before sending (20 s, `once`); the styled text is returned, not sent. `memory_pass` runs
`MemoryPass.run(chat_id)` over the seeded window (layered memory: `memory/writer.run`) and returns the facts the pass
filed. Neither runs inside a turn's effort, so a route at auto sends none. `reminder` also returns `timed_s`, the span
of `_in_character` alone, which its `within-limit` check reads.
"""

from __future__ import annotations

from time import monotonic

from dom.bench.drivers import register_driver
from dom.memory import db
from dom.memory_pass import MemoryPass


@register_driver("reminder")
async def reminder(world) -> dict:
    app = world.app
    rows = await app.dispatch.reminders.active()
    if len(rows) != 1:
        raise ValueError(f"{world.case.id}: a reminder case seeds one reminder")
    row = rows[0]
    started = monotonic()
    styled = await app.dispatch.reminders._in_character(app.owner_id, row["text"], row["due_at"])
    timed = round(monotonic() - started, 3)
    return {"text": styled, "timed_s": timed} if styled else {"timed_s": timed}


@register_driver("memory_pass")
async def memory_pass(world) -> dict:
    conn = world.app.store._conn
    before = {fact["id"] for fact in _facts(conn)}
    await MemoryPass(world.app).run(world.chat_id)
    return {"facts": [
        {"text": fact["text"], "voice": fact["voice"], "about": fact["entity_kind"], "status": fact["status"]}
        for fact in _facts(conn) if fact["id"] not in before
    ]}


def _facts(conn) -> list[dict]:
    return db.facts(conn, layers=db.LAYERS, statuses=db.STATUSES)
