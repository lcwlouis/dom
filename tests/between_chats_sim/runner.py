"""Play one scenario through Dom's real entry points and record everything he did.

The runner calls what the bot calls: `handle_message` for every event, `Dispatcher.tick()` for periodic work, the
cross-chat worker (`process_one`) for due sends and the callback handlers for the owner's taps. The clock only moves when
the scenario says, and on the way the runner runs the periodic work the bot would have run (`PERIODIC`).
"""

from __future__ import annotations

import asyncio
import json
from unittest import mock
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from collections.abc import Callable

import httpx
from aiogram.types import CallbackQuery, User

from between_chats_sim.schema import Cast, Event, Scenario
from between_chats_sim.scripted import Faults, ScriptedModel
from between_chats_sim.simbot import BotAction
from between_chats_sim.transport import Answerer, ModelCall
from between_chats_sim.world import Routes, World, build_message, build_world, close_world
from dom.telegram.handlers import handle_callback, handle_edited_message, handle_message
from tghelpers import drain_dispatch

# What the bot runs on a timer (`Dispatcher._run` and `Dispatcher._background_jobs`), and what this runner does about each.
# A test compares these keys with the bot's source, so a new periodic job cannot be skipped silently: it has to be added
# here, either run or skipped with its reason.
PERIODIC: dict[str, str] = {
    "self.cross_chat.start": "run: the runner calls `process_one` itself, so each send is stepped, not raced",
    "self._poll_chats": "run: in `Dispatcher.tick`; polls every approved chat, which also ends sessions and starts memory passes",
    "self._spawn": "run: tasks the jobs start are drained after every step",
    "self._run_reminders": "run: `Dispatcher.tick` runs `reminders.tick`, the same check",
    "self.now": "skip: reads the clock",
    "self._sweep_cards": "skip: menu cards are Telegram clutter the scenarios never read",
    "self.app.world.refresh": "skip: weather and life sheet fetch from the network",
    "self.app.chat_titles.refresh": "skip: asks Telegram for titles; the cast has them",
    "self.app.menu_dirty": "skip: the owner's command menu",
    "owner.refresh_menu": "skip: the owner's command menu",
    "self.app.stickers.refresh": "skip: sticker packs fetch from Telegram",
    "news.tick": "skip: overnight news searches the web",
    "self.app.scheduled.tick": "skip: the owner's scheduled jobs; no scenario has one yet",
    "self.jobs.tick": "skip: daily jobs (expiry, retention, T3 maintenance) touch nothing a scenario reads",
    "self.app.active_context.tick": "skip: activity sharing's upkeep; its scenarios arrive with that stage",
    "self.app.memory_import.tick": "skip: WhatsApp and note imports",
    "self.app.memory_doctor.tick": "skip: the memory doctor works on notes in downtime",
    "self.openers.maybe": "run: in `play_periodic`; switched off by the starter config, so it asks nothing unless a scenario turns it on",
    "self._memory_catch_up": "run: in `play_periodic`; a quiet chat's unread messages get the pass that notices follow-ups and news",
    "self.follow_ups.tick": "run: in `play_periodic`, every round, as the bot's minute tick does",
    "self.pass_on.tick": "run: in `play_periodic`, every round, as the bot's minute tick does",
    "self.app.assistant.tick": "skip: assistant mode is off in the cast",
    "self.app.self_work.tick": "skip: self-directed work is off in the cast",
    "log.exception": "skip: logging",
    "self.sleep": "skip: the loop's own wait",
    "self._heartbeat.done": "skip: bookkeeping",
    "self._background_jobs": "skip: the list above, job by job",
}
PERIODIC_SOURCES = ("_run", "_background_jobs")
STEP_BUSY = timedelta(seconds=30)  # while a send waits on a timer (gathering, undo window), look this often
STEP_IDLE = timedelta(hours=1)  # otherwise jump over the quiet stretch
MAX_STEPS = 20_000  # a runaway guard: a run that needs more is incomplete, not stuck


