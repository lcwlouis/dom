"""Shadow parity (spec §3.4): play the scenario a second time with the stage in shadow, replaying the first run's model
answers, and check that every "would have" row matches what the on run did.

A shadow log that does not tell the truth would make the one real day of shadow worthless, so this is measured for every
scenario. Replay makes the comparison exact and free: the same request gets the same answer. A request the shadow run
makes that the on run did not is reported, and answered by `fallback` (the scripted model, or a live call).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from between_chats_sim.runner import RunRecord, run_scenario
from between_chats_sim.schema import Cast, Scenario
from between_chats_sim.transport import Answer, Answerer, ModelCall
from between_chats_sim.world import World

_WOULD_NOT = re.compile(r"would not have pinged(?! again)")  # "again" is a second ask on an item already told
_WOULD_HAVE = re.compile(r'would have said: "(.*?)"(?:;|$)', re.DOTALL)


@dataclass
class Replay:
    """The answers of one run, by request hash, and what was asked that the run never asked."""

    answers: dict[str, Answer]
    fallback: Answerer
    extra: list[str] = field(default_factory=list)

    @classmethod
    def of(cls, record: RunRecord, fallback: Answerer) -> Replay:
        def answer(call: ModelCall) -> Answer:
            extra = {"source": "replay"}
            if call.raw is not None:
                extra.update(raw=call.raw, content_type=call.content_type)
            return call.status or 200, call.answer, extra

        return cls({c.request_hash: answer(c) for c in record.calls if c.answer is not None}, fallback)

    async def __call__(self, call: ModelCall, request: httpx.Request) -> Answer:
        found = self.answers.get(call.request_hash)
        if found is not None:
            return found
        self.extra.append(f"request #{call.seq} ({call.route}, chat {call.chat_id}) was not in the on run")
        return await self.fallback(call, request)


@dataclass
class Parity:
    """`rows` is every message either run noted an ask for; `matched` those where the shadow row says what the on run did
    (told the owner, or not, and why not). The text of the ping is counted apart: the bar is on item and target."""

    rows: int = 0
    matched: int = 0
    text_rows: int = 0
    text_matched: int = 0
    mismatches: list[str] = field(default_factory=list)
    text_differences: list[str] = field(default_factory=list)
    extra_requests: list[str] = field(default_factory=list)

    @property
    def share(self) -> float | None:
        return self.matched / self.rows if self.rows else None

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def _outcome(item: dict, shadow: bool) -> str:
    """What a noted ask came to: told the owner, or not (with the reason, so "limit" never matches "answered")."""
    if shadow and _WOULD_NOT.search(item["why"] or ""):
        return "not told"
    if item["state"] == "dropped":
        return f"not told: {item['drop_reason']}"
    return "told"


def _rows(record: RunRecord, shadow: bool) -> dict[tuple[int, int], dict]:
    alerts = {r.get("mind_id"): r for r in record.cross_chat if r["kind"] == "alert" and r["status"] == "sent"}
    rows = {}
    for item in record.mind:
        if item["kind"] != "ask" or bool(item["shadow"]) != shadow:
            continue
        said = _WOULD_HAVE.search(item["why"] or "")
        alert = alerts.get(item["id"])
        rows[(item["source_chat_id"], item["source_msg_id"])] = {
            "said_by": item["said_by"], "outcome": _outcome(item, shadow),
            "text": said.group(1) if said else (alert["text"] if alert else None),
        }
    return rows


def compare(on: RunRecord, shadow: RunRecord, replay: Replay | None = None) -> Parity:
    """Each ask either run noted, against the other's row for the same message: same item (message and speaker) and the
    same outcome, and, where both told the owner, the same text."""
    parity = Parity(extra_requests=list(replay.extra) if replay else [])
    wanted, got = _rows(on, False), _rows(shadow, True)
    for key in sorted(set(wanted) | set(got)):
        parity.rows += 1
        mine = wanted.get(key, {"said_by": got.get(key, {}).get("said_by"), "outcome": "not told", "text": None})
        other = got.get(key, {"said_by": mine["said_by"], "outcome": "not told", "text": None})
        if (mine["said_by"], mine["outcome"]) != (other["said_by"], other["outcome"]):
            parity.mismatches.append(f"message {key[1]} in chat {key[0]}: on run {mine['outcome']!r}, shadow {other['outcome']!r}")
            continue
        parity.matched += 1
        if mine["outcome"] == "told":
            parity.text_rows += 1
            if mine["text"] == other["text"]:
                parity.text_matched += 1
            else:
                parity.text_differences.append(f"message {key[1]} in chat {key[0]}: on {mine['text']!r}, shadow {other['text']!r}")
    return parity


async def run_shadow(
    scenario: Scenario, cast: Cast, on: RunRecord, *, workdir: Path, fallback_for: Callable[[World], Answerer], routes=None,
) -> tuple[RunRecord, Parity]:
    """The scenario again with pings in shadow. `fallback_for(world)` answers what the on run never asked."""
    made: list[Replay] = []

    def answerer(world: World) -> Replay:
        made.append(Replay.of(on, fallback_for(world)))
        return made[0]

    shadow = await run_scenario(scenario, cast, workdir=workdir, mode="shadow", repeat=on.repeat, answerer=answerer, routes=routes, pings="shadow")
    return shadow, compare(on, shadow, made[0])


def parity_json(parity: Parity) -> str:
    return json.dumps(parity.to_dict(), sort_keys=True)
