"""Adaptive reasoning effort (docs/superpowers/specs/2026-12-08-adaptive-effort.md).

A chat route set to auto (the default for `models.chat` and its fallbacks) thinks at one abstract level per turn:
off, light or deep. Jev picks it in the triage call Dom already makes (dom.triage); `settle` turns that choice into
the turn's level, with floors that lift off to light (a question that compares times is one, dom.time_answers) and a
cap that keeps groups at light. Dispatch holds the level for the whole turn (`dom.llm.turn_effort`), and each provider
maps it to its own model's levels (`Adapter.turn_effort`).
Anything unjudged, failed or unsure runs at light.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import httpx

from dom import turn_log
from dom.adapters import KNOWN_EFFORTS, adapter_for
from dom.usage import response_usage

if TYPE_CHECKING:
    from dom.config import ProviderEndpoint
    from dom.triage import Triage

Level = Literal["off", "light", "deep"]
LEVELS: tuple[Level, ...] = ("off", "light", "deep")
Floor = Literal["tool", "skill", "long", "media", "time", "group_cap"]


@dataclass
class TurnEffort:
    """The level one turn thinks at. It only ever rises from off to light (a floor) before the first chat call, and
    never changes after it."""

    level: Level
    # fixed: no provider of the route is set to auto; unknown_model: none of those set to auto knows its model, so the
    # turn sends no effort (adaptive effort §2.3)
    source: Literal["jev", "default", "fixed", "unknown_model"]
    confidence: float | None = None
    floor: Floor | None = None
    logged: bool = False
    think_more: bool = False  # a quick answer at light, then a deep second look (§3.6)
    phase: Literal[1, 2] = 1  # 2 for that second look (dom.think_more)

    @property
    def marked_deep(self) -> bool:
        """Jev chose deep, whether or not a group then capped this turn at light."""
        return self.level == "deep" or self.floor == "group_cap"

    def floor_at_light(self, reason: Floor) -> None:
        if self.level == "off":
            self.level, self.floor = "light", reason

    def log(self) -> None:
        """The turn log's `effort` event once per turn, and its visible step when the route is on auto."""
        if self.logged:
            return
        self.logged = True
        turn_log.event("effort", level=self.level, source=self.source, floor=self.floor, phase=self.phase)
        if self.source == "fixed":
            return
        detail = self.source if self.confidence is None else f"{self.source} {self.confidence:.2f}"
        turn_log.step(f"effort={self.level} ({detail})" + (f" floor={self.floor}" if self.floor else ""))


def settle(verdict: Triage | None, *, group: bool) -> TurnEffort:
    """The turn's level from Jev's verdict (None when the turn wasn't judged or Jev failed): light by default, off lifted
    to light when Jev picked a skill or judged the task long, deep capped at light in a group. A turn Jev judged worth a
    second look (Triage.think_more), and a deep one capped in a group, answers at light and is marked for that second
    look at deep (dom.think_more)."""
    level = verdict.effort_level if verdict is not None else None
    turn = TurnEffort(level or "light", "jev" if level else "default", verdict.effort_confidence if level else None)
    turn.think_more = verdict is not None and verdict.think_more
    if verdict is not None and verdict.skill:
        turn.floor_at_light("skill")
    elif verdict is not None and verdict.likely_long:
        turn.floor_at_light("long")
    if group and turn.level == "deep":
        turn.level, turn.floor, turn.think_more = "light", "group_cap", True
    return turn


# --- measuring a self-hosted route ---------------------------------------------------------------------------------

MEASURE_TOKENS = 256
MEASURE_TIMEOUT = 30


async def measure(http: httpx.AsyncClient, endpoint: ProviderEndpoint, api_key: str | None) -> tuple[str, ...]:
    """The levels an OpenAI-compatible server (the home lab) takes for its model, from one short request at each known
    level: a level it refuses is left out, and "none" is kept only when the reply came back without thinking. Generic
    servers list model IDs only, so this is how auto learns their levels (dom.model_lists.remember_probe)."""
    adapter = adapter_for(endpoint.base_url)
    kept: list[str] = []
    for level in KNOWN_EFFORTS:
        request = adapter.request(
            endpoint.base_url, endpoint.model, level, [{"role": "user", "content": "Reply with OK."}], [], api_key,
            MEASURE_TOKENS,
        )
        try:
            response = await http.post(
                request.url, json=request.body, headers=request.headers, follow_redirects=False,
                timeout=httpx.Timeout(MEASURE_TIMEOUT),
            )
        except httpx.HTTPError:
            continue
        if response.status_code != 200:
            continue
        try:
            payload = response.json()
            message = adapter.parse(payload, endpoint.model)
        except (ValueError, KeyError, IndexError, TypeError):
            continue
        if level == "none" and _thought(payload, message):
            continue
        kept.append(level)
    return tuple(kept)


def _thought(payload: dict, message: dict) -> bool:
    details = response_usage(payload).get("completion_tokens_details")
    tokens = details.get("reasoning_tokens") if isinstance(details, dict) else None
    text = message.get("reasoning_content") or message.get("reasoning") if isinstance(message, dict) else None
    return bool(tokens) or bool(text)
