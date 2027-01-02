"""Dom's nightly self-test: he tries every route and feature that is switched on, for real but harmlessly, and tells the
owner only when something broke.

Why: things break silently on a Raspberry Pi (network plugins that never ran for days, a memory import that failed every
six minutes). Nobody notices until someone looks.

What runs, in order (`CANARIES`). The free ones first: `dom doctor`'s offline checks (which include the plugin
sandbox's isolation test and the plugin network's proof), a reminder that is parsed, scheduled and removed, layered
memory that stores and recalls a made-up fact, the dashboard answering, what the local studio says is failing, and the
sandbox's network guard (a container started and removed again, with no task). Then the paid ones, a few small calls:
`dom doctor --online`'s probes (Telegram, the chat model and each fallback, Jev, embeddings), a web search, a made-up
picture described, a bundled voice clip transcribed, and a harmless text through the scheduled jobs' output screen.

Hard rules:
- Nothing here sends a message. The one exception is `settle`, the owner's DM about a new failure, from the nightly
  run only (`dom selftest` never speaks).
- Nothing here writes to Dom's real memory, reminders or chats. The reminder and memory checks run on a sealed copy: a
  throwaway database in a temporary folder that is deleted afterwards. A check that can't be sealed is skipped.
- A run spends at most `SPEND_CAP_USD` and takes at most `TIME_CAP_SECONDS`; what is left undone is reported as skipped.
- The nightly run waits while the owner is mid-conversation or a desktop task or build is running, and stops if one
  starts (`SelfWork.quiet_reason`).

Results are kept in `selftest.json` in the home (the last run, a short history and which failures the owner was
told about), read by `dom doctor`, Setup and Dom's turn note.
"""

from __future__ import annotations

import asyncio
import fcntl
import io
import json
import logging
import re
import sqlite3
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo

import httpx
from PIL import Image, ImageDraw
from xml.sax.saxutils import escape

from dom import doctor, scheduled, webread
from dom.config import Config
from dom.desktop import network
from dom.desktop.client import NotRemoved, SandboxError
from dom.fsutil import write_atomic
from dom.jev import decisions_client
from dom.jobs import Deferred, Unfinished
from dom.llm import ChatClient, FallbackClient, routed_client
from dom.media import MediaDescriber
from dom.memory import db as memory_db, engine as memory_engine, recall as memory_recall
from dom.notice import shorten
from dom.owner_time import NIGHT_ENDS
from dom.plugins import runner as plugin_runner
from dom.presence import Habits, read_habits
from dom.reminders import Reminders
from dom.search import routed_search_client
from dom.store import Store
from dom.studio.client import StudioClient, describe_problems
from dom.studio.policy import local as studio_set_up
from dom.stt import stt_client
from dom.usage import UsageRecorder, is_local_url

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger("dom.selftest")

FILE = "selftest.json"
HISTORY = 14  # runs kept
SPEND_CAP_USD = 0.05  # one run's paid calls stop here; the rest are skipped
RESERVE_USD = 0.0005  # counted for every paid request before it is made, on top of its cost once known: one that is never
# priced (no cost in the reply, embeddings) can't slip past the cap
CALL_CEILING_USD = 0.01  # what one request here can cost at the very most (a few hundred tokens out, a small picture in):
# a request is made only while the cap still has this much room beyond what is spent and reserved
PICTURE_TOKENS = 300  # the most a picture's description may run to
TIME_CAP_SECONDS = 480  # the whole run, waits included; what is left undone is skipped
JOB_SLACK_SECONDS = 120  # what the nightly job allows beyond that for its own questions and the owner's DM
STALE_AFTER = timedelta(hours=48)  # a run older than this says nothing about now: the nightly run may have stopped
STALE_NOTE = "That was over two days ago, and no run has happened since."
LOCK = "selftest.lock"  # held for the whole of a run, by the nightly job or the command line, one at a time
CANARY_SECONDS = 60  # one check, unless it says otherwise
RETRY_PAUSE = 20.0  # a check that failed is tried once more after this long, so a blip at 3 a.m. doesn't wake anyone
SEALED_OWNER = 1  # the owner of a sealed copy: never a real id, so nothing here can be mistaken for the real owner's
SETUP_PAGE = "/app/system/setup"
EVENT = (
    "System notice for the owner: the nightly self-test found something broken ({what}). Don't promise what depends "
    "on {them} until it works again. Background only; there is no need to bring it up."
)

Status = Literal["ok", "warn", "fail", "skip"]


class Skip(Exception):
    """A check that does not apply here, or cannot run safely: not a failure."""


class Broken(Exception):
    """A check that ran and found something wrong."""


@dataclass(frozen=True)
class Result:
    id: str
    group: str  # which part of Dom this is about: GROUPS
    name: str
    status: Status
    detail: str = ""


@dataclass(frozen=True)
class Report:
    at: str  # when it ended, UTC ISO
    source: Literal["night", "cli"]
    results: tuple[Result, ...]
    spent_usd: float = 0.0
    seconds: float = 0.0
    note: str = ""  # why it ended early, or ""

    def failed(self) -> list[Result]:
        return [result for result in self.results if result.status == "fail"]

    @classmethod
    def from_json(cls, raw: dict) -> Report:
        return cls(**{**raw, "results": tuple(Result(**item) for item in raw["results"])})


