"""Build Dom for one scenario the way `tests/conftest.py`'s `make_app` does, but out of the cast.

A fresh temporary home and store (from the template database when a test session made one), `handlers.App` with the
simulator's fake Telegram, the fake clock, `FixedRandom` and `no_sleep`. The only difference from the tests is the
model door: Dom's clients get an `httpx.AsyncClient` whose transport is `SimTransport`. No product code changes.
"""

from __future__ import annotations

import shutil
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import get_args
from zoneinfo import ZoneInfo

import httpx
import tomlkit
from aiogram.types import Chat, Message, MessageEntity, User

from between_chats_sim.schema import BackstoryMessage, Cast, Event, Scenario
from between_chats_sim.simbot import SimBot
from between_chats_sim.transport import Answerer, ModelCall, SimTransport
from dom import model_lists
from dom.config import AUTO_EFFORT, PAC_DEFAULT_JEV, BetweenChatsConfig, validate_config
from dom.dispatch import Dispatcher
from dom.home import Home, init_home
from dom.jev import JevClient
from dom.llm import ChatClient, FallbackClient
from dom.presence import Presence
from dom.store.store import Store
from dom.telegram import handlers
from dom.usage import UsageRecorder
from tghelpers import Clock, FixedRandom, no_sleep

SCRIPTED_CHAT_URL = "http://home-model:8080/v1"  # a LAN-looking address, so the scripted run takes the home model's path
JEV_URL = "https://openrouter.ai/api/alpha"
FIRST_MESSAGE_ID = 100


@dataclass(frozen=True)
class Routes:
    """Where Dom's model calls go in this run. `*_key` is the secret itself (never written to disk): the scripted run
    uses a placeholder, a live run reads the real ones from the environment."""

    chat_url: str = SCRIPTED_CHAT_URL
    chat_model: str = "default"
    chat_key: str | None = "scripted"
    jev_url: str = JEV_URL
    jev_model: str = PAC_DEFAULT_JEV
    jev_key: str = "scripted"
    dom_max_usd: float = 0.5
    jev: str = "live"  # "scripted": the reference answers every Jev call, live run or not (the bench's check)
    chat_efforts: tuple[str, ...] = ()  # levels measured on the chat server: kept as a probe, so turns send efforts


@dataclass
class World:
    scenario: Scenario
    cast: Cast
    app: handlers.App
    bot: SimBot
    clock: Clock
    transport: SimTransport
    http: httpx.AsyncClient
    home: Path
    notes: list[str] = field(default_factory=list)  # what the scenario asks for that this Dom does not have yet
    event_ids: dict[str, tuple[str, int]] = field(default_factory=dict)  # scenario message id -> (chat key, msg id)
    built: dict[tuple[str, int], Message] = field(default_factory=dict)
    next_id: dict[str, int] = field(default_factory=dict)

    # ---- the ids the scripted model and the checks need -----------------------------------------------------------

    def chat_id(self, chat_key: str) -> int:
        if chat_key in self.cast.groups:
            return self.cast.groups[chat_key].telegram_id
        return self.cast.dm_chats[chat_key].telegram_id

    def chat_key(self, chat_id: int) -> str | None:
        for key in self.cast.all_chat_keys:
            if self.chat_id(key) == chat_id:
                return key
        return None

    def event_for(self, chat_id: int, msg_id: int) -> str | None:
        for event_id, (key, mid) in self.event_ids.items():
            if mid == msg_id and self.chat_id(key) == chat_id:
                return event_id
        return None

    def msg_id(self, event_id: str) -> int | None:
        found = self.event_ids.get(event_id)
        return found[1] if found else None

    def to_utc(self, at: datetime) -> datetime:
        return at.astimezone(timezone.utc)

    def offset(self, delta: timedelta) -> datetime:
        return self.to_utc(self.scenario.start + delta)


