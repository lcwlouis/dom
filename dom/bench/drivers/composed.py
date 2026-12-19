"""The `composed` driver: a message Dom writes on his own, through its production entry point (spec §3.4).

`seed.entry` names the entry point. `opener` is `Openers._maybe(chat_id, scope, now, commit, mark_attempt)`, called as
`Openers._check_chat` calls it, under `protect_send`. `morning` is the assistant's background tick
(`Assistant.tick`), whose `_send` calls `scheduled_send.compose_and_deliver(kind="assistant")` (dom/assistant.py:249)
and delivers the plan. The state they read is seeded as their tests seed it (tests/test_openers.py `ready_chat` and
`always_try`): the window was read when Dom last answered it, and the opener's chance draw always hits.

`Assistant._send` opens its own trace (`turn_log.capture`); while a composed case runs, that capture keeps the
sample's trace instead, so its calls and steps are the sample's.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from dom import turn_log
from dom.bench.drivers import register_driver


class _Hit:
    """The opener's chance draw (`MINUTE_CHANCE`), always a hit, as tests/test_openers.py `Draw(0)`."""

    def random(self) -> float:
        return 0.0


async def _opener(world) -> None:
    app = world.app
    openers = app.dispatch.openers
    openers.rng = _Hit()
    scope = app.store.scope_for(world.chat_id, "group" if world.chat_id < 0 else "private")
    with app.dispatch.protect_send() as commit:
        await openers._maybe(world.chat_id, scope, app.dispatch.now(), commit, lambda: None)


async def _morning(world) -> None:
    app = world.app
    with _one_trace():
        await app.assistant.tick(app.dispatch.now())


ENTRIES = {"opener": _opener, "morning": _morning}


@register_driver("composed")
async def composed(world) -> None:
    entry = ENTRIES.get(world.case.seed.get("entry"))
    if entry is None:
        raise ValueError(f"{world.case.id}: seed.entry is one of {', '.join(ENTRIES)}")
    store = world.app.store
    if (latest := await store.latest_chat_message(world.chat_id)) is not None:
        await store.mark_chat_read(world.chat_id, latest[0])  # Dom read the window when he last answered
    await entry(world)


@contextmanager
def _one_trace() -> Iterator[None]:
    """`turn_log.capture` records into the trace already running, so an entry point's own capture is the sample's."""
    real = turn_log.capture

    def capture(*args, trace=None, **kwargs):
        return real(*args, trace=trace or turn_log.current(), **kwargs)

    turn_log.capture = capture
    try:
        yield
    finally:
        turn_log.capture = real