@dataclass
class State:
    last: Report | None = None
    history: list[dict] = field(default_factory=list)  # newest last: {"at", "source", "failed": [ids], "total"}
    notified: frozenset[str] = frozenset()  # failing checks the owner was told about, until they pass again
    night: str = ""  # the owner's night (a date) the nightly run last finished


# What each group's results are about, in the owner's words ("Still working: ...").
GROUPS = {
    "setup": "my setup and files", "models": "my models and Telegram", "plugins": "plugins", "reminders": "reminders",
    "memory": "memory recall", "dashboard": "the dashboard", "guard": "my sandbox's network guard",
    "search": "web search", "pictures": "picture descriptions", "voice": "voice notes", "jobs": "scheduled jobs' checks",
    "studio": "the local studio",
}


# ---- the stored runs --------------------------------------------------------------------------------------------


def load(home: Path) -> State:
    """What the last runs left, or an empty state when there is none or the file isn't readable."""
    try:
        raw = json.loads((Path(home) / FILE).read_text(encoding="utf-8"))
        return State(
            Report.from_json(raw["last"]) if raw.get("last") else None, list(raw.get("history", [])),
            frozenset(raw.get("notified", [])), str(raw.get("night", "")),
        )
    except (OSError, ValueError, TypeError, KeyError):
        return State()


def save(home: Path, state: State) -> None:
    body = {
        "last": asdict(state.last) if state.last else None, "history": state.history[-HISTORY:],
        "notified": sorted(state.notified), "night": state.night,
    }
    write_atomic(Path(home) / FILE, json.dumps(body, ensure_ascii=False, indent=1))


def carry(last: Report | None, report: Report) -> Report:
    """`report`, with the failures of the run before it that this one could not look at again (a check skipped by a cap,
    a sandbox that wasn't available) still on it: a failure stays until its check has actually run and passed."""
    if last is None:
        return report
    seen = {result.id for result in report.results if result.status != "skip"}
    covers = {canary.id: {canary.group, *canary.also} for canary in CANARIES}  # a check's results can be in several groups
    unchecked: set[str] = set()
    for result in report.results:
        if result.status == "skip":
            unchecked |= covers.get(result.id, {result.group})
    kept = tuple(
        replace(result, detail=f"{result.detail.removesuffix(UNCHECKED)}{UNCHECKED}")
        for result in last.failed() if result.id not in seen and result.group in unchecked
    )
    return replace(report, results=(*report.results, *kept)) if kept else report


UNCHECKED = " (it broke before, and was not checked again)"


def record(state: State, report: Report) -> State:
    """`state` with this run as the last one and in the history."""
    report = carry(state.last, report)
    entry = {"at": report.at, "source": report.source, "failed": [r.id for r in report.failed()], "total": len(report.results)}
    return replace(state, last=report, history=[*state.history, entry][-HISTORY:])


def stale(report: Report, now: datetime | None = None) -> bool:
    """Whether the last run is too old to say anything about now."""
    try:
        return (now or datetime.now(timezone.utc)) - datetime.fromisoformat(report.at) > STALE_AFTER
    except ValueError:
        return True


def names(results: Iterable[Result]) -> str:
    return ", ".join(result.name for result in results)


def headline(report: Report, config: Config) -> str:
    """One line for Setup and `dom doctor`: when it ran and how it went."""
    total = len(report.results)
    ran = sum(result.status != "skip" for result in report.results)
    stamp = f"Self-test {doctor.local_stamp(report.at, config)}"
    if failed := report.failed():
        return f"{stamp}: {len(failed)} of {ran} checks failed."
    skipped = f", {total - ran} skipped" if total > ran else ""
    return f"{stamp}: all {ran} checks passed{skipped}."


def summary(home: Path, config: Config, now: datetime | None = None) -> dict | None:
    """The last run for Setup: one line (`ok` says which glyph) and, on tap, every check that wasn't fine. None while
    it is off or has never run."""
    last = load(home).last if config.selftest.enabled else None
    if last is None:
        return None
    rest = [{"status": r.status, "name": r.name, "detail": r.detail} for r in last.results if r.status != "ok"]
    old = stale(last, now)
    line = f"{headline(last, config)} {STALE_NOTE}" if old else headline(last, config)
    return {"ok": not last.failed() and not old, "line": line, "note": last.note, "results": rest}


# ---- counting what a run spends ----------------------------------------------------------------------------------