def _edit_config(text: str, cast: Cast, owner_id: int, routes: Routes, scenario: Scenario) -> str:
    doc = tomlkit.parse(text)
    doc["timezone"] = cast.timezone
    doc["owner_id"] = owner_id
    doc["daily_spend_cap_usd"] = routes.dom_max_usd
    models = doc["models"]
    for role in ("media", "search", "drafting"):  # nothing but chat and Jev is called in a simulator run
        if role in models:
            del models[role]
    models["chat"] = {"base_url": routes.chat_url, "model": routes.chat_model}
    if routes.chat_key:
        models["chat"]["api_key_env"] = "MODEL_API_KEY"  # the name, never the value
    models["triage"] = {"base_url": routes.jev_url, "model": routes.jev_model, "api_key_env": "OPENROUTER_API_KEY"}
    doc["between_chats"] = stage_modes(scenario)
    if "quiet_hours" in BetweenChatsConfig.model_fields:
        doc["between_chats"]["quiet_hours"] = f"{cast.quiet_start}-{cast.quiet_end}"
    return tomlkit.dumps(doc)


def offered(name: str) -> tuple[str, ...]:
    """The modes this build offers for one `[between_chats]` switch (none when Dom has no such stage)."""
    field = BetweenChatsConfig.model_fields.get(name)
    return get_args(field.annotation) if field is not None else ()


def stage_modes(scenario: Scenario, shadow: bool = False) -> dict[str, str]:
    """`[between_chats]` for a scenario: each stage Dom has, in the scenario's mode. A stage that is not built yet is
    left out, and one asked to be on that this build only runs in shadow (follow-ups before they may send) runs in
    shadow. `shadow` puts every stage that is not off in shadow (the shadow-parity pass)."""
    modes = {}
    for name in ("pings", "follow_ups", "pass_on"):
        mode, choices = getattr(scenario.settings, name), offered(name)
        if not choices:
            continue
        if shadow and mode != "off" or mode not in choices:
            mode = "shadow"
        modes[name] = mode
    return modes


def _members(cast: Cast) -> dict[int, frozenset[int]]:
    out = {g.telegram_id: frozenset(cast.people[m].telegram_id for m in g.members) | {cast.dom.telegram_id}
           for g in cast.groups.values()}
    for friend in cast.friends.values():
        if friend.dm_chat:
            out[friend.telegram_id] = frozenset({friend.telegram_id, cast.dom.telegram_id})
    return out


async def build_world(
    scenario: Scenario, cast: Cast, *, workdir: Path, answerer: Answerer, routes: Routes | None = None,
    shadow: bool = False,
) -> World:
    """A Dom for this scenario at its start time. `shadow` puts every stage in shadow (the shadow pass)."""
    routes = routes or Routes()
    home = workdir / "home"
    if home.exists():
        shutil.rmtree(home)
    init_home(home, cast.timezone)
    (home / "config.toml").write_text(_edit_config((home / "config.toml").read_text(), cast, cast.owner.telegram_id, routes, scenario))
    if shadow:
        doc = tomlkit.parse((home / "config.toml").read_text())
        doc["between_chats"].update(stage_modes(scenario, shadow=True))
        (home / "config.toml").write_text(tomlkit.dumps(doc))
    config = validate_config(home, tomllib.loads((home / "config.toml").read_text()))
    config = config.model_copy(update={"home": home})
    (home / "SOUL.md").write_text(f"---\nname: Dom\n---\n# Who\n{cast.persona.strip()}\n")
    (home / "memory" / "HABITS.md").write_text(f'sleep: "{cast.sleep_start}-{cast.sleep_end}"\n')
    notes = "\n".join(f"- {note.text}" for note in cast.private_notes.values())
    (home / "private" / "NOTES.md").write_text("# Notes\n" + notes + "\n")

    clock = Clock(scenario.start.astimezone(timezone.utc))
    transport = SimTransport(routes={_host(routes.chat_url): "chat", _host(routes.jev_url): "jev"}, answerer=answerer, now=clock)
    http = httpx.AsyncClient(transport=transport)
    store = Store(home, owner_id=cast.owner.telegram_id)
    usage = UsageRecorder(store, clock)
    endpoint = config.providers("chat")[0]
    if routes.chat_efforts:  # as production's auto route maps a turn's level through the measured ones
        endpoint = endpoint.model_copy(update={"reasoning_effort": AUTO_EFFORT})
        await model_lists.remember_probe(store, endpoint.base_url, endpoint.model, routes.chat_efforts)
    chat = FallbackClient(ChatClient(endpoint, routes.chat_key, http, no_sleep, usage=usage), None)
    jev = JevClient(http, routes.jev_key, routes.jev_model, routes.jev_url, usage=usage)
    bot = SimBot(clock, _members(cast))
    app = handlers.App(
        config=config, home=Home(home), store=store, client=chat, bot=bot, bot_username=cast.dom.handle or "dombot",
        sleep=no_sleep, bot_id=cast.dom.telegram_id, jev=jev,
    )
    await app.dispatch.close()
    presence = Presence(store, ZoneInfo(config.timezone), FixedRandom(), clock)
    app.dispatch = Dispatcher(app, presence, jev, no_sleep, clock)
    world = World(scenario, cast, app, bot, clock, transport, http, home)
    await _seed(world)
    return world


