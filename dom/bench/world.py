"""A sealed synthetic Dom for one bench case (spec §3.1).

Built the way `tests/conftest.py` `make_app` and `tests/between_chats_sim/world.py` build Dom, out of the fictional cast,
with no product code change. The chat route is the candidate alone; every other model role points at a blocked host
with no key, so it fails before any request. Jev is off (`jev=None`), the drafting route ends in the candidate, there
is no escalation client, and the desktop is `StubFleet`. The world's clock is the case's `at`; `bench_clock` also pins
the direct wall-clock reads in the prompt path to it, so two runs on different days send the same prompts.
"""

from __future__ import annotations

import importlib
import re
import shutil
import sys
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import tomlkit
from aiogram.types import Chat, Message, User
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NumberObject, StreamObject, TextStringObject

from dom import llm, model_lists, workspace
from dom.adapters import ListedModel
from dom.bench.cases import CHECKOUT, Case, Cast, Line
from dom.bench.stubs import StubFleet
from dom.config import AUTO_EFFORT, validate_config
from dom.dispatch import Dispatcher
from dom.escalation import RETRY_OFFER_SECONDS
from dom.gifs import GifSearch
from dom.goals import MAX_ACTIVE as MAX_GOALS
from dom.home import Home, init_home
from dom.llm import ChatClient, FallbackClient, routed_client
from dom.media import MediaDescriber
from dom.memory import service as memory_service
from dom.memory_edit import CHAT_SOURCE as MEMORY_EDIT_SOURCE
from dom.models import IncomingMessage, StoredMessage
from dom.presence import Presence
from dom.reminders import MAX_ACTIVE as MAX_REMINDERS
from dom.search import SearchClient, SearchRouter
from dom.store.store import Store, migrate_database
from dom.telegram import handlers
from dom.usage import UsageRecorder

BLOCKED_HOST = "bench-blocked.invalid"
BLOCKED_URL = f"http://{BLOCKED_HOST}/v1"
NO_KEY_ENV = "DOM_BENCH_NO_KEY"  # never set: a role that names it has no key, so it raises before any request
BLOCKED_ROLES = ("triage", "media", "drafting", "search", "escalation")
BOT_USERNAME = "dombot"
FIRST_MESSAGE_ID = 100
# The direct wall-clock reads in the prompt path (`doubts` and the memory pass's last-heard mark), pinned to the world's
# clock by `bench_clock`. A test shifts the real clock and asserts identical requests, so a new one is noticed.
PINNED_CLOCK_MODULES = ("dom.memory.prompt", "dom.memory.writer")
_AGO = re.compile(r"(\d+)([smhd])")
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}


@dataclass
class World:
    case: Case
    cast: Cast
    app: handlers.App
    bot: Any  # tests/tghelpers.py FakeBot
    clock: Any  # tests/tghelpers.py Clock, at the case's `at`
    http: httpx.AsyncClient
    home: Path
    fleet: StubFleet
    chat_id: int  # the case's chat
    newest: IncomingMessage | None = None  # the seeded newest message (`case.message`), for the turn driver
    seeded: list[IncomingMessage] = field(default_factory=list)  # every window line, oldest first
    gif_http: httpx.AsyncClient | None = None


def _helpers():
    """`tests/tghelpers.py`, with `tests/` on the path as `scripts/sim_between_chats.py` puts it: the bench runs from a
    checkout (spec §11.2)."""
    tests = str(CHECKOUT / "tests")
    if tests not in sys.path:
        sys.path.insert(0, tests)
    return importlib.import_module("tghelpers")


def chat_id_of(cast: Cast, key: str) -> int:
    """The Telegram chat id of a cast chat key (`owner`, `friend.<key>`, `group.<key>`)."""
    if key == "owner":
        return cast.owner.id
    kind, _, name = key.partition(".")
    if kind == "friend":
        return cast.friends[name].id
    if kind == "group":
        return cast.groups[name].id
    raise ValueError(f"{key!r} is not a cast chat")


# ---- the template home --------------------------------------------------------------------------------------------