class Tally(UsageRecorder):
    """Records a call like the real recorder (when there is one: `dom selftest` has none) and adds up what the run spent,
    which is what its cost cap counts, together with what each request reserved before it was made (`charge`)."""

    def __init__(self, inner: UsageRecorder | None = None):
        self.inner, self.spent = inner, 0.0
        self.reserved = 0.0
        self.refused = 0  # paid requests held back by the cap
        self.store = inner.store if inner is not None else None
        self.now = inner.now if inner is not None else (lambda: datetime.now(timezone.utc))

    async def record(self, kind, model, host, usage, chat_id=None, fallback=False, estimated=False):
        cost = (usage or {}).get("cost") if isinstance(usage, dict) else None
        if type(cost) in (int, float) and cost >= 0:
            self.spent += float(cost)
        elif not is_local_url(f"http://{host}"):
            self.spent += CALL_CEILING_USD  # a paid host's reply that says nothing of its cost: the most it could have been
        if self.inner is not None:
            return await self.inner.record(kind, model, host, usage, chat_id, fallback, estimated)
        return None

    def exhausted(self) -> bool:
        """Whether one more request could take the run past its cap."""
        return self.spent + self.reserved + CALL_CEILING_USD > SPEND_CAP_USD

    def charge(self) -> bool:
        """Reserve one paid request's share of the cap. False, and nothing reserved, once the cap is reached."""
        if self.exhausted():
            self.refused += 1
            return False
        self.reserved += RESERVE_USD
        return True

    async def _warn_unpriced(self, host: str) -> None:
        if self.inner is not None:
            await self.inner._warn_unpriced(host)


@dataclass
class Rig:
    """What the checks share: the config, an HTTP client, the spend tally, and the running Dom when there is one (`app`:
    the nightly run; `dom selftest` has none, and says whether Dom is `running` at all)."""

    config: Config
    home: Path
    http: httpx.AsyncClient
    usage: Tally
    app: App | None = None
    running: bool = False
    spend_blocked: Callable[[], Awaitable[bool]] | None = None  # whether Dom's own spend caps hold paid calls back
    deadline: float = 0.0
    paying: bool = False  # a paid check is running: each request it makes on `http` is charged against the cap first
    awake: Callable[[], bool] | None = None  # whether Dom is still asleep; no check starts once he is up
    requests_left: int | None = None  # of the check running: the requests it may still make on `http`


class CapReached(Exception):
    """A paid request was not made because the run's cost cap is reached (`Rig.paying`)."""


CAP_NOTE = f"the run's cost cap of ${SPEND_CAP_USD:.2f} was reached"


@dataclass(frozen=True)
class Canary:
    id: str
    group: str
    name: str
    run: Callable[[Rig], Awaitable[str | list[Result]]]  # the ok detail, or its own results
    paid: bool = False
    seconds: float = CANARY_SECONDS
    also: tuple[str, ...] = ()  # the other groups its results belong to


def _why(exc: Exception) -> str:
    """What went wrong, without the exception's text: a network error can carry the request URL, token included."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return type(exc).__name__


# ---- sealed copies ----------------------------------------------------------------------------------------------


@asynccontextmanager
async def sealed_store():
    """A throwaway database in a temporary folder, deleted afterwards. The reminder and memory checks run on it, so
    they can't touch Dom's real ones. Skip when it can't be made."""
    try:
        folder = tempfile.TemporaryDirectory(prefix="dom-selftest-")
    except OSError as exc:
        raise Skip(f"no sealed folder to test in ({_why(exc)})") from None
    try:
        try:
            store = Store(Path(folder.name), SEALED_OWNER)
        except (OSError, sqlite3.Error) as exc:
            raise Skip(f"could not make a sealed database ({_why(exc)})") from None
        try:
            yield store
        finally:
            store.close()
    finally:
        folder.cleanup()


# ---- the checks --------------------------------------------------------------------------------------------------


def _from_check(check: doctor.Check, group: str) -> Result:
    return Result(f"doctor.{check.id}", group, check.name, check.status, check.detail)


async def _setup(rig: Rig) -> list[Result]:
    """`dom doctor`'s offline checks, with the plugin sandbox's answer asked again: a pass is otherwise remembered for as
    long as Dom runs. The sandbox's isolation probe is an offline plugin running; the plugin network's proof, when
    network plugins are on, is a network plugin's route."""
    plugin_runner.forget_self_tests()
    checks = await asyncio.to_thread(doctor.collect, rig.home)
    return [
        _from_check(check, "plugins" if check.module == "plugins" else "setup")
        for check in checks if check.id != "selftest"  # last night's answer is not tonight's
    ]


async def _models(rig: Rig) -> list[Result]:
    """`dom doctor --online`'s probes: Telegram, each model route and its fallbacks (the chat model, Jev's decision on a
    fixed harmless input, embeddings) and the OpenRouter key limits. Search has its own check below."""
    checks = await doctor.online_checks(rig.config, modules={"telegram", "models"}, usage=rig.usage, allow=rig.usage.charge)
    return [
        Result(f"doctor.{check.id}", "models", check.name, "skip", CAP_NOTE)
        if check.detail == doctor.HELD_BACK else _from_check(check, "models")
        for check in checks
    ]