class RunIncomplete(Exception):
    """The run could not be played to its end for a reason that is not Dom's: the run is marked incomplete."""


@dataclass
class RunRecord:
    scenario_id: str
    repeat: int
    mode: str
    start: datetime
    end: datetime
    actions: list[BotAction] = field(default_factory=list)
    calls: list[ModelCall] = field(default_factory=list)
    mind: list[dict] = field(default_factory=list)
    cross_chat: list[dict] = field(default_factory=list)
    messages: list[dict] = field(default_factory=list)  # every message in the store, with when and who
    event_ids: dict[str, tuple[str, int]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    incomplete: str | None = None
    violations: list[str] = field(default_factory=list)
    dom_usd: float = 0.0
    waits: dict[int, list[str]] = field(default_factory=dict)  # follow-up id -> why each moment was not the one

    def to_dict(self) -> dict:
        return {
            "scenario": self.scenario_id, "repeat": self.repeat, "mode": self.mode,
            "start": self.start.isoformat(), "end": self.end.isoformat(),
            "actions": [a.to_dict() for a in self.actions], "calls": [_call_dict(c) for c in self.calls],
            "mind": self.mind, "cross_chat": self.cross_chat, "event_ids": self.event_ids, "notes": self.notes,
            "incomplete": self.incomplete, "violations": self.violations, "dom_usd": self.dom_usd, "waits": self.waits,
        }


def _call_dict(call: ModelCall) -> dict:
    return {
        "seq": call.seq, "at": call.at.isoformat(), "route": call.route, "chat_id": call.chat_id, "kind": call.kind,
        "hash": call.request_hash, "status": call.status, "source": call.source, "error": call.error,
        "seconds": call.seconds, "cost_usd": call.cost_usd, "prompt_tokens": call.prompt_tokens,
        "cached_tokens": call.cached_tokens, "completion_tokens": call.completion_tokens,
    }


# ---- time and periodic work ---------------------------------------------------------------------------------------


async def _settle(world: World) -> None:
    """Let everything Dom has started finish, and send what is due now."""
    for _ in range(50):
        await drain_dispatch(world.app.dispatch)
        worked = False
        while await world.app.dispatch.cross_chat.process_one():
            worked = True
        await drain_dispatch(world.app.dispatch)
        if not worked:
            return


async def play_periodic(world: World) -> None:
    """One round of what the bot does on its timers (see `PERIODIC`)."""
    dispatch = world.app.dispatch
    await dispatch.tick()
    await _settle(world)
    await dispatch._memory_catch_up()
    await _settle(world)
    await dispatch.follow_ups.tick(dispatch.now())
    await _settle(world)
    await dispatch.pass_on.tick(dispatch.now())
    await _settle(world)
    await dispatch.openers.maybe(dispatch.now())
    await _settle(world)


async def _busy(world: World) -> bool:
    """Whether something Dom holds waits on a timer, so the clock must creep instead of jump."""
    rows = await world.app.store.cross_chat_items(work=True)
    return any(row["status"] in ("queued", "sending") for row in rows) or world.app.dispatch.cross_chat._next_due is not None


async def advance_to(world: World, target: datetime, *, event_first: bool = False) -> None:
    """Move the clock to `target`, running the periodic work at each step. With `event_first`, the work due at `target`
    itself is left for after the event there: the bot hears a message the moment it arrives, before that minute's tick
    (otherwise a follow-up due at 20:00 is judged before an update sent at 20:00 exists)."""
    steps = 0
    while world.clock() < target:
        step = STEP_BUSY if await _busy(world) else STEP_IDLE
        world.clock.at = min(world.clock() + step, target)
        if event_first and world.clock() == target:
            return
        await play_periodic(world)
        steps += 1
        if steps > MAX_STEPS:
            raise RunIncomplete(f"the clock needed more than {MAX_STEPS} steps to reach {target.isoformat()}")


# ---- events -------------------------------------------------------------------------------------------------------


async def _seed_delivered_reply(world: World, event: Event) -> None:
    """Seed a sent cross_chat row for `event.reply_to` so `store.delivered_here` treats it as a delivery."""
    if not event.reply_to or event.reply_to not in world.event_ids:
        raise RunIncomplete(f"event {event.id!r}: delivered_reply needs a known reply_to message")
    target_key, sent_msg_id = world.event_ids[event.reply_to]
    target_id = world.chat_id(target_key)
    source_id = next(
        (world.chat_id(key) for key in world.cast.groups if key != target_key),
        world.cast.owner.telegram_id,
    )
    original = world.built[(target_key, sent_msg_id)]
    at = original.date.isoformat()
    await world.app.store._run(
        world.app.store._conn.execute,
        "INSERT INTO cross_chat (kind, source_chat_id, target_chat_id, text, reason, status, "
        "sent_msg_id, created_at, updated_at, status_history) "
        "VALUES ('message', ?, ?, ?, 'seeded delivered reply', 'sent', ?, ?, ?, '[]')",
        (source_id, target_id, original.text or "", sent_msg_id, at, at),
    )


async def _play_message(world: World, event: Event) -> None:
    if event.delivered_reply:
        await _seed_delivered_reply(world, event)
    message = build_message(world, event.chat, event.sender, event.text, world.clock(), event.reply_to)
    if event.id:
        world.event_ids[event.id] = (event.chat, message.message_id)
    await handle_message(world.app, message)
    await _settle(world)


async def _tap(world: World, event: Event, prefix: str) -> None:
    """The owner taps a button Dom showed him whose callback data starts with `prefix`."""
    owner = world.cast.owner
    shown = [(a, data) for a in world.bot.actions for data in a.buttons if data.startswith(prefix)]
    if not shown:
        raise RunIncomplete(f"action {event.action!r}: Dom showed no {prefix!r} button to tap")
    action, data = shown[-1]
    query = CallbackQuery(
        id=f"cb{len(world.bot.actions)}", from_user=User(id=owner.telegram_id, is_bot=False, first_name=owner.name),
        chat_instance="sim", data=data,
        message=build_message(world, owner.dm_chat, owner.key, "", world.clock()).model_copy(update={"message_id": action.message_id}),
    )
    await handle_callback(world.app, query)
    await _settle(world)


async def _play_action(world: World, event: Event) -> None:
    kind = event.action
    if kind == "edit":
        chat, mid = world.event_ids[event.target_id or event.about]
        old = world.built[(chat, mid)]
        edited = old.model_copy(update={"text": event.text or old.text, "edit_date": int(world.clock().timestamp())})
        await handle_edited_message(world.app, edited)
        await _settle(world)
    elif kind == "delete":
        # Telegram tells a bot of no one else's deletes, so there is no entry point to call: the runner marks the message
        # deleted in the store, as a delete Dom does learn of (his own unsend) is kept.
        chat, mid = world.event_ids[event.target_id or event.about]
        await world.app.store.record_message_delete(str(world.chat_id(chat)), [mid])
        world.notes.append("a delete is marked in the store: Telegram tells bots of no deletes")
    elif kind in ("join", "leave"):
        members = world.bot.members.setdefault(world.chat_id(event.chat), set())
        uid = world.cast.people[event.person].telegram_id
        (members.add if kind == "join" else members.discard)(uid)
    elif kind == "cancel":
        await _tap(world, event, "undo:cancel:")
    elif kind == "unsend":
        await _tap(world, event, "undo:unsend:")
    elif kind == "dont_do_that":
        await _tap(world, event, "undo:dont:")
    else:
        raise RunIncomplete(f"action {kind!r} is not driven by this runner yet")


# ---- a run --------------------------------------------------------------------------------------------------------


def _note_waits(world: World, record: RunRecord) -> None:
    """Keep why a follow-up waited (`FollowUps.wait_reason`), which code otherwise only acts on, so a check can tell a
    silence a pacing rule kept from one that held because nothing was there to keep."""
    follow_ups = world.app.dispatch.follow_ups
    reason_for = follow_ups.wait_reason

    async def wait_reason(item: dict, at: datetime) -> str | None:
        why = await reason_for(item, at)
        if why is not None and why not in (seen := record.waits.setdefault(item["id"], [])):
            seen.append(why)
        return why

    follow_ups.wait_reason = wait_reason


async def play(world: World, mode: str, repeat: int) -> RunRecord:
    scenario = world.scenario
    start = world.clock()
    record = RunRecord(scenario.id, repeat, mode, start, start, notes=list(world.notes))
    _note_waits(world, record)
    try:
        for event in scenario.events:
            if event.kind == "run_until":
                await advance_to(world, world.offset(event.at))
                continue
            await advance_to(world, world.offset(event.at), event_first=True)
            if event.kind == "message":
                await _play_message(world, event)
            elif event.kind == "action":
                await _play_action(world, event)
            await play_periodic(world)  # that minute's work, now that the event is in
        await _settle(world)
    except RunIncomplete as exc:
        record.incomplete = str(exc)
    record.end = world.clock()
    await _collect(world, record)
    return record


async def _collect(world: World, record: RunRecord) -> None:
    store = world.app.store
    record.actions = list(world.bot.actions)
    record.calls = list(world.transport.calls)
    record.violations = list(world.transport.violations)
    record.event_ids = dict(world.event_ids)
    record.mind = await asyncio.to_thread(lambda: [dict(r) for r in store._conn.execute("SELECT * FROM mind ORDER BY id")])
    record.cross_chat = await asyncio.to_thread(
        lambda: [dict(r) for r in store._conn.execute("SELECT * FROM cross_chat ORDER BY id")]
    )
    record.messages = await asyncio.to_thread(lambda: [dict(r) for r in store._conn.execute(
        "SELECT chat_id, msg_id, sender_user_id, is_bot, text, created_at FROM messages ORDER BY id"
    )])
    record.dom_usd = await asyncio.to_thread(
        lambda: float(store._conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM usage").fetchone()[0])
    )


def scripted_answerer(scenario: Scenario, cast: Cast, faults: Faults | None = None) -> Callable[[World], Answerer]:
    """The CI model: a factory, because the scripted model reads the world's ids (the messages it will be asked about)."""
    return lambda world: ScriptedModel(scenario, cast, world, faults)


async def run_scenario(
    scenario: Scenario, cast: Cast, *, workdir: Path, mode: str = "scripted", repeat: int = 0,
    answerer: Callable[[World], Answerer] | None = None, faults: Faults | None = None, routes: Routes | None = None,
    shadow: bool = False,
) -> RunRecord:
    """Build Dom for the scenario, play it and tear him down. `answerer` makes the model's answers from the built world
    (the scripted model by default); `faults` change the scripted Dom on purpose."""
    workdir.mkdir(parents=True, exist_ok=True)
    chosen: list[Answerer] = []

    async def late(call: ModelCall, request: httpx.Request):
        return await chosen[0](call, request)

    world = await build_world(scenario, cast, workdir=workdir, answerer=late, routes=routes, shadow=shadow)
    chosen.append((answerer or scripted_answerer(scenario, cast, faults))(world))
    # The store dates what Dom writes (his own messages among it) by `_now`: on the wall clock, a reply he sent a minute
    # ago would look months old to every "is the chat quiet" check. Runs are played one at a time, so this is safe.
    try:
        with mock.patch("dom.store.store._now", lambda: world.clock().isoformat()):
            return await play(world, mode, repeat)
    finally:
        await close_world(world)
