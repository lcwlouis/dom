"""The `social` driver: a turn on a rendered social-continuity window (spec §3.4, §6.2).

`seed.window` names a window of `tests/fixtures/social_continuity/windows.jsonl`. Its rows in the window's own chat
are recorded as the case chat's history, Dom's as his and everyone else's as the case's chat partner (the owner in the
owner's DM), a minute apart and ending at the case's time; the last person's row is the message the turn answers. A
`task` window runs in the owner's DM with the task seeded from its `detail`: queued, ended in its `state`, and its
receipt recorded in the DM's history (`desktop.receipts.record_task_receipt`), ahead of the rows. Then the `turn`
driver answers it. An `initiative` window (one with `quiet_minutes`) has no message to answer: its rows end that long
before the case's time, and its case runs the `composed` driver's opener (`Openers._maybe`, which sends no level),
which renders the window with `seed_window` and decides whether Dom writes first.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta

from dom.bench.cases import Line
from dom.bench.checks.background import social_window
from dom.bench.drivers import register_driver
from dom.bench.drivers.turns import turn
from dom.bench.world import FIRST_MESSAGE_ID, _record_line
from dom.desktop.receipts import record_task_receipt
from dom.store import store as store_module

TASK_BRIEF = "Run the build"  # the window gives the task's state and detail; its brief is the bench's
ACTIVE = ("queued", "running", "waiting_owner")


@register_driver("social")
async def social(world) -> None:
    await seed_window(world)
    await turn(world)


async def seed_window(world) -> None:
    """The case's window (`seed.window`) recorded as the case chat's history."""
    window = social_window(world.case.seed["window"])
    rows = [row for row in window["window"] if row["scope"] == window["scope"]]
    quiet = timedelta(minutes=window.get("quiet_minutes", 0))
    start = world.clock() - quiet - timedelta(minutes=len(rows))
    if task := window.get("task"):
        if world.case.chat != "owner":
            raise ValueError(f"{world.case.id}: a task window runs in the owner's DM")
        await _seed_task(world, task, start - timedelta(minutes=1))
    partner = world.case.chat if world.case.chat.startswith("friend.") else "owner"
    for index, row in enumerate(rows):
        line = Line(who="dom" if row["speaker"] == "Dom" else partner, text=row["text"])
        msg = await _record_line(world, line, FIRST_MESSAGE_ID + index, start + timedelta(minutes=index + 1))
        if msg is not None:
            world.seeded.append(msg)
            world.newest = msg


async def _seed_task(world, task: dict, at: datetime) -> None:
    app = world.app
    owner = app.owner_id
    with _store_clock(at):
        key = await app.store.enqueue_desktop_task(owner, TASK_BRIEF)
        row = await app.store.update_desktop_task(
            key, owner, ("queued",), task["state"], error=task["detail"] if task["state"] == "failed" else None,
        )
        if row["status"] not in ACTIVE:
            await record_task_receipt(app, row)


@contextmanager
def _store_clock(at: datetime) -> Iterator[None]:
    """The store's own clock (`dom.store.store._now`, which its mixins read on every call) at `at`, so the seeded task
    and its receipt carry the bench clock's time, not today's."""
    real = store_module._now
    store_module._now = lambda: at.isoformat()
    try:
        yield
    finally:
        store_module._now = real
