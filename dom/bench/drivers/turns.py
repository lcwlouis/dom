"""The `turn` driver: one reply to the seeded newest message, through `Dispatcher._run_turn` (spec §3.4).

It is called the way `Dispatcher._respond` calls it once a message is judged worth an answer (dispatch.py:2690-2701):
inside `model_request("chat", ...)` and `turn_effort(settle_effort(<verdict>, group=...))` after `attach_listed`, with a
`TurnAttempt` and the live `IncomingMessage`. The verdict is a `Triage` carrying the case's level and think_more, as
Jev's would, so the level reaches the request through `settle` and `Adapter.turn_effort` as in production. A case with
`pinned` replies runs the same way: the run's transport answers them before any live call (`dom.bench.capture`). A
case with a `jev` table has Jev (StubJev) on for the questions the reply path asks itself.
"""

from __future__ import annotations

import asyncio
import logging
from functools import partial

from dom import turn_log
from dom.bench.drivers import register_driver
from dom.bench.stubs import StubJev
from dom.dispatch import QueueWaits, TurnAttempt
from dom.effort import settle as settle_effort
from dom.llm import current_effort, turn_effort
from dom.model_lists import attach as attach_listed
from dom.triage import Triage
from dom.usage import model_request

log = logging.getLogger(__name__)
# Jev's effort answer for each level: confident, so `Triage.effort_level` reads it back unchanged. A think_more turn is
# a light answer with enough weight on now_then_more for `Triage.think_more` (dom.triage.THINK_MORE_MIN).
THINK_MORE_PROBABILITIES = {"light": 0.6, "now_then_more": 0.4}


def verdict(level: str, think_more: bool = False) -> Triage:
    """A confident reply verdict at `level`, as Jev gives one."""
    return Triage(
        action="reply", emoji=None, kapoh=None, confident=True, confidence=1.0, effort=level, effort_confidence=1.0,
        effort_probabilities=dict(THINK_MORE_PROBABILITIES) if think_more and level == "light" else None,
    )


@register_driver("turn")
async def turn(world) -> None:
    case, app = world.case, world.app
    dispatch, store = app.dispatch, app.store
    live = world.newest
    if live is None:
        raise ValueError(f"{case.id}: a turn case needs a message")
    chat_id = world.chat_id
    newest = await store.get_message(chat_id, live.msg_id)
    if case.jev:  # the decisions the reply path asks for itself; unnamed questions stay unanswered
        dispatch.jev = StubJev(case.jev)
    scope = store.scope_for(chat_id, live.chat_type)
    habits = dispatch._habits()
    until = await dispatch.presence.go_online(chat_id, habits)
    window = await dispatch._window(chat_id, newest)
    trace = turn_log.current() or turn_log.TurnTrace()
    attempt = dispatch._active[chat_id] = TurnAttempt(
        asyncio.current_task(), newest.msg_id, trace, dispatch.now(), thread_id=newest.thread_id,
    )
    attempt.answering, attempt.tier = True, "next"
    try:
        with model_request("chat", chat_id, partial(dispatch.model_allowed, chat_id)), \
                turn_effort(settle_effort(verdict(case.level, bool(case.think_more)), group=scope == "group")):
            try:
                known = await attach_listed(store, app.client)
            except Exception:  # as `_respond`: a failed read counts the models as unknown
                log.warning("reading the chat models' effort levels failed in chat %s", chat_id, exc_info=True)
                known = "unknown"
            if known != "known":
                current_effort().source = "fixed" if known == "fixed" else "unknown_model"
            await dispatch._run_turn(
                chat_id, scope, newest, live, window, until, 0, False, habits, attempt, None, [], None,
                QueueWaits(dispatch.now(), None), tier="next",
            )
        attempt.commit()
    finally:
        if dispatch._active.get(chat_id) is attempt:
            del dispatch._active[chat_id]