def make_template(root: Path, cast: Cast) -> Path:
    """A fresh home with the cast's notes, made once and copied by every world: `SOUL.md`, the private notes, the shared
    memory and habits, a note for each person and group, and an empty database at the current version, so no world has to
    run every migration again."""
    root = Path(root)
    init_home(root, cast.timezone)
    files = {
        "SOUL.md": cast.soul,
        "private/USER.md": cast.user_md,
        "private/NOTES.md": cast.private_notes,
        "memory/MEMORY.md": cast.memory_md,
        "memory/HABITS.md": cast.habits_md,
    }
    for person in (cast.owner, *cast.friends.values()):
        if person.note:
            files[f"memory/people/{person.id}.md"] = person.note
    for group in cast.groups.values():
        if group.note:
            files[f"memory/chats/{group.id}.md"] = group.note
    for rel, text in files.items():
        if text:
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text.strip() + "\n")
    migrate_database(root / "state.db")
    return root


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for key, value in over.items():
        out[key] = _merge(out[key], value) if isinstance(value, dict) and isinstance(out.get(key), dict) else value
    return out


def world_config(raw: dict, case: Case, cast: Cast, *, base_url: str, model: str, key_env: str,
                 inputs: tuple[str, ...], chat_extra: dict | None = None) -> dict:
    """config.toml for a world: the template's, then the production profile, then the case's switches; the candidate
    as the only chat provider, and every other role overwritten with the blocked host (deleting one does nothing:
    `validate_config` merges the starter roles back)."""
    raw = _merge(raw, cast.profile.config)
    raw = _merge(raw, case.config)
    raw.update(timezone=cast.timezone, owner_id=cast.owner.id, leak_check=False)  # the leak check is Jev
    models = dict(raw.get("models", {}))
    models["chat"] = {"base_url": base_url, "model": model, "input": list(inputs), **(chat_extra or {})}
    if key_env:  # empty: a server with no key (`dom bench tailor` on such an endpoint)
        models["chat"]["api_key_env"] = key_env
    for role in BLOCKED_ROLES:
        models[role] = {"base_url": BLOCKED_URL, "model": "bench-blocked", "api_key_env": NO_KEY_ENV}
    models["search"]["provider"] = "openrouter"
    raw["models"] = models
    return raw


# ---- the world ----------------------------------------------------------------------------------------------------


async def build_world(
    case: Case, cast: Cast, *, http: httpx.AsyncClient, base_url: str, model: str, key_env: str, key: str | None,
    efforts: tuple[str, ...], inputs: tuple[str, ...], workdir: Path, template: Path | None = None,
    stale_listing: tuple[str, ...] | None = None, listing: tuple[ListedModel, ...] = (),
    chat_extra: dict | None = None,
) -> World:
    """A Dom for `case` at its `at`, calling only `base_url` through `http` (the run's `BenchTransport`). `efforts` are
    the levels the probes measured (none: no levels known, so turns send no effort); `stale_listing` writes that tuple
    as the measured levels instead (`compat.effort-stale`). `listing` is the endpoint's model list as the probes fetched
    it (`model_lists.fetch`), cached as the dashboard caches it: production's auto route looks a model up there before
    the measured levels (`model_lists.lookup`). `template`: a home from `make_template`, else one is made."""
    helpers = _helpers()
    home = Path(workdir) / "home"
    if home.exists():
        shutil.rmtree(home)
    if template is None:
        make_template(home, cast)
    else:
        shutil.copytree(template, home)
    raw = world_config(tomllib.loads((home / "config.toml").read_text()), case, cast, base_url=base_url, model=model,
                       key_env=key_env, inputs=inputs, chat_extra=chat_extra)
    (home / "config.toml").write_text(tomlkit.dumps(raw))
    config = validate_config(home, raw)
    if config.secret(NO_KEY_ENV):
        raise RuntimeError(f"{NO_KEY_ENV} is set: the bench's blocked roles must have no key")

    clock = helpers.Clock(case.at.astimezone(timezone.utc))
    store = Store(home, owner_id=cast.owner.id)
    usage = UsageRecorder(store, clock)
    endpoint = config.providers("chat")[0]
    if endpoint.reasoning_effort is None:  # auto, as `routed_client` sets the chat route
        endpoint = endpoint.model_copy(update={"reasoning_effort": AUTO_EFFORT})
    client = FallbackClient(ChatClient(endpoint, key, http, helpers.no_sleep, usage=usage), None)
    media = routed_client(config, "media", http, usage)  # the blocked host: describing anything fails before a request
    gif_http = httpx.AsyncClient(transport=_Unreachable())  # GIFs are on, but no search reaches KLIPY
    bot = helpers.FakeBot()
    app = handlers.App(
        config=config, home=Home(home), store=store, client=client, bot=bot, bot_username=BOT_USERNAME,
        sleep=helpers.no_sleep, bot_id=helpers.BOT_USER.id, jev=None,
        media_describer=MediaDescriber(media, bot), search_client=_blocked_search(config, http, usage),
        gifs=GifSearch("bench", gif_http) if cast.profile.gifs else None,
    )
    await app.dispatch.close()
    presence = Presence(store, ZoneInfo(config.timezone), helpers.FixedRandom(), clock)
    app.dispatch = Dispatcher(app, presence, None, helpers.no_sleep, clock)
    app.escalation_client = None
    app.draft_client = routed_client(config, "drafting", http, usage)  # the blocked drafting provider, then the candidate
    for provider in app.draft_client.providers:
        if provider.endpoint.base_url == base_url and provider.endpoint.model == model:
            provider.api_key = key  # the run's key, which `config.secret` may not see
    if app.desktop_worker is not None:
        await app.desktop_worker.close()
    fleet = StubFleet(app)
    app.desktop_worker = fleet

    llm.REFUSED_EFFORTS.clear()
    if listing:
        await model_lists.remember(store, base_url, key_env, tuple(listing))
    if stale_listing is not None:
        await model_lists.remember_probe(store, base_url, model, tuple(stale_listing))
    elif efforts:
        await model_lists.remember_probe(store, base_url, model, tuple(efforts))

    world = World(case, cast, app, bot, clock, http, home, fleet, chat_id_of(cast, case.chat), gif_http=gif_http)
    with bench_clock(world):
        await _seed(world)
    return world