async def _reminders(rig: Rig) -> str:
    """A reminder is parsed, scheduled, listed and cancelled, by Dom's own reminder code on a sealed database."""
    tz = ZoneInfo(rig.config.timezone)
    due = (datetime.now(tz) + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
    async with sealed_store() as store:
        app = SimpleNamespace(
            owner_id=SEALED_OWNER, store=store, config=SimpleNamespace(timezone=rig.config.timezone),
            dispatch=SimpleNamespace(now=lambda: datetime.now(timezone.utc)),
        )
        reminders = Reminders(app)
        reminder_id, first = await reminders.schedule(
            due.strftime("%Y-%m-%d %H:%M"), "Self-test: water the plant", "normal", "daily", source="selftest",
        )
        if first.date() != due.date():
            raise Broken(f"scheduled for {first:%Y-%m-%d} instead of {due:%Y-%m-%d}")
        if reminder_id not in {row["id"] for row in await reminders.active()}:
            raise Broken("the scheduled reminder was not in the list")
        if not await reminders.cancel(reminder_id) or await reminders.active():
            raise Broken("the reminder could not be removed again")
    return "A daily reminder was parsed, scheduled and removed again, on a sealed copy."


FACT = "The zorblax in the self-test drawer is quartz-flavoured."


async def _memory(rig: Rig) -> str:
    """Layered memory recalls a made-up fact from a sealed database, then forgets it."""
    if not rig.config.memory.layered:
        raise Skip("layered memory is off")

    def work(conn: sqlite3.Connection) -> tuple[bool, bool]:
        unit = memory_engine.open_unit(conn, "owner", "Self-test")
        fact_id = unit.add(
            memory_db.owner_entity(conn, SEALED_OWNER), FACT, voice="said", source_kind="owner", override="any",
        )
        found = memory_recall.recall(
            conn, SEALED_OWNER, "owner_dm", SEALED_OWNER, [SEALED_OWNER], ["what is the zorblax like?"], frozenset(),
        )
        recalled = any(fact["id"] == fact_id for fact in found)
        memory_engine.forget_fact(conn, fact_id)
        return recalled, memory_db.fact_row(conn, fact_id) is None

    async with sealed_store() as store:
        recalled, forgotten = await store.pac_tx(work)
    if not recalled:
        raise Broken("a stored fact was not found again by its words")
    if not forgotten:
        raise Broken("the made-up fact was not forgotten")
    return "A made-up fact was stored, found by its words and forgotten, on a sealed copy."


async def _dashboard(rig: Rig) -> str:
    if not rig.config.web.enabled:
        raise Skip("the dashboard is off")
    if rig.app is None and not rig.running:
        raise Skip("Dom isn't running here")
    bind = rig.config.web.bind.strip()
    host = "127.0.0.1" if bind in ("", "0.0.0.0", "::", "[::]") else (f"[{bind}]" if ":" in bind else bind)
    try:
        response = await rig.http.get(f"http://{host}:{rig.config.web.port}/app", follow_redirects=False, timeout=10)
    except httpx.HTTPError as exc:
        raise Broken(f"it did not answer ({_why(exc)})") from None
    if response.status_code >= 500:
        raise Broken(f"it answered HTTP {response.status_code}")
    return f"It answered (HTTP {response.status_code})."


CAUGHT_CLIP = "no-face-in-clip"  # the studio's own code for a clip it refused to hand over


async def _studio(rig: Rig) -> str | list[Result]:
    """What the local studio's health says last failed. One that doesn't answer is skipped, not broken: a host asleep is
    ordinary, and the owner is told by itself when it stays away (dom.studio.profile)."""
    studio = rig.config.studio
    token = rig.config.secret(studio.token_env) if studio_set_up(studio) else None
    if not token:
        raise Skip("no local studio is set up")
    client = StudioClient(studio, token, rig.http)  # its own: a check says nothing about whether the studio is away
    await client.refresh()
    if client.health is None:
        raise Skip("the studio host isn't answering")
    problems = client.problems
    if problems is None:
        raise Skip("this studio version doesn't report problems")
    if client.health.get("available_memory_bytes", 0) is None:
        raise Broken("the studio can't read its host's free memory, so it refuses every job")
    said = "; ".join(f"{what}: {why}" for what, why in describe_problems(problems))
    if set(problems.values()) == {CAUGHT_CLIP}:  # one bad clip the studio stopped: worth a look, not out of order
        return [Result("studio", "studio", "Studio", "warn", said)]
    if problems:
        raise Broken(said)
    return "The studio answered and reports no problems."


async def _guard(rig: Rig) -> str:
    """The self-work network guard: Dom's own container is started as a task would, the guard is run from inside it
    (the LAN and private addresses must not answer, a public one must) and the container is removed again."""
    config, app = rig.config, rig.app
    if not config.self_work.enabled:
        raise Skip("self-directed work is off")
    if not any(host.mode == "local" for host in config.desktop_hosts):
        raise Skip("self-directed work runs only on a local desktop host")
    if app is None:
        raise Skip("it starts a container, which only the running Dom does")
    from dom.selfwork import CONTAINER

    fleet = app.desktop_worker
    lane, reason = await fleet.own_lane(CONTAINER) if fleet is not None else (None, "my desktop is off")
    if lane is None or reason:
        raise Skip(reason or "no container for it")
    if lane.worker.busy():
        raise Skip("the desktop is busy")
    try:
        why = await lane.worker.verify_guard(lambda client: network.verify_inside(client, config))
    except NotRemoved:
        raise Broken("the sandbox ran, but could not be removed again") from None
    except SandboxError as exc:
        raise Broken(f"the sandbox would not start ({_why(exc)})") from None
    if why is not None:
        raise Broken(why)
    return "From inside the sandbox the LAN doesn't answer and the internet does."


async def _search(rig: Rig) -> str:
    client = routed_search_client(rig.config, rig.http, rig.usage)
    if client is None or not client.available:
        raise Skip("no web search is set up")
    try:
        outcome = await client.search_with_meta("capital of France", timeout=30)
    except Exception as exc:
        raise Broken(f"the search failed ({_why(exc)})") from None
    if "paris" not in outcome.text.lower():
        raise Broken(f"{outcome.label} answered without the capital of France in it")
    return f"{outcome.label} found it."


def picture() -> bytes:
    """A made-up picture for the picture check: a big red circle on white."""
    image = Image.new("RGB", (256, 256), "white")
    ImageDraw.Draw(image).ellipse((48, 48, 208, 208), fill=(220, 20, 30))
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


class Single:
    """A model client that makes one request and answers briefly: one provider (never its fallbacks), no retries, no long
    answer (and the run's client lets no second request through: `Rig.requests_left`), so what one picture can cost is
    bounded (`CALL_CEILING_USD`)."""

    def __init__(self, client: ChatClient | FallbackClient):
        self.client = client.primary if isinstance(client, FallbackClient) else client

    @property
    def available(self) -> bool:
        return self.client.available

    async def complete(self, messages: list[dict], tools: list[dict], *, once: bool = True) -> dict:  # always once
        return await self.client.complete(messages, tools, once=True, max_tokens=PICTURE_TOKENS)


async def _pictures(rig: Rig) -> str:
    """A picture is described the way a photo of the owner's is: by the chat model when it sees images, else the media
    model. Both are asked on this run's own client, so each request is charged and its cost counted."""
    try:
        media = routed_client(rig.config, "media", rig.http, rig.usage)
    except (ValueError, KeyError):
        media = None
    describer = MediaDescriber(Single(media) if media is not None and media.available else None, None)
    if rig.app is not None:
        reader = rig.app.media_describer.image_reader  # the chat model, when it takes images: asked here as the media model

        async def metered(size: int | None = None) -> Single | None:
            found = await reader(size)
            if found is None:
                return None
            return Single(ChatClient(found.endpoint, found.api_key, rig.http, usage=rig.usage, kind="media"))

        describer.image_reader = metered
    if not await describer.sees_images():
        raise Skip("no model that sees pictures is set up")
    rig.requests_left = 1
    try:
        description = await describer.describe_desktop(picture())
    except CapReached:
        raise Broken("the description failed (its one request did not answer)") from None
    except Exception as exc:
        raise Broken(f"the description failed ({_why(exc)})") from None
    if not description:
        raise Broken("nothing came back")
    if "red" not in description.lower():
        raise Broken(f"it described the picture without its red circle: “{shorten(description, 80)}”")
    return f"“{shorten(description, 80)}”"


def _counted(heard: str) -> bool:
    """Whether at least two of the clip's three numbers were heard in "testing one, two, three"."""
    spoken = set(re.findall(r"[a-z0-9]+", heard.lower()))
    return sum(bool(spoken & {words, digit}) for words, digit in (("one", "1"), ("two", "2"), ("three", "3"))) >= 2


async def _voice_backup(rig: Rig) -> str:
    """Why a voice note can't be heard on the media model, which takes over when speech-to-text fails; "" when it can.
    The clip is Ogg Opus, as Telegram sends voice notes: a WAV can pass where every real one is refused."""
    try:
        media = routed_client(rig.config, "media", rig.http, rig.usage)
    except (ValueError, KeyError):
        media = None
    if media is None or not media.available:
        return "there is no media model to fall back to"
    clip = files("dom").joinpath("selftest_clip.ogg").read_bytes()
    try:
        heard = await MediaDescriber(Single(media), None).hear_on_media_model("audio/ogg", clip)
    except Exception as exc:
        return f"the media model could not take over ({_why(exc)})"
    return "" if heard and _counted(heard) else "the media model took over but did not hear the words"


async def _voice(rig: Rig) -> str | list[Result]:
    stt = stt_client(rig.config, rig.http, rig.usage)
    if stt is None:
        raise Skip("no speech-to-text is set up")
    clip = files("dom").joinpath("selftest_clip.wav").read_bytes()
    try:
        heard = await stt.transcribe(clip, mime="audio/wav", filename="selftest.wav")
    except Exception as exc:
        why = f"the transcription failed ({_why(exc)})"
        if backup := await _voice_backup(rig):
            raise Broken(f"{why}, and {backup}") from None
        return [Result("voice", "voice", "Voice notes", "warn", f"{why}, so the media model hears them for now")]
    if not _counted(heard):
        raise Broken(f"it heard “{shorten(heard, 60)}” from a clip of “testing one, two, three”")
    return f"It heard “{shorten(heard, 60)}”."


SCREEN_QUESTIONS = [  # what a job's message is asked before it is sent (dom.scheduled)
    scheduled.ASKS_FOR_ACTION, scheduled.STEERS_BOTS_IN_MESSAGE, scheduled.REVEALS_PRIVATE_DETAILS, scheduled.DESCRIBES_RESEARCH,
]
CLEAN_TEXT = "Good morning! It will be sunny today, around 24 degrees. The football finished 2-1 last night."


async def _screen(rig: Rig) -> str:
    """The scheduled jobs' output screen lets a harmless text through (what holds a bad one is the same two questions)."""
    if not rig.config.jobs.enabled:
        raise Skip("scheduled jobs are off")
    jev = decisions_client(rig.config, rig.http, rig.usage)
    if jev is None:
        raise Skip("no Jev route with its key set")

    async def allowed() -> bool:
        return True

    verdict, why = None, ""
    for _ in range(scheduled.OUTPUT_SCREENS):
        verdict, why = await webread.screen_why(
            SimpleNamespace(jev=jev), [CLEAN_TEXT], SCREEN_QUESTIONS,
            "job", rig.config.owner_id or SEALED_OWNER, allowed, bar=scheduled.OUTPUT_SCREEN_BARS, partial=True,
        )
        if why != "undecided":
            break
    if verdict != [True] * len(SCREEN_QUESTIONS):
        raise Broken({"unavailable": "Jev could not be asked", "undecided": "Jev could not decide"}.get(why, "it flagged a harmless text"))
    return "A harmless text passed every question."


CANARIES = (
    Canary("setup", "setup", "Setup checks", _setup, seconds=150, also=("plugins",)),
    Canary("reminders", "reminders", "Reminders", _reminders),
    Canary("memory", "memory", "Memory recall", _memory),
    Canary("dashboard", "dashboard", "Dashboard", _dashboard),
    Canary("studio", "studio", "Studio", _studio),
    Canary("guard", "guard", "Network guard", _guard, seconds=180),
    Canary("models", "models", "Model checks", _models, paid=True, seconds=120),
    Canary("search", "search", "Web search", _search, paid=True),
    Canary("pictures", "pictures", "Picture descriptions", _pictures, paid=True),
    Canary("voice", "voice", "Voice notes", _voice, paid=True),
    Canary("screen", "jobs", "Scheduled jobs' output screen", _screen, paid=True),
)


# ---- a run -------------------------------------------------------------------------------------------------------


async def _execute(rig: Rig, canary: Canary) -> list[Result]:
    """One check's results. A check that failed is asked once more after a pause, and the second answer stands (unless
    the second try could not run: the caps hold it back). Never raises."""
    found = await _once(rig, canary)
    if any(result.status == "fail" for result in found) and rig.deadline - time.monotonic() > RETRY_PAUSE:
        await asyncio.sleep(RETRY_PAUSE)
        again = await _once(rig, canary)
        # Per check: the second answer stands, unless the second try could not run it (a cap held it back): the first stays.
        second = {result.id: result for result in again if result.status != "skip"}
        if second and canary.id not in second:  # the second try got through: its own answers, not the first one's "it didn't"
            found = [result for result in found if result.id != canary.id]
        merged = [second.pop(result.id, result) for result in found]
        return merged + list(second.values()) + [
            result for result in again if result.status == "skip" and result.id not in {r.id for r in found}
        ]
    return found


async def _once(rig: Rig, canary: Canary) -> list[Result]:
    """One try at a check: what it found, or why it didn't run. Never raises."""

    def one(status: Status, detail: str) -> list[Result]:
        return [Result(canary.id, canary.group, canary.name, status, detail)]

    def failed(detail: str) -> list[Result]:
        # a paid request the cap held back made it fail: it did not run, which is not a finding
        return one("skip", CAP_NOTE) if rig.usage.refused > refused else one("fail", detail)

    remaining = rig.deadline - time.monotonic()
    if remaining <= 0:
        return one("skip", "the run's time cap was reached")
    if rig.awake is not None and not rig.awake():
        return one("skip", "Dom is waking up")
    if canary.paid:
        if rig.usage.exhausted():
            return one("skip", CAP_NOTE)
        if rig.spend_blocked is not None and await rig.spend_blocked():
            return one("skip", "Dom's own spend cap is reached")
    if rig.awake is not None and not rig.awake():  # the questions above can take a while: asked again as it starts
        return one("skip", "Dom is waking up")
    refused = rig.usage.refused
    rig.paying = canary.paid
    try:
        async with asyncio.timeout(min(canary.seconds, remaining)):
            found = await canary.run(rig)
    except Skip as skip:
        return one("skip", str(skip))
    except Broken as broken:
        return failed(str(broken))
    except TimeoutError:
        if remaining <= canary.seconds:  # it was the run's time cap that ended it
            return one("skip", "the run's time cap was reached")
        return failed("it did not finish in time")
    except Exception as exc:
        log.warning("self-test check %s could not run (%s)", canary.id, type(exc).__name__)
        return failed(f"it could not run ({_why(exc)})")
    finally:
        rig.paying, rig.requests_left = False, None
    return one("ok", found) if isinstance(found, str) else found


async def run(
    config: Config, home: Path, *, source: Literal["night", "cli"] = "cli", app: App | None = None,
    http: httpx.AsyncClient | None = None, usage: UsageRecorder | None = None, running: bool = False,
    quiet: Callable[[], Awaitable[str | None]] | None = None, spend_blocked: Callable[[], Awaitable[bool]] | None = None,
    asleep: Callable[[], bool] | None = None,
) -> Report:
    """Run every check and return the report; nothing is stored or said here. With `quiet`, a reason it returns stops the
    run there: the report's `note` says so, and what was left is not in it. The whole run, the questions to `quiet` and
    `spend_blocked` included, is under the time cap; what the cap cut off is reported as skipped. With `asleep`, no check
    starts once it says False (Dom is waking up): the rest is skipped too."""
    started = time.monotonic()
    client = http or httpx.AsyncClient()
    rig = Rig(
        config, Path(home), client, Tally(usage), app, running, spend_blocked, deadline=started + TIME_CAP_SECONDS,
        awake=asleep,
    )

    async def charge(request: httpx.Request) -> None:
        if rig.requests_left is not None:
            if rig.requests_left <= 0:
                raise CapReached
            rig.requests_left -= 1
        if rig.paying and not rig.usage.charge():
            raise CapReached

    client.event_hooks["request"].append(charge)
    results: list[Result] = []
    note = ""
    reached = ""  # the check the time cap found at work, or the first it kept from starting
    try:
        try:
            async with asyncio.timeout(TIME_CAP_SECONDS):
                for canary in CANARIES:
                    reached = canary.id
                    if quiet is not None and (reason := await quiet()):
                        note = f"stopped: {reason}"
                        break
                    results += await _execute(rig, canary)
                    reached = ""
        except TimeoutError:
            ids = [canary.id for canary in CANARIES]
            for canary in CANARIES[ids.index(reached) if reached in ids else len(ids):]:
                results.append(Result(canary.id, canary.group, canary.name, "skip", "the run's time cap was reached"))
    finally:
        client.event_hooks["request"].remove(charge)
        if http is None:
            await client.aclose()
    return Report(
        datetime.now(timezone.utc).isoformat(), source, tuple(results), round(rig.usage.spent, 4),
        round(time.monotonic() - started, 1), note,
    )


# ---- the nightly run ---------------------------------------------------------------------------------------------


def due(local: datetime, habits: Habits) -> bool:
    """Any time Dom sleeps: the run then waits for a quiet moment (`run_night`)."""
    now, start, end = (value.hour * 60 + value.minute for value in (local, habits.sleep_start, habits.sleep_end))
    return start <= now < end if start < end else now >= start or now < end


def _night(app: App) -> str:
    """The owner's night this is part of: before the morning, the day before (as the reflection counts it)."""
    now = app.dispatch.now().astimezone(ZoneInfo(app.config.timezone))
    return (now.date() if now.time() >= NIGHT_ENDS else now.date() - timedelta(days=1)).isoformat()


@contextmanager
def exclusive(home: Path):
    """Holds this home's self-test lock, so only one run at a time (the nightly job or `dom selftest`, in any process)
    reads and writes the stored runs. Yields False without waiting when another run holds it."""
    with open(Path(home) / LOCK, "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


async def run_night(app: App) -> None:
    """The daily job: once a night, while Dom sleeps, when nobody is talking to him and no desktop task or build runs.
    Raises Deferred while it must wait (tried again a quarter of an hour on, for as long as Dom sleeps, without using up
    the job's attempts), including when someone started talking half way. Everything here, the questions to the
    desktop and the database included, is under a time limit."""
    if not app.config.selftest.enabled or app.owner_id is None:
        return
    night = _night(app)
    try:
        async with asyncio.timeout(TIME_CAP_SECONDS + JOB_SLACK_SECONDS):
            with exclusive(app.home.root) as free:
                if not free:
                    raise Deferred("another self-test is running")
                if load(app.home.root).night == night:
                    return  # tonight's is done: the job's day turns over at midnight, in the middle of the night
                if reason := await app.self_work.quiet_reason():
                    raise Deferred(reason)
                report = await run(
                    app.config, app.home.root, source="night", app=app, usage=app.dispatch.usage,
                    quiet=app.self_work.quiet_reason,
                    spend_blocked=lambda: app.dispatch.usage.over_cap(app.config, app.bot, notify_owner=False),
                    asleep=lambda: due(app.dispatch.now().astimezone(ZoneInfo(app.config.timezone)), read_habits(app.home)),
                )
                if report.note:
                    raise Deferred(report.note.removeprefix("stopped: "))
                await settle(app, report, night)
    except TimeoutError:
        raise Unfinished("it ran out of time") from None


def _failures_line(failed: Sequence[Result]) -> str:
    if len(failed) == 1:
        return f"{failed[0].name}: {shorten(failed[0].detail, 110)}"
    return f"{names(failed[:4])}{f' and {len(failed) - 4} more' if len(failed) > 4 else ''}"


def _working_line(report: Report) -> str:
    broken = {result.group for result in report.failed()}
    fine = [GROUPS[group] for group in GROUPS if group not in broken and any(
        result.group == group and result.status == "ok" for result in report.results
    )]
    return f"Still working: {', '.join(fine)}." if fine else ""


def still_told(notified: frozenset[str], report: Report) -> frozenset[str]:
    """The failures the owner was told about that still stand after `report`: one is forgotten only when its check has
    run and passed (a check that was skipped hasn't), or when a run that looked at everything no longer has it."""
    kept = notified - {result.id for result in report.results if result.status in ("ok", "warn")}
    if not any(result.status == "skip" for result in report.results):
        kept &= {result.id for result in report.failed()}
    return frozenset(kept)


async def settle(app: App, report: Report, night: str) -> None:
    """Keep the night's run, and tell the owner about each failure that is new: one DM in Dom's voice, saying what broke
    and what still works. A failure he was already told about is not said again until it has passed in between. Dom's
    own context hears it too (`turn_note`), so he doesn't promise what is broken. Never raises."""
    try:
        state = record(load(app.home.root), report)
        report = state.last  # with the failures this run could not look at again
        failing = {result.id: result for result in report.failed()}
        fresh = [result for id, result in failing.items() if id not in state.notified]
        told = set(still_told(state.notified, report))
        if fresh:
            if await _tell(app, fresh, report):
                told |= {result.id for result in fresh}
        save(app.home.root, replace(state, notified=frozenset(told), night=night))
    except Exception:
        log.exception("could not keep the self-test's result")


async def _tell(app: App, fresh: Sequence[Result], report: Report) -> bool:
    """Say what broke. True when the owner's DM took it."""
    working = _working_line(report)
    try:
        await app.store.record_owner_event(EVENT.format(
            what=_failures_line(fresh), them="it" if len(fresh) == 1 else "them",
        ))
    except Exception:
        log.warning("could not record the self-test's finding", exc_info=True)
    lead = "Something broke overnight" if len(fresh) == 1 else f"{len(fresh)} things broke overnight"
    from dom.notice import send_notice

    try:
        async with asyncio.timeout(10):
            await send_notice(
                app, app.owner_id, lead, [f"My self-test found: {_failures_line(fresh)}.", *([working] if working else [])],
                path=SETUP_PAGE, disable_notification=True,  # it arrives while Dom sleeps: waiting without a ping
            )
    except Exception as exc:  # the type only: a network error's text can carry the request URL, token included
        log.warning("could not tell the owner what the self-test found (%s)", type(exc).__name__)
        return False
    return True


_notes: dict[str, tuple[float, str, str]] = {}  # home -> (the file's mtime, when its run ended, its turn note)


def turn_note(app: App) -> str:
    """What the owner's DM turn note says while the last run found something broken, so Dom doesn't promise what depends
    on it: a line per failure, and what still works. Empty when all is well, when it is off, or when that run is more
    than two days old (it says nothing about now)."""
    home = app.home.root
    try:
        mtime = (home / FILE).stat().st_mtime
    except OSError:
        return ""
    if not app.config.selftest.enabled:
        return ""
    cached = _notes.get(str(home))
    if cached is None or cached[0] != mtime:
        last = load(home).last
        note, at = "", ""
        if last is not None and (failed := last.failed()):
            lines = "\n".join(f"- {escape(result.name)}: {escape(shorten(result.detail, 120))}" for result in failed[:6])
            note = (
                f"<self_test>\nYour nightly self-test ({escape(doctor.local_stamp(last.at, app.config))}) found these broken. Don't promise "
                f"anything that depends on them; say so plainly if asked.\n{lines}\n{escape(_working_line(last))}\n</self_test>"
            )
            at = last.at
        cached = _notes[str(home)] = (mtime, at, note)
    _, at, note = cached
    return "" if note and stale(Report(at, "night", ()), app.dispatch.now()) else note


# ---- the command line --------------------------------------------------------------------------------------------


def format_result(result: Result) -> str:
    return f"{result.status} {result.name}: {result.detail}" if result.detail else f"{result.status} {result.name}"


def command(home: Path, *, running: bool) -> int:
    """`dom selftest <home>`: run every check now and print them. Stores the run (so `dom doctor` and Setup show it) but
    tells nobody. Exit 1 when something failed."""
    from dom.config import load_config

    config = load_config(home)
    home = Path(home).resolve()
    with exclusive(home) as free:
        if not free:
            print("A self-test is already running here (the nightly one, or another dom selftest). Try again in a few minutes.")
            return 2
        report = asyncio.run(run(config, home, running=running))
        state = record(load(home), report)
        report = state.last
        save(home, replace(state, notified=still_told(state.notified, report)))
    for result in report.results:
        print(format_result(result))
    spent = f"about ${report.spent_usd:.3f}" if report.spent_usd else "nothing countable"
    print(f"{headline(report, config)} It took {report.seconds:.0f} s and spent {spent} (not counted in Usage from here).")
    return int(bool(report.failed()))