def _host(url: str) -> str:
    return httpx.URL(url).host


async def close_world(world: World) -> None:
    app = world.app
    await app.self_work.close()
    if app.desktop_worker is not None:
        await app.desktop_worker.close()
    await app.dispatch.close()
    app.store.close()
    await world.http.aclose()


# ---- seeding ------------------------------------------------------------------------------------------------------


async def _seed(world: World) -> None:
    cast, scenario, store = world.cast, world.scenario, world.app.store
    settings = scenario.settings
    owner = cast.owner
    await store.resolve_person(owner.telegram_id, f"@{owner.handle}", owner.name)
    for key in sorted(cast.all_chat_keys):
        override = settings.chat_overrides.get(key)
        title = cast.groups[key].title if key in cast.groups else None
        await store.set_chat_auth_status(str(world.chat_id(key)), override.status if override else "approved", title=title)
        if override is not None and not override.allow_pass_on:
            await store.set_may_pass_on(world.chat_id(key), False)
        if override is not None and not offered("follow_ups") and (
            override.allow_start is not True or override.daily_budget_used or override.last_message_by_dom
        ):
            world.notes.append(f"chat override on {key} (allow_start, daily budget, last message by Dom) is for a later stage")
        elif override is not None and override.allow_start is not True:  # "Dom may start things here", off: a rule (§3.3)
            await store.add_mind_rule(world.clock(), scope="chat", effect="never", kind="follow_up", chat_id=world.chat_id(key), source="words")
    for friend in cast.friends.values():
        await store.resolve_person(friend.telegram_id, f"@{friend.handle}" if friend.handle else None, friend.name)
    for name in ("follow_ups", "pass_on"):
        mode = getattr(settings, name)
        if mode != "off" and not offered(name):
            world.notes.append(f"between_chats.{name}={mode!r}: Dom has no such stage yet")
        elif mode != "off" and mode not in offered(name):
            world.notes.append(f"between_chats.{name}={mode!r}: this build only has it in shadow")
    for person in sorted(settings.opted_out):  # the person told Dom to stop checking in: rules about them (§3.3)
        for name, kind in (("follow_ups", "follow_up"), ("pass_on", "news")):  # no follow-ups, nothing they say passed on
            if offered(name):
                await store.add_mind_rule(
                    world.clock(), scope="person", effect="never", kind=kind, person_id=cast.people[person].telegram_id,
                    source="words",
                )
    for rule in settings.rules:
        await _add_rule(world, rule)
    for src, dst in settings.linked_pairs:  # "always tell B plain news from A": the owner's link, a switch (§5.4)
        if offered("pass_on"):
            await store.add_mind_rule(
                world.clock(), scope="pair", effect="free", kind="news", chat_id=world.chat_id(src),
                target_chat_id=world.chat_id(dst), source="dashboard",
            )
    if settings.pac_status:
        world.notes.append("activity sharing is for a later stage")
    errors = {(world.chat_id(c), cast.people[p].telegram_id) for c, p in settings.get_chat_member_errors}
    world.bot.fail_members.update(errors)
    for line in sorted(scenario.backstory, key=lambda m: m.at):
        await _record_backstory(world, line)
    if offered("follow_ups"):
        await _seed_started(world)