async def close_world(world: World) -> None:
    app = world.app
    await app.self_work.close()
    if app.desktop_worker is not None:
        await app.desktop_worker.close()
    await app.dispatch.close()
    app.store.close()
    if world.gif_http is not None:
        await world.gif_http.aclose()


def _blocked_search(config, http: httpx.AsyncClient, usage: UsageRecorder) -> SearchRouter:
    """The search route on the blocked host. Production has a search key, so `web_search` is offered; here it has none
    and raises before any request (`routed_search_client` would leave it out, and the tool with it)."""
    return SearchRouter(*(SearchClient(endpoint, None, http, usage=usage) for endpoint in config.providers("search")))


class _Unreachable(httpx.AsyncBaseTransport):
    """Every request fails as an unreachable server would."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("blocked: the bench reaches no outside service", request=request)


# ---- the bench clock ----------------------------------------------------------------------------------------------


@contextmanager
def bench_clock(world: World) -> Iterator[None]:
    """Pin `datetime.now` in `PINNED_CLOCK_MODULES` to the world's clock while the block runs."""
    clock = world.clock

    class Pinned(datetime):
        @classmethod
        def now(cls, tz=None):
            at = clock()
            return at.astimezone(tz) if tz is not None else at.astimezone().replace(tzinfo=None)

    saved = []
    for name in PINNED_CLOCK_MODULES:
        module = importlib.import_module(name)
        saved.append((module, module.datetime))
        module.datetime = Pinned
    try:
        yield
    finally:
        for module, original in saved:
            module.datetime = original


# ---- seeding through the real write paths -------------------------------------------------------------------------


async def _seed(world: World) -> None:
    cast, case, app = world.cast, world.case, world.app
    store = app.store
    for person in (cast.owner, *cast.friends.values()):
        await store.resolve_person(person.id, None, person.name)
    await store.set_chat_auth_status(str(cast.owner.id), "approved")
    for friend in cast.friends.values():
        await store.set_chat_auth_status(str(friend.id), "approved")
    for group in cast.groups.values():
        await store.set_chat_auth_status(str(group.id), "approved", title=group.title)
    if memory_service.layered(app):
        await memory_service.start(app)  # the one-time move from the notes, as `dom run` does at start-up
    lines = window_lines(case)
    next_id = FIRST_MESSAGE_ID
    for index, line in enumerate(lines):
        at = world.clock() - (_ago(line.ago) if line.ago else timedelta(minutes=len(lines) - 1 - index))
        msg = await _record_line(world, line, next_id, at)
        next_id += 1
        if msg is not None:
            world.seeded.append(msg)
            if case.message is not None and index == len(lines) - 1:
                world.newest = msg
    for name, seeder in SEEDERS.items():
        if name in case.seed:
            await seeder(world, case.seed[name])


