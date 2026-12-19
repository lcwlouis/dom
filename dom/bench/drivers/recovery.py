"""The `recovery` driver: the escalation recovery call on a turn's own request (spec §3.4, §6.0 case 18).

After a failed turn round, `EscalationTurn.complete` asks the same model once more with the round's messages and
tools: `local.complete(messages, tools, once=True, timeout=RECOVERY_TIMEOUT)` (escalation.py:486), inside the turn's
`model_request` and effort. The world has no escalation client, so that wrap never runs; this driver stands in for it.
It runs the case as a `turn` with `app.client` behind `_Recovery`, whose first call is that recovery call on what the
turn's first round sends, and then answers the turn `no_response`, so nothing else is asked or sent. What the
recovery call answered is read as Dom reads an answer (`parse_actions`): its bubbles are the returned `text`, and the
call's own span is `timed_s` (what `within-limit` reads, not the turn around it); a failed call is raised again once
the turn has ended.
"""

from __future__ import annotations

import json
from time import monotonic

from dom.agent import parse_actions
from dom.bench.drivers import register_driver
from dom.bench.drivers.turns import turn
from dom.escalation import RECOVERY_TIMEOUT

NO_RESPONSE = json.dumps({"no_response": True})


class _Recovery:
    """`app.client` for one turn: every other attribute is the real client's."""

    def __init__(self, client):
        self.client = client
        self.reply: dict | None = None
        self.error: Exception | None = None
        self.asked = False
        self.seconds = 0.0

    def __getattr__(self, name):
        return getattr(self.client, name)

    async def complete(self, messages: list[dict], tools: list[dict], **_) -> dict:
        if not self.asked:
            self.asked = True
            started = monotonic()
            try:
                self.reply = await self.client.complete(messages, tools, once=True, timeout=RECOVERY_TIMEOUT)
            except Exception as exc:  # raised again after the turn, so the turn's own stand-in never answers for it
                self.error = exc
            self.seconds = round(monotonic() - started, 3)
        return {"role": "assistant", "content": NO_RESPONSE}


@register_driver("recovery")
async def recovery(world) -> dict:
    app = world.app
    real = app.client
    app.client = recovering = _Recovery(real)
    try:
        await turn(world)
    finally:
        app.client = real
    if recovering.error is not None:
        raise recovering.error
    if not recovering.asked:
        raise ValueError(f"{world.case.id}: the turn asked the model nothing")
    actions = parse_actions((recovering.reply or {}).get("content"))
    if actions is None or actions.no_response or not actions.bubbles:
        return {"timed_s": recovering.seconds}
    return {"text": "\n".join(bubble.text for bubble in actions.bubbles), "timed_s": recovering.seconds}