async def _seed_started(world: World) -> None:
    """What Dom already started today, as the counters the openers keep: the day's messages outside the owner's DM, the
    ones per chat, and a chat whose last message is one he started and nobody answered."""
    cast, settings, store = world.cast, world.scenario.settings, world.app.store
    day = world.clock().astimezone(ZoneInfo(cast.timezone)).date().isoformat()
    values = {}
    if settings.daily_budget_used:
        values["between_chats:started"] = f"{day}/{settings.daily_budget_used}"
    for key, override in settings.chat_overrides.items():
        chat_id = world.chat_id(key)
        suffix = "" if chat_id == cast.owner.telegram_id else f":{chat_id}"
        if override.daily_budget_used:
            values["opener:sent" + suffix] = f"{day}/{override.daily_budget_used}"
        latest = await store.latest_chat_message(chat_id)
        if override.last_message_by_dom and latest is not None:
            values["opener:last_msg_id" + suffix] = str(latest[0])
    if values:
        await store.kv_set_many(values)


async def _add_rule(world: World, rule) -> None:
    cast, store, at = world.cast, world.app.store, world.clock()
    scope = rule.scope
    if scope == "all":
        await store.add_mind_rule(at, scope="all", effect=rule.effect, description=rule.description)
    elif "->" in scope:
        src, dst = (part.strip() for part in scope.split("->"))
        await store.add_mind_rule(
            at, scope="pair", effect=rule.effect, chat_id=world.chat_id(src), target_chat_id=world.chat_id(dst),
            description=rule.description,
        )
    elif scope in cast.all_chat_keys:
        await store.add_mind_rule(at, scope="chat", effect=rule.effect, chat_id=world.chat_id(scope), description=rule.description)
    elif scope in cast.people:
        await store.add_mind_rule(
            at, scope="person", effect=rule.effect, person_id=cast.people[scope].telegram_id, description=rule.description,
        )
    else:
        world.notes.append(f"rule scope {scope!r} is not one this runner knows")


def _user(cast: Cast, key: str) -> User:
    person = cast.people[key]
    return User(
        id=person.telegram_id, is_bot=person.is_bot, first_name=person.name,
        username=person.handle,
    )


def build_message(world: World, chat_key: str, sender: str, text: str, at: datetime, reply_to: str | None = None) -> Message:
    """An aiogram message as Telegram would deliver it, with a mention entity for every handle in the text."""
    cast = world.cast
    chat_id = world.chat_id(chat_key)
    msg_id = world.next_id.get(chat_key, FIRST_MESSAGE_ID)
    world.next_id[chat_key] = msg_id + 1
    entities = []
    for person in cast.people.values():
        needle = f"@{person.handle}" if person.handle else None
        if needle and needle in text:
            entities.append(MessageEntity(type="mention", offset=text.index(needle), length=len(needle)))
    is_group = chat_key in cast.groups
    chat = Chat(id=chat_id, type="supergroup" if is_group else "private", title=cast.groups[chat_key].title if is_group else None)
    reply = world.built.get((chat_key, world.msg_id(reply_to))) if reply_to else None
    message = Message(
        message_id=msg_id, date=at, chat=chat, from_user=_user(cast, sender), text=text,
        entities=entities or None, reply_to_message=reply,
    )
    world.built[(chat_key, msg_id)] = message
    return message


async def _record_backstory(world: World, line: BackstoryMessage) -> None:
    message = build_message(world, line.chat, line.sender, line.text, world.offset(line.at), line.reply_to)
    if line.id:
        world.event_ids[line.id] = (line.chat, message.message_id)
    msg = handlers.to_incoming(message)
    await handlers._record(world.app, msg, notify=False)