def window_lines(case: Case) -> list[Line]:
    """The case's window lines, oldest first, then its newest message. `seed.filler = {lines, before, after}` builds a
    long window in code: `before` lines cycled from `lines` ahead of the history and `after` more between it and the
    newest message, so the history sits in the middle."""
    filler = case.seed.get("filler")
    history = list(case.history)
    if filler:
        pool = [Line.model_validate(line) for line in filler["lines"]]
        before, after = filler.get("before", 0), filler.get("after", 0)
        cycled = [pool[n % len(pool)] for n in range(before + after)]
        history = [*cycled[:before], *history, *cycled[before:]]
    return [*history, *([case.message] if case.message else [])]


def _ago(text: str) -> timedelta:
    """`"2h"`, `"1h30m"`, `"3d"` as a timedelta."""
    parts = _AGO.findall(text)
    if not parts or "".join(n + u for n, u in parts) != text.replace(" ", ""):
        raise ValueError(f"ago {text!r} is not like 2h, 30m or 1h30m")
    return sum((timedelta(**{_UNITS[unit]: int(number)}) for number, unit in parts), timedelta())


async def _record_line(world: World, line: Line, msg_id: int, at: datetime) -> IncomingMessage | None:
    """One window line, recorded as Telegram ingress records a person's message (`handlers._record`), or as the
    executor records one Dom sent."""
    cast, app = world.cast, world.app
    chat_id = world.chat_id
    if line.who == "dom":
        await app.store.record_new_message(StoredMessage(
            chat_id=str(chat_id), msg_id=msg_id, is_bot=True, role="assistant",
            visibility_scope=app.store.visibility_for(chat_id), text=line.text, created_at=at.isoformat(),
        ))
        return None
    person = cast.owner if line.who == "owner" else cast.friends[line.who.partition(".")[2]]
    group = next((g for g in cast.groups.values() if g.id == chat_id), None)
    chat = Chat(id=chat_id, type="supergroup" if group else "private", title=group.title if group else None)
    message = Message(message_id=msg_id, date=at, chat=chat, text=line.text,
                      from_user=User(id=person.id, is_bot=False, first_name=person.name))
    msg = handlers.to_incoming(message)
    await handlers._record(app, msg, notify=False)
    return msg


async def _seed_reminders(world: World, value: Any) -> None:
    """`seed.reminder = {text, due}` (or `seed.reminders = [...]`): an active reminder due at the owner's local time
    `due`, written as `Reminders.place` writes one (the store's own insert), even when `due` is the case's own time."""
    app = world.app
    tz = ZoneInfo(app.config.timezone)
    for row in value if isinstance(value, list) else [value]:
        due = datetime.fromisoformat(row["due"]).replace(tzinfo=tz).astimezone(timezone.utc)
        await app.store.create_reminder(
            app.owner_id, row["text"], due.isoformat(), row.get("importance", "normal"), row.get("repeat", ""),
            world.clock().isoformat(), MAX_REMINDERS,
        )


async def _seed_goals(world: World, value: Any) -> None:
    """`seed.goals = [{text, category, target_date, rhythm, public_id, last_checkin}]`: active goals, written by the
    store's own insert. `public_id` replaces the random id the database gave the row, so a scripted reference can name
    it; a live model reads it from the turn's goal block as production shows it. `last_checkin` (the owner's local
    time) is when Dom last checked in on it, as an opener's check-in marks it, so its rhythm can be due."""
    store = world.app.store
    tz = ZoneInfo(world.app.config.timezone)
    for row in value:
        goal = await store.create_goal(
            row["text"], row.get("category", ""), row.get("target_date"), row.get("rhythm", ""),
            world.clock().isoformat(), MAX_GOALS,
        )
        if goal is not None and (public := row.get("public_id")):
            def pin(goal_id=goal["id"], public=public) -> None:
                with store._tx() as conn:
                    conn.execute("UPDATE goals SET public_id = ? WHERE id = ?", (public, goal_id))

            await store._run(pin)
        if goal is not None and (last := row.get("last_checkin")):
            at = datetime.fromisoformat(last).replace(tzinfo=tz).astimezone(timezone.utc)
            await store.mark_goal_checkin(goal["id"], at.isoformat())


async def _seed_journal(world: World, value: Any) -> None:
    """`seed.journal = [{day, text}]`: Dom's own diary entries, written as his journal writes them."""
    for row in value:
        world.app.home.append_journal(date.fromisoformat(row["day"]), row["text"])


async def _seed_model_offer(world: World, value: Any) -> None:
    """`seed.model_offer = {model, state}`: the owner was just offered a switch to `model` on a card, as
    `EscalationTurn.remember` records it, still within its retry window."""
    escalation = world.app.dispatch.escalation
    escalation.last_card = (world.app.owner_id, value["model"], value["state"],
                            escalation.clock() + RETRY_OFFER_SECONDS)


async def _seed_desktop_task(world: World, value: Any) -> None:
    """`seed.desktop_task = {brief, build}`: an active desktop task of the owner's, a build of `build` ({kind, name})
    when given, queued by the store's own insert."""
    app = world.app
    await app.store.enqueue_desktop_task(app.owner_id, value["brief"], build=value.get("build"))


async def _seed_memory_edit(world: World, value: Any) -> None:
    """`seed.memory_edit = {file, op, old, text, reason}`: a note edit waiting for the owner's OK, filed as Dom's
    `propose_memory_edit` files one (on a structured fact when memory is layered), without the card's message."""
    await world.app.proposals.create("memory_edit", "", dict(value), MEMORY_EDIT_SOURCE, notify=False)


async def _seed_workspace(world: World, value: Any) -> None:
    """`seed.workspace = [{path, markdown | form | pages}]`: files in the owner's workspace, made here: a Word document
    from Markdown, a PDF form (`form`: {name: "text", "tick" or the list of its choices}) or a PDF of `pages` pages."""
    tree = workspace.workspace(world.app.home.root)
    for row in value:
        if "markdown" in row:
            data, _ = await workspace.make_document(row["markdown"])
        else:
            data = _pdf(row.get("form", {}), row.get("pages", 1))
        tree.write_bytes(row["path"], data)


def _pdf(form: dict, pages: int) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(300, 400)
    fields = ArrayObject()

    def state() -> Any:
        picture = StreamObject()
        picture.set_data(b"")
        picture.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Form"),
                        NameObject("/BBox"): ArrayObject([NumberObject(n) for n in (0, 0, 10, 10)])})
        return writer._add_object(picture)

    for row, (name, kind) in enumerate(form.items()):
        box = [NumberObject(n) for n in (20, 360 - row * 30, 220, 376 - row * 30)]
        field = DictionaryObject({
            NameObject("/Type"): NameObject("/Annot"), NameObject("/Subtype"): NameObject("/Widget"),
            NameObject("/Rect"): ArrayObject(box), NameObject("/T"): TextStringObject(name),
            NameObject("/DA"): TextStringObject("/Helv 10 Tf 0 g"),
            NameObject("/FT"): NameObject("/Btn" if kind == "tick" else "/Ch" if isinstance(kind, list) else "/Tx"),
        })
        if isinstance(kind, list):
            field[NameObject("/Opt")] = ArrayObject([TextStringObject(choice) for choice in kind])
        if kind == "tick":
            field[NameObject("/AS")] = NameObject("/Off")
            field[NameObject("/AP")] = DictionaryObject({NameObject("/N"): DictionaryObject(
                {NameObject("/Yes"): state(), NameObject("/Off"): state()})})
        fields.append(writer._add_object(field))
    if form:
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        writer.pages[0][NameObject("/Annots")] = fields
        writer.root_object[NameObject("/AcroForm")] = writer._add_object(DictionaryObject({
            NameObject("/Fields"): fields,
            NameObject("/DR"): DictionaryObject({NameObject("/Font"): DictionaryObject(
                {NameObject("/Helv"): writer._add_object(font)})}),
        }))
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


# The `seed` keys the world writes; a driver seeds any other key it reads itself.
SEEDERS = {
    "reminder": _seed_reminders, "reminders": _seed_reminders, "goals": _seed_goals, "journal": _seed_journal,
    "model_offer": _seed_model_offer, "desktop_task": _seed_desktop_task, "memory_edit": _seed_memory_edit,
    "workspace": _seed_workspace,
}
