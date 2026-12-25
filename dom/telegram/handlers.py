"""aiogram router: record messages, gate by approval, run turns, handle owner approvals."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from random import Random
from typing import Any, Awaitable, Callable, Collection
from zoneinfo import ZoneInfo

import httpx
from aiogram import Router
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import (
    CallbackQuery, ChatMemberUpdated, InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyParameters,
)
from dom.notice import send_notice

from dom.active_context.service import ActiveContext
from dom.claim import try_claim
from dom.config import MODEL_ROLES, Config, load_config
from dom.deletion import STALE_MESSAGE, hash_matches, stamp_matches, stamp_token
from dom.public_id import OUT_OF_DATE
from dom.dispatch import Dispatcher
from dom.tracer import TraceWriter, instance_secrets
from dom import release, secret_guard, workspace
from dom.desktop import files as desktop_files
from dom.desktop.fleet import DesktopFleet
from dom.desktop.permissions import DesktopPermissions, Refusal
from dom.booking import Booking
from dom.google import GoogleIntegration
from dom.secrets import SecretRequests, SecretStore
from dom.embedding import EmbeddingRouter, routed_embedding_client
from dom.t3.tools import Bridge
from dom.home import Home
from dom.jev import JevClient, decisions_client
from dom.knowledge import KnowledgeIndex
from dom.chat_titles import ChatTitles
from dom.place_photos import PlacePhotos
from dom import preferred_name
from dom.preferred_name import NameCards
from dom.world import World
from dom.llm import ChatClient, FallbackClient, routed_client
from dom.media import MediaDescriber
from dom.stt import SttClient
from dom.video_links import VideoLinks
from dom.media_files import MediaFiles
from dom.memory_doctor import CALLBACK as DOCTOR_CALLBACK, MemoryDoctor
from dom.memory import service as memory_service
from dom.memory_import import MemoryImport
from dom.models import IncomingMessage, StoredMessage
from dom.notice import shorten
from dom.presence import Presence
from dom.previews import Previews
from dom.proposals import CLOSED_PREFIX, SETTLED_LABELS as _PROPOSAL_LABELS, Proposals
from dom.plugins.registry import PluginRegistry
from dom.plugins import surfaces
from dom.plugins.container_runner import choose as choose_runner
from dom.plugins.runner import PluginRunner
from dom.gifs import GifSearch
from dom.assistant import Assistant
from dom.scheduled import ScheduledJobs
from dom.goals import Goals
from dom.noticings import Noticings
from dom.studio.client import StudioClient
from dom.studio.cloud import CloudStudio
from dom.studio.events import EventDays
from dom.studio.policy import StudioQuota
from dom.started import CALLBACK as STARTED_CALLBACK, VERDICTS as STARTED_VERDICTS, Started
from dom.stickers import Stickers
from dom.store import Store
from dom.search import SearchClient, SearchRouter, routed_search_client
from dom.guest_desktop import REVOKE_CALLBACK, GuestDesktop
from dom.selfwork import SelfWork
from dom.telegram import gate, owner, side
from dom.telegram.convert import to_incoming
from dom.telegram.executor import command_reply_recording, edit_text, insert_command_reply, retry_telegram, send_text

CHAT_TYPES = ("private", "group", "supergroup")

log = logging.getLogger("dom.handlers")


@dataclass
class App:
    config: Config
    home: Home
    store: Store
    client: ChatClient | FallbackClient
    bot: Any
    bot_username: str
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    locks: defaultdict = field(default_factory=lambda: defaultdict(asyncio.Lock))  # one turn at a time per chat
    ingest_locks: defaultdict = field(default_factory=lambda: defaultdict(asyncio.Lock))  # decide + record, in order

    jev: JevClient | None = None
    # The dashboard's Restart: `dom run` exits with RESTART_EXIT once polling stops, so the service manager starts it again.
    # Once set, no new desktop task, model switch card or T3 send card starts (each admission checks `stopping`).
    restart_requested: bool = False
    restart_gate: asyncio.Lock = field(default_factory=asyncio.Lock)  # one restart decision at a time
    shutdown_announced: bool = False  # dom.lifecycle: one shutdown notice per process
    bot_id: int | None = None
    media_describer: MediaDescriber | None = None
    stt: SttClient | None = None
    search_client: SearchClient | SearchRouter | None = None
    gifs: GifSearch | None = None
    studio: StudioClient | None = None
    studio_http: httpx.AsyncClient | None = None  # the studio's client, which ignores proxy settings (cli.py)
    cloud_studio: CloudStudio | None = None
    studio_quota: StudioQuota = field(init=False)
    event_days: EventDays = field(init=False)  # Dom's special days, which raise his media limits
    media_files: MediaFiles = field(init=False)  # the media Dom sent, kept on disk
    draft_client: ChatClient | FallbackClient | None = None
    escalation_client: FallbackClient | None = None
    embedding_client: EmbeddingRouter | None = None
    knowledge: KnowledgeIndex = field(init=False)
    world: World = field(init=False)  # the weather line and life sheet in the turn note; the forecast is fetched in the background
    place_photos: PlacePhotos = field(init=False)  # the owner's reference photos of Dom's known places
    desktop_worker: DesktopFleet | None = field(init=False, default=None)  # every desktop container's worker
    sandbox_sweep: asyncio.Task | None = field(init=False, default=None)  # the restart's sweep (dom.desktop.worker)
    sandbox_alert: asyncio.Task | None = field(init=False, default=None)  # the owner alert sent once it ended
    # Staging folders held where no marker could be written (dom.desktop.worker): until Dom restarts, whatever lane.
    staging_holds: dict[str, str] = field(init=False, default_factory=dict)
    t3: Bridge | None = field(init=False, default=None)
    dispatch: Dispatcher = field(init=False)
    active_context: ActiveContext = field(init=False)  # what chats the owner turned on may know (PAC)
    proposals: Proposals = field(init=False)
    stickers: Stickers = field(init=False)
    memory_import: MemoryImport = field(init=False)
    memory_doctor: MemoryDoctor = field(init=False)  # checks the notes in downtime, files fixes as proposals
    plugins: PluginRegistry = field(init=False)
    plugin_runner: PluginRunner = field(init=False)
    self_work: SelfWork = field(init=False)
    guest_desktop: GuestDesktop = field(init=False)
    goals: Goals = field(init=False)
    started: Started = field(init=False)
    assistant: Assistant = field(init=False)
    scheduled: ScheduledJobs = field(init=False)
    noticings: Noticings = field(init=False)
    secrets: SecretStore = field(init=False)
    secret_requests: SecretRequests = field(init=False)
    desktop_permissions: DesktopPermissions = field(init=False)
    google: GoogleIntegration = field(init=False)
    booking: Booking = field(init=False)  # offers friends times inside the owner's windows (v0.8.6 W2)
    page_previews: Previews = field(init=False)  # pictures of documents' pages, for the dashboard's Files page
    name_cards: NameCards = field(init=False)  # the owner's confirm cards for a preferred name
    video_links: VideoLinks = field(init=False)  # watching YouTube and TikTok links (watch_video)
    plugin_command_times: dict[int, float] = field(default_factory=dict)  # per-chat cooldown outside the owner DM
    menu_dirty: bool = False  # True if set_my_commands failed and must be retried on the next background tick
    traces: TraceWriter | None = None  # the debug tracer (dom.tracer), opened by `dom run`
    pages: Any = None  # plugin pages on the apps origin (dom.web.plugin_pages.Pages), set while they're served
    talk_commands_running: int = 0  # active background dashboard commands (shown as typing in Talk)
    bot_topics: bool = False  # getMe's has_topics_enabled: private chats have topics, so /side opens one there

    def __post_init__(self) -> None:
        def now() -> datetime:
            return datetime.now(timezone.utc)

        self.event_days = EventDays(self.store, lambda: self.config, lambda: self.dispatch.usage)
        self.studio_quota = StudioQuota(self.store, self.event_days)
        self.media_files = MediaFiles(self.home.root, self.store, lambda: self.config.studio.keep_cap_mb * 1_000_000)
        self.place_photos = PlacePhotos(self.home, self.media_files)
        self.plugin_runner = choose_runner(  # Bubblewrap, else a container
            self.home.root, self.store, self.config.desktop, self.config.web.port,
        )
        self.plugins = PluginRegistry(self.home, self.store, on_change=lambda: owner.refresh_menu(self), runner=self.plugin_runner)
        self.proposals = Proposals(self)
        self.stickers = Stickers(
            self.home,
            self.bot,
            lambda: self.dispatch.now(),
            describer=lambda: self.media_describer,
            spawn=lambda coro: self.dispatch._spawn(coro),
            request_context=lambda: self.dispatch.sticker_media_request(),
            notes_in_files=lambda: not memory_service.layered(self),
            secrets=lambda: instance_secrets(self.config),
        )
        self.memory_import = MemoryImport(self)
        self.memory_doctor = MemoryDoctor(self)
        presence = Presence(self.store, ZoneInfo(self.config.timezone), Random(), now)
        if self.config.t3.enabled:
            self.t3 = Bridge(self)
        self.dispatch = Dispatcher(self, presence, self.jev, self.sleep, now)
        # Built here, not only from cli.py, so pictures can still go to the chat model with no media model or STT.
        if self.media_describer is None:
            self.media_describer = MediaDescriber(None, self.bot, stt=self.stt)
        self.media_describer.image_reader = self._image_reader
        self.active_context = ActiveContext(self)
        async def embedding_allowed() -> bool:
            return not await self.dispatch.usage.over_cap(self.config, self.bot, sleep=self.sleep)
        self.chat_titles = ChatTitles(self)
        self.world = World(lambda: self.config.world, lambda: self._primary_client().http, lambda: self.dispatch.now(),
                           lambda: self.dispatch.presence.tz)
        self.knowledge = KnowledgeIndex(
            self.store, self.home, self.embedding_client, allowed=embedding_allowed, chat_id=self.owner_id,
            config=self.config.knowledge,
        )
        self.self_work = SelfWork(self)
        self.guest_desktop = GuestDesktop(self)
        self.goals = Goals(self)
        self.started = Started(self)
        self.assistant = Assistant(self)
        self.scheduled = ScheduledJobs(self)
        self.noticings = Noticings(self)
        self.secrets = SecretStore(self.store, self.home.root)
        self.secret_requests = SecretRequests(self)
        self.desktop_permissions = DesktopPermissions(self)
        self.google = GoogleIntegration(self)
        self.booking = Booking(self)
        self.name_cards = NameCards(self)
        self.video_links = VideoLinks(self)
        self.page_previews = Previews(self.home.root)
        if self.config.desktop_hosts:
            self.desktop_worker = DesktopFleet(self)
        if self.cloud_studio is not None and self.cloud_studio.running_chat_keys is None:
            self.cloud_studio.running_chat_keys = self.running_chat_keys

    async def _image_reader(self, size: int | None = None) -> ChatClient | None:
        """The chat route's primary model when it takes images (dom.native_media), for the media describer."""
        return await self.dispatch.native.image_reader(size)

    def _primary_client(self) -> ChatClient:
        return self.client.primary if isinstance(self.client, FallbackClient) else self.client

    def running_chat_keys(self) -> frozenset[str]:
        """Every API key currently held in memory by running chat, triage, media, drafting, escalation or search
        clients, so a media key rotated to a running chat client's old value without a restart is still refused."""
        keys: set[str] = set()
        for holder in (
            self.client,
            getattr(self.media_describer, "client", None),
            self.draft_client,
            self.escalation_client,
            self.jev,
            self.search_client,
            self.embedding_client,
            self.knowledge.router,
            self.knowledge.staged_router,
        ):
            _collect_api_keys(holder, keys)
        return frozenset(keys)

    @property
    def stopping(self) -> bool:
        """Dom is about to stop, so nothing that lives only in memory may start: the dashboard's Restart was asked
        for, or a deploy is under way (it stops him once its release is staged)."""
        return self.restart_requested or release.in_progress(self.home.root)

    @property
    def owner_id(self) -> int | None:
        return self.store.owner_id

    def model_routes(self, saved: Config, studio_chains: Collection[str] = ()) -> ModelRoutes:
        """Build every client for `saved`'s routes (and triage's decisions client) without touching the running ones,
        so a route that can't be built raises before anything is published."""
        routed = (*MODEL_ROLES, "triage")
        models = {name: endpoint for name, endpoint in self.config.models.items() if name not in routed}
        models.update({name: saved.models[name] for name in routed if name in saved.models})
        # A provider save can move studio backups to a new key variable: only those chains are taken from `saved`, so
        # other studio settings on disk wait for their own save. Backups are read from the config on each use.
        studio = self.config.studio.model_copy(
            update={f"{chain}_fallbacks": getattr(saved.studio, f"{chain}_fallbacks") for chain in studio_chains})
        config = self.config.model_copy(update={"models": models, "provider_setups": saved.provider_setups,
                                                "studio": studio})
        # model_copy skips validation, and this mix of saved routes and running studio settings was never validated
        # as a whole: re-check the key rules so a chat route and a live studio backup can't end up sharing a key.
        config.check_key_rules()
        current = self._primary_client()
        chat, media, draft, escalation = (routed_client(config, role, current.http, current.usage)
                                          for role in ("chat", "media", "drafting", "escalation"))
        search = routed_search_client(config, current.http, current.usage)
        embedding = routed_embedding_client(config, current.http, current.usage)
        return ModelRoutes(config, chat, media, draft, escalation, search, embedding, self._triage_client(config))

    def use_model_routes(self, routes: ModelRoutes) -> None:
        """Swap in routes built by model_routes for new calls. In-flight calls keep theirs."""
        if isinstance(self.client, FallbackClient):
            routes.chat.last_model = self.client.last_model
            routes.chat.last_fallback_at = self.client.last_fallback_at
        # Always kept: with no media model and no STT, pictures still go to the chat model when it takes images.
        media_client = routes.media if routes.media.available else None
        if self.media_describer is None:
            self.media_describer = MediaDescriber(media_client, self.bot, stt=self.stt, image_reader=self._image_reader)
        else:
            self.media_describer.client = media_client
            self.media_describer.stt = self.stt
        self.jev = self.dispatch.jev = routes.jev
        self.search_client = routes.search
        if self.knowledge.stage(routes.embedding):
            log.info("embedding model staged; confirm reindex before it serves searches")
        self.config, self.client, self.draft_client = routes.config, routes.chat, routes.draft
        self.escalation_client = routes.escalation
        self.dispatch.native.modalities.forget()

    def apply_model_routes(self, saved: Config) -> None:
        self.use_model_routes(self.model_routes(saved))

    def refresh_stt(self) -> None:
        """Rebuild the local STT client from `self.config.stt` so dashboard saves apply at once."""
        stt_cfg = self.config.stt
        if stt_cfg.configured:
            current = self._primary_client()
            key = self.config.secret(stt_cfg.api_key_env) if stt_cfg.api_key_env else None
            self.stt = SttClient(
                current.http, stt_cfg.base_url, stt_cfg.model, key, stt_cfg.language, usage=current.usage,
            )
            if self.media_describer is None:
                self.media_describer = MediaDescriber(None, self.bot, stt=self.stt, image_reader=self._image_reader)
            else:
                self.media_describer.stt = self.stt
        else:
            self.stt = None
            if self.media_describer is not None:  # kept: pictures may still go to the chat model
                self.media_describer.stt = None

    def refresh_triage(self) -> None:
        """Pick up a triage key added to .env since the decisions client was built (or one that was removed)."""
        self.jev = self.dispatch.jev = self._triage_client(self.config)

    def _triage_client(self, config: Config) -> JevClient | None:
        """Triage's decisions client for `config`: the running one while its endpoints and key values are unchanged.
        Without a key value triage, and the leak checks that use it, stay off, as at startup."""
        current = self.client.primary if isinstance(self.client, FallbackClient) else self.client
        fresh = decisions_client(config, current.http, current.usage)
        if (self.jev is not None and fresh is not None and config.models["triage"] == self.config.models.get("triage")
                and fresh.keys == self.jev.keys):
            return self.jev
        return fresh


@dataclass(frozen=True)
class ModelRoutes:
    config: Config
    chat: FallbackClient
    media: FallbackClient
    draft: FallbackClient
    escalation: FallbackClient
    search: SearchRouter | None
    embedding: EmbeddingRouter | None
    jev: JevClient | None


# ---- owner events ------------------------------------------------------------------

def _collect_api_keys(holder: object, keys: set[str]) -> None:
    """Add every leaf api_key under a client, fallback chain or router (`providers`, or `clients`) to `keys`."""
    if holder is None:
        return
    children = getattr(holder, "providers", None) or getattr(holder, "clients", None)
    if children is not None:
        for child in children:
            _collect_api_keys(child, keys)
        return
    key = getattr(holder, "api_key", None)
    if isinstance(key, str) and key:
        keys.add(key)


def _person(name: str) -> str:
    return " ".join(name.split()) or "The owner"


# ---- triggers --------------------------------------------------------------------

def _command_name(text: str, username: str) -> str | None:
    """`/cmd` from `/cmd`, `/cmd args` or `/cmd@bot args` addressed to us; otherwise None."""
    if not text.startswith("/"):
        return None
    name, _, target = text.split()[0].partition("@")
    return name if not target or target.lower() == username.lower() else None


async def record_incoming(
    app: App, msg: IncomingMessage, *, origin: str | None = None,
) -> None:
    """Record a message Dom must answer, as Telegram ingress does: describe its media and wake the dispatcher."""
    await _record(app, msg, describe_media=True, notify=True, origin=origin)


def _stored_text(msg: IncomingMessage, bot_username: str) -> str:
    """A message's text as stored: `/setup` takes no arguments, so anything typed after it may be a key and is
    never kept; an attachment without a caption stands in as `[kind]`."""
    if _command_name(msg.text, bot_username) == "/setup":
        return "/setup"
    return msg.text or (f"[{msg.media['kind']}]" if msg.media else "")


async def _record(
    app: App, msg: IncomingMessage, *, describe_media: bool = False, notify: bool = False, origin: str | None = None,
) -> None:
    new_media = (
        describe_media and msg.media is not None
        and not await app.store.has_message(msg.chat_id, msg.msg_id)
    )
    await app.store.resolve_person(msg.sender_id, msg.sender_handle, msg.sender_name)
    authored = app.owner_id is not None and msg.sender_id == app.owner_id and not msg.is_bot and not msg.forwarded
    existed = await app.store.has_message(msg.chat_id, msg.msg_id)
    row_id = await app.store.record_new_message(
        StoredMessage(
            chat_id=str(msg.chat_id),
            msg_id=msg.msg_id,
            reply_to_msg_id=msg.reply_to,
            thread_id=msg.thread_id,
            sender_user_id=msg.sender_id,
            sender_handle=msg.sender_handle or "",
            sender_name=msg.sender_name,
            is_bot=msg.is_bot,
            visibility_scope=app.store.visibility_for(msg.chat_id),
            text=_stored_text(msg, app.bot_username),
            media_json=json.dumps({"description": None, **msg.media}) if msg.media else None,
            created_at=msg.date.isoformat(),
            origin=origin,
            authored=authored,
            forwarded=msg.forwarded,
        )
    )
    if authored and not existed and notify:
        # Activity sharing reads the owner's own words only, in the background (PAC §5.1, §4.3).
        if msg.chat_type == "private" and msg.chat_id == app.owner_id:
            app.active_context.owner_message(row_id, msg)
        elif msg.chat_type != "private":
            app.active_context.group_message(row_id, msg)
    if new_media:
        app.dispatch.describe_media(msg)
    if notify:
        app.dispatch.notify(msg)
    await app.store.set_chat_title(msg.chat_id, msg.chat_title)
    if notify and msg.mentions_owner:
        await app.dispatch.cross_chat.alert(msg)
    if notify and msg.chat_type != "private" and app.owner_id is not None and msg.sender_id == app.owner_id:
        await app.dispatch.mind.owner_spoke(msg.chat_id, app.dispatch.now())


NOT_CLAIMED = (
    "Hi! I'm not set up yet. If I'm your bot, send /claim and the code that setup printed, like /claim ABCD2345. "
    "It's also in the .claim file in my home folder."
)


def _claim_code(text: str, username: str) -> str | None:
    """The code in `/claim <code>` (or `/claim@bot <code>`), or None if this is not a claim."""
    parts = text.split()
    if not parts:
        return None
    command, _, target = parts[0].partition("@")
    if command != "/claim" or (target and target.lower() != username.lower()):
        return None
    return parts[1] if len(parts) > 1 else ""


async def _send(app: App, chat_id: int, text: str, **kw: Any) -> Any:
    return await send_text(app.bot, chat_id, text, sleep=app.sleep, **kw)


async def _handle_claim(app: App, msg: IncomingMessage, code: str) -> None:
    if try_claim(app.config.home, app.config, msg.sender_id, msg.chat_type, code):
        await app.store.set_owner(msg.sender_id)
        await app.store.resolve_person(msg.sender_id, msg.sender_handle, msg.sender_name)
        app.config = load_config(app.config.home)
        await _send(app, msg.chat_id, "Done: you are my owner now. Other chats will ask you before I talk in them. Next: /setup, or Settings → Setup in the dashboard.")
        await owner.refresh_menu(app)
    elif msg.chat_type == "private":
        await _send(app, msg.chat_id, "That code did not work.")


def _is_own_message(app: App, msg: IncomingMessage) -> bool:
    if not msg.is_bot:
        return False
    if app.bot_id is not None:
        return msg.sender_id == app.bot_id
    return bool(app.bot_username and (msg.sender_handle or "").lower() == f"@{app.bot_username.lower()}")


_DESKTOP_COMMAND = re.compile(r"/desktop(?:@([A-Za-z0-9_]+))?(?:\s|$)", re.IGNORECASE)


def _desktop_command(text: str, bot_username: str | None) -> bool:
    """The exact /desktop token, optionally addressed to this bot, then whitespace or the end."""
    match = _DESKTOP_COMMAND.match(text)
    return match is not None and (match[1] is None or match[1].lower() == (bot_username or "").lower())


DOCUMENT_TIMEOUT = 60  # seconds a /desktop document may take to download while the owner DM's ingest waits


async def stage_desktop_document(app: App, file_name: str | None, data: bytes) -> str:
    """Stage `data` in the desktop inbox and record the owner event."""
    name = await asyncio.to_thread(desktop_files.stage_inbox, app.home.root, file_name, data)
    await owner.record_event(app, f"file received: inbox/{name}")
    return name


async def _receive_desktop_document(app: App, message: Message, msg: IncomingMessage) -> IncomingMessage:
    document = message.document
    if document is None or msg.media is None:
        return msg
    try:
        if (document.file_size or 0) > desktop_files.MAX_FILE_BYTES:
            raise ValueError("Desktop documents can be at most 20 MB.")
        with desktop_files.BoundedFile() as content:
            async with asyncio.timeout(DOCUMENT_TIMEOUT):
                downloaded = await app.bot.download(document, destination=content)
            if downloaded is None:
                raise OSError("no document returned")
            data = content.getvalue()
            name = await stage_desktop_document(app, document.file_name, data)
    except ValueError as error:
        await _send(app, msg.chat_id, str(error))
        return msg
    except Exception as error:
        log.warning("could not stage a desktop document (%s)", type(error).__name__)
        await _send(app, msg.chat_id, "Couldn't save the document for the desktop.")
        return msg
    # The same bytes also land in the workspace, so Dom can read the document and the desktop sees it in /workspace.
    fields: dict = {}
    try:
        if (target := workspace.destination(app, msg)) is not None:
            fields = await asyncio.to_thread(
                workspace.keep, *target, workspace.safe_name(document.file_name),
                workspace.clean_mime(msg.media.get("mime")), data,
            )
    except (workspace.WorkspaceError, OSError) as error:
        log.warning("could not also keep a desktop document in the workspace (%s)", type(error).__name__)
    return msg.model_copy(update={"media": {**msg.media, "desktop_inbox": name, **fields}})


async def _relay(
    app: App, message: Message | None, msg: IncomingMessage, *, has_attachment: bool = False,
) -> str:
    """The owner's `/relay <chat> <text>`. Only text he typed himself counts: a forward, a reply or quote, text from an
    inline bot, or an edit could carry words he did not write, and an edit never reaches this handler at all."""
    if message is not None:
        if (
            message.text is None or message.via_bot is not None or message.forward_origin is not None
            or message.reply_to_message is not None or message.external_reply is not None or message.quote is not None
        ):
            return "Type /relay yourself: forwarded, quoted, replied-to and inline-bot text never counts."
    elif has_attachment:
        return "Type /relay yourself: forwarded, quoted, replied-to and inline-bot text never counts."
    return await app.dispatch.cross_chat.relay(app.owner_id, "".join(msg.text.split(None, 1)[1:]))


_SILENT_NON_OWNER_COMMANDS = frozenset({
    "/plugins", "/studio", "/skills", "/assistant", "/ownwork", "/setup",
    "/t3", "/tasks", "/modelchoice", "/relay", "/export", "/import",
})
_OWNER_ONLY_COMMANDS = _SILENT_NON_OWNER_COMMANDS | frozenset({
    "/pending", "/status", "/chats", "/stickers", "/reminders",
    "/proposals", "/preset", "/fresh", "/update", "/wake", "/sleep", "/help",
})


async def is_known_owner_command(app: App, text: str) -> bool:
    """True when `text` names a core owner command or an approved owner-DM plugin command."""
    command = _command_name(text, app.bot_username)
    if command is None:
        return False
    if command in _OWNER_ONLY_COMMANDS:
        return True
    name = command.removeprefix("/")
    return any(c.name == name for _, c in await app.plugins.command_entries("owner_dm"))


async def record_command_message(
    app: App, msg: IncomingMessage, *, msg_id: int | None = None, origin: str | None = None,
) -> int:
    """Record an owner slash command in the transcript without marking it unread or sending it to the model."""
    await app.store.resolve_person(msg.sender_id, msg.sender_handle, msg.sender_name)
    return await app.store.record_new_message(StoredMessage(
        chat_id=str(msg.chat_id),
        msg_id=msg_id,
        reply_to_msg_id=msg.reply_to,
        thread_id=msg.thread_id,
        sender_user_id=msg.sender_id,
        sender_handle=msg.sender_handle or "",
        sender_name=msg.sender_name,
        is_bot=False,
        role="user",
        visibility_scope=app.store.visibility_for(msg.chat_id),
        text=_stored_text(msg, app.bot_username),
        media_json=json.dumps({"description": None, **msg.media}) if msg.media else None,
        created_at=msg.date.isoformat(),
        origin=origin,
        authored=False,
        is_command=True,
    ))


async def _execute_core_owner_command(
    app: App,
    msg: IncomingMessage,
    command: str,
    *,
    message: Message | None = None,
    document: tuple[str, bytes] | None = None,
    has_attachment: bool = False,
    from_talk: bool = False,
) -> None:
    who = _person(msg.sender_name)
    if command == "/plugins":
        args = msg.text.split()[1:]
        if len(args) == 2 and args[0].lower() == "delete":
            if error := await _confirm_delete_plugin(app, args[1]):
                await _send(app, msg.chat_id, error)
        else:
            await owner.show_plugins(app)
            await owner.record_event(app, f"{who} ran /plugins")
        return
    if command == "/setup":
        await owner.show_setup(app, msg.text.split()[1:])
        return
    if command == "/help":
        await _send(app, msg.chat_id, await owner.help_text(app, talk=from_talk), literal=True)
        return
    if command == "/studio":
        from dom.studio.profile import status_text

        await _send(app, msg.chat_id, await status_text(app))
        return
    if command == "/skills":
        args = msg.text.split()[1:]
        if len(args) == 2 and args[0].lower() == "retire":
            _, reply = await owner.retire_skill(app, args[1])
            await _send(app, msg.chat_id, reply)
        elif len(args) == 2 and args[0].lower() == "restore":
            _, reply = await owner.restore_skill(app, args[1])
            await _send(app, msg.chat_id, reply)
        elif len(args) == 2 and args[0].lower() == "delete":
            if error := await _confirm_delete_skill(app, args[1]):
                await _send(app, msg.chat_id, error)
        else:
            await owner.show_skills(app)
            await owner.record_event(app, f"{who} ran /skills")
        return
    if command == "/assistant":
        await _send(app, msg.chat_id, await owner.assistant_command(app, msg.text.split()[1:]))
        return
    if command == "/ownwork":
        args = msg.text.split()[1:]
        if len(args) == 2 and args[0].lower() == "delete" and (task_id := await app.store.resolve("s", args[1])) is not None:
            if error := await _confirm_delete_own_task(app, task_id):
                await _send(app, msg.chat_id, error)
        else:
            await owner.show_own_work(app)
            await owner.record_event(app, f"{who} ran /ownwork")
        return
    if command == "/t3":
        await owner.show_t3(app)
        return
    if command == "/modelchoice":
        if (from_talk or msg.thread_id is not None or msg.forwarded or msg.is_bot
                or msg.sender_id != app.owner_id or len(msg.text.split()) != 1):
            await _send(app, msg.chat_id, "Send /modelchoice on its own in our main Telegram DM.")
        else:
            await _send(app, msg.chat_id, app.dispatch.escalation.request_choice(msg.chat_id, msg.msg_id))
        return
    if command == "/tasks":
        args = msg.text.split()[1:]
        if len(args) == 2 and args[0].lower() == "delete" and (task_id := await app.store.resolve("d", args[1])) is not None:
            if error := await _confirm_delete_desktop_task(app, task_id):
                await _send(app, msg.chat_id, error)
        else:
            await owner.show_tasks(app)
            await owner.record_event(app, f"{who} ran /tasks")
        return
    if command == "/relay":
        await _send(app, msg.chat_id, await _relay(app, message, msg, has_attachment=has_attachment))
        return
    if command == "/export":
        if error := await owner.export_memory(app):
            await _send(app, msg.chat_id, error)
        return
    if command == "/import":
        response, event, code = await owner.import_memory(app, message, msg.text, document=document)
        await owner.record_event(app, event)
        await _send(app, msg.chat_id, response)
        if code:  # its own message as one code block: one tap copies it with its line breaks
            await _send(app, msg.chat_id, code, pre=True)
        return
    if command == "/pending":
        waiting, sent_count = await gate.resend_pending(app.bot, app.store, app.owner_id, sleep=app.sleep)
        await owner.record_event(app, f"{who} ran /pending: {await owner.pending_summary(app)}")
        if waiting and not sent_count:
            await _send(app, msg.chat_id, "Couldn't resend the pending approval prompts in Telegram.")
        # The dashboard's own count of what waits for the owner (chat approvals are only one kind of it).
        from dom.web import owner_queue

        queue = await owner_queue.read(app)
        line = (owner_queue.describe(queue["decisions"], queue["automatic_sends"]) or "Nothing is waiting for you") + "."
        if queue["decisions"] > waiting:
            line += " The rest are on the dashboard's Waiting page." if waiting else " They're on the dashboard's Waiting page."
        await _send(app, msg.chat_id, line)
        return
    if command == "/status":
        await owner.show_view(app, msg.chat_id, await owner.render_status(app))
        await owner.record_event(app, f"{who} ran /status")  # no summary copied into the event log (PAC §9.2)
        return
    if command == "/chats":
        await owner.show_view(app, msg.chat_id, await owner.render_chats(app))
        await owner.record_event(app, f"{who} ran /chats: {await owner.chats_summary(app)}")
        return
    if command == "/stickers":
        await owner.edit_stickers(app, msg.text.split()[1:])
        return
    if command == "/reminders":
        args = msg.text.split()[1:]
        if len(args) == 2 and args[0].lower() == "delete" and (item_id := await app.store.resolve("r", args[1])) is not None:
            if error := await _confirm_delete_reminder(app, item_id):
                await _send(app, msg.chat_id, error)
        elif len(args) == 1 and args[0].lower() == "all":
            await owner.show_reminders(app, include_settled=True)
            await owner.record_event(app, f"{who} ran /reminders all")
        else:
            await owner.show_reminders(app)
            await owner.record_event(app, f"{who} ran /reminders")
        return
    if command == "/proposals":
        args = msg.text.split()[1:]
        if len(args) == 2 and args[0].lower() == "delete" and (item_id := await app.store.resolve("p", args[1])) is not None:
            if error := await _confirm_delete_proposal(app, item_id):
                await _send(app, msg.chat_id, error)
        elif len(args) == 1 and args[0].lower() == "settled":
            await owner.show_settled_proposals(app)
            await owner.record_event(app, f"{who} ran /proposals settled")
        else:
            await owner.show_proposals(app)
            await owner.record_event(app, f"{who} ran /proposals")
        return
    if command == "/preset":
        await owner.show_presets(app)
        return
    if command == "/fresh":
        args = msg.text.split()[1:]
        if args not in ([], ["undo"]):
            await _send(app, msg.chat_id, "Use /fresh to start fresh, or /fresh undo to bring the earlier messages back.")
            return
        reply = await owner.fresh_start(app, msg.chat_id, who, undo=bool(args))
        await _send(app, msg.chat_id, reply or "unknown chat")
        return
    if command == "/update":
        await owner.offer_update(app)
        await owner.record_event(app, f"{who} ran /update")
        return
    if command in ("/wake", "/sleep"):
        parts = msg.text.split()
        try:
            target = msg.chat_id if len(parts) == 1 else int(parts[1])
        except ValueError:
            await _send(app, msg.chat_id, f"Use {command} or {command} <chat_id>.")
            return
        if len(parts) <= 2:
            async def acknowledge_wake() -> None:
                try:
                    await _send(app, msg.chat_id, "Dom is up.")
                except Exception as error:
                    log.warning("could not acknowledge /wake (%s)", type(error).__name__)

            local_wake = len(parts) == 1 and command == "/wake"
            result = await owner.override_chat(
                app, target, command, who, before_catch_up=acknowledge_wake if local_wake else None,
            )
            if result is None:
                await _send(app, msg.chat_id, "unknown chat")
            elif result.spend_paused:
                await _send(app, msg.chat_id, result.message)
            elif len(parts) == 1 and command == "/sleep":
                await _send(app, msg.chat_id, "Dom is asleep.")
        else:
            await _send(app, msg.chat_id, f"Use {command} or {command} <chat_id>.")
        return


async def handle_command(
    app: App,
    msg: IncomingMessage,
    *,
    owner_dm: bool,
    message: Message | None = None,
    document: tuple[str, bytes] | None = None,
    has_attachment: bool = False,
    from_talk: bool = False,
    command_msg_id: int | None = None,
) -> bool:
    """Handle a core owner command or approved plugin slash command. True when consumed."""
    command = _command_name(msg.text, app.bot_username)
    if command is None:
        return False
    if command in _SILENT_NON_OWNER_COMMANDS and not owner_dm:
        return True
    if owner_dm and command in _OWNER_ONLY_COMMANDS:
        if not from_talk:
            await record_command_message(app, msg, msg_id=msg.msg_id)
        # Persist the wake acknowledgement before the catch-up turn can write its own replies.
        async with command_reply_recording(
            app, msg.chat_id, reply_to_msg_id=command_msg_id if from_talk else msg.msg_id,
            defer=not from_talk and command != "/wake",
        ) as scope:
            await _execute_core_owner_command(
                app, msg, command, message=message, document=document, has_attachment=has_attachment,
                from_talk=from_talk,
            )
        if not from_talk:
            for text, media, created_at in scope.pending:
                await insert_command_reply(app, msg.chat_id, msg.msg_id, text, media, created_at)
        return True

    async def on_accept() -> None:
        if owner_dm and not from_talk:
            await record_command_message(app, msg, msg_id=msg.msg_id)

    if owner_dm:
        async with command_reply_recording(
            app, msg.chat_id, reply_to_msg_id=command_msg_id if from_talk else msg.msg_id,
        ):
            return await surfaces.handle_command(app, message, msg, command, on_accept=on_accept)
    return await surfaces.handle_command(app, message, msg, command)


async def _handle_migration(app: App, old_chat_id: int, new_chat_id: int, title: str) -> None:
    """Handle Telegram's group -> supergroup migration service messages via the shared migration helper."""
    await app.dispatch.migrate_chat(old_chat_id, new_chat_id, title=title)


async def handle_message(app: App, message: Message) -> None:
    if message.chat.type not in CHAT_TYPES:
        return
    if message.migrate_to_chat_id is not None:
        await _handle_migration(app, message.chat.id, message.migrate_to_chat_id, message.chat.title or "")
        return
    if message.migrate_from_chat_id is not None:
        await _handle_migration(app, message.migrate_from_chat_id, message.chat.id, message.chat.title or "")
        return
    msg = await secret_guard.screen(app, to_incoming(message))
    if _is_own_message(app, msg):
        return
    if message.new_chat_members and msg.chat_type != "private":
        if any(not member.is_bot for member in message.new_chat_members):
            # A service message: no admin rights needed. A turned-on group tells the owner (PAC §2).
            await app.active_context.notes.new_members(msg.chat_id, msg.chat_title)
        return
    # Any message from a chat proves it is reachable again, including commands handled before the gate.
    await app.store.set_chat_reachable(msg.chat_id, True)
    if not msg.text and msg.media is None:
        return  # a service message (a pin, someone leaving, a new title): nothing anyone said to answer
    if app.owner_id is None and not msg.is_bot:  # until an owner exists, Dom answers only /claim and /start
        code = _claim_code(msg.text, app.bot_username)
        if code is not None:
            await _handle_claim(app, msg, code)
            return
        if msg.chat_type == "private" and _command_name(msg.text, app.bot_username) == "/start":
            await _send(app, msg.chat_id, NOT_CLAIMED)  # Telegram's own first tap: not silence before the claim
            return
    owner_dm = (
        message.from_user is not None and not msg.is_bot and message.sender_chat is None
        and msg.chat_type == "private" and msg.chat_id == msg.sender_id == app.owner_id
    )
    if await handle_command(app, msg, owner_dm=owner_dm, message=message):
        return
    async with app.ingest_locks[msg.chat_id]:
        decision = await gate.decide(app.store, msg, app.owner_id)
        if decision == "drop":
            return
        if (
            owner_dm and message.document is not None and app.config.desktop_mode != "off"
            and _desktop_command(msg.text, app.bot_username) and decision == "process" and not await app.store.has_message(msg.chat_id, msg.msg_id)
        ):
            # Under the ingest lock on purpose: the owner's next message must not be recorded, answered or marked
            # read before this one. The download is bounded by DOCUMENT_TIMEOUT so the wait stays short.
            msg = await _receive_desktop_document(app, message, msg)
        if decision == "process" and app.owner_id is not None and msg.chat_type != "private" and not msg.is_bot:
            entities = message.entities or message.caption_entities or ()
            if message.reply_to_message or any(e.type in ("mention", "text_mention") for e in entities):
                handle = await app.store.person_handle(app.owner_id) if any(e.type == "mention" for e in entities) else ""
                msg = to_incoming(message, owner_id=app.owner_id, owner_handle=handle).model_copy(update={"text": msg.text})
        # The side thread it belongs to (dom.telegram.side): a reply into a chain joins it, and /side starts one.
        starting = decision == "process" and not msg.is_bot and _command_name(msg.text, app.bot_username) == side.COMMAND
        routed = await side.route(app, message, msg, side=starting)
        if routed is None:
            return
        msg = routed
        await _record(app, msg, describe_media=decision == "process", notify=decision == "process")
    if decision == "hold":
        kind = "chat" if msg.chat_type == "private" else "group"
        await gate.request_approval(
            app.bot, app.store, app.owner_id, msg.chat_id,
            msg.chat_title or msg.sender_name, kind, msg.sender_handle or msg.sender_name, msg.text,
            sleep=app.sleep,
        )
        return

async def handle_edited_message(app: App, message: Message) -> None:
    if message.chat.type not in CHAT_TYPES:
        return
    msg = await secret_guard.screen(app, to_incoming(message))
    if _is_own_message(app, msg) or _command_name(msg.text, app.bot_username) in ("/import", "/relay"):
        return  # an edit never relays, and an edited command is not a message to Dom either
    async with app.ingest_locks[msg.chat_id]:  # after the original's own decide + record has finished
        if _command_name(msg.text, app.bot_username) == side.COMMAND and (msg := await side.edited(app, msg)) is None:
            return
        before = await app.store.get_message(msg.chat_id, msg.msg_id) if msg.media else None
        edited = await app.store.record_message_edit(
            msg.chat_id, msg.msg_id, _stored_text(msg, app.bot_username), dom_was_online_and_read=False, media=msg.media,
        )
        if edited is None:
            decision = await gate.decide(app.store, msg, app.owner_id)
            if decision != "drop":
                # The original never reached us. Keep this version as a new message.
                await _record(app, msg, describe_media=decision == "process")
        elif (
            before is not None and edited.media_json != before.media_json
            and await gate.decide(app.store, msg, app.owner_id) == "process"
        ):
            app.dispatch.describe_media(msg)  # the edit replaced the file itself


# ---- owner decisions -----------------------------------------------------------------


_OVERRIDES = {"wake": "/wake", "sleep": "/sleep"}


TOAST_MAX_WAIT = 3.0  # a callback query answer is worthless once Telegram has made the tap time out


async def _toast(app: App, query: CallbackQuery, text: str | None = None) -> None:
    """Best-effort: the state change and the button edit that follow matter more than the acknowledgement, so no
    failure here (expired callback, flood wait, network) is allowed to abort the handler."""
    try:
        try:
            await app.bot.answer_callback_query(query.id, text=text)
        except TelegramRetryAfter as exc:
            if exc.retry_after > TOAST_MAX_WAIT:
                raise
            await app.sleep(exc.retry_after)
            await app.bot.answer_callback_query(query.id, text=text)
    except Exception as error:  # a turn can outlast the callback's validity
        log.warning("could not answer callback %s (%s)", query.id, type(error).__name__)


SETTLED = {"Expired": "Expired", "Approved": "✅ Approved", "Rejected": "❌ Rejected", "Cancelled": "Cancelled", "already handled": "Already handled"}
_PROPOSAL_BUTTON = re.compile(r"^prop:(?:yes|no|preview|job):([a-z0-9]+)(?::[A-Za-z0-9_-]+)?$")  # then the revision
_REMINDER_BUTTON = re.compile(r"^rem:cancel:([a-z0-9]+)$")


def _row_id(row: list[InlineKeyboardButton], pattern: re.Pattern) -> str | None:
    """The id a row's button carries, as written (a public id, or an integer on a button sent before v0.9.2)."""
    for button in row:
        if (found := pattern.match(button.callback_data or "")) is not None:
            return found.group(1)
    return None


async def _row_ids(app: App, kind: str, rows: list[list[InlineKeyboardButton]], pattern: re.Pattern) -> dict[str, int]:
    """Each id the keyboard's rows carry, with the row key it names; one that names nothing is left out."""
    found: dict[str, int] = {}
    for row in rows:
        raw = _row_id(row, pattern)
        if raw is not None and (key := await app.store.resolve(kind, raw)) is not None:
            found[raw] = key
    return found


def _numbered_outcome(row: list[InlineKeyboardButton], pattern: re.Pattern, outcome: str) -> str:
    button = next(button for button in row if pattern.match(button.callback_data or ""))
    number = button.text.rsplit(" ", 1)[-1]
    return f"{outcome} {number}" if number.isdecimal() else outcome


# What became of an approved proposal's message or task, beside its "Approved" (dom/proposals.py `Decision`).
DELIVERY_NOTES = {"failed": "not carried out", "pending": "send pending"}


async def _mark_changed(app: App, query: CallbackQuery, raw_id: str) -> None:
    """The tapped proposal changed since its card was sent, and its current version goes out as a new card: its rows
    here become a note that does nothing, so the old version cannot be tapped again. Other rows stay as they are."""
    message = query.message
    markup = getattr(message, "reply_markup", None) if message is not None else None
    if markup is None:
        return await _clear_buttons(app, query)
    keyboard, marked = [], False
    for row in markup.inline_keyboard:
        if _row_id(row, _PROPOSAL_BUTTON) == raw_id:
            if not marked:
                keyboard.append([InlineKeyboardButton(text=f"{_numbered_outcome(row, _PROPOSAL_BUTTON, 'Changed')} · see the new card", callback_data="noop")])
            marked = True
        else:
            keyboard.append(row)
    try:
        await retry_telegram(
            lambda: app.bot.edit_message_reply_markup(
                chat_id=message.chat.id, message_id=message.message_id,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard),
            ),
            sleep=app.sleep,
        )
    except (TelegramBadRequest, TelegramRetryAfter):
        log.info("could not mark the changed card in chat %s", message.chat.id)


async def _settle_button(app: App, query: CallbackQuery, outcome: str, *, delivery: str | None = None) -> None:
    """Show on the card what has been settled, on buttons that do nothing, so a stale Approve or Cancel cannot be
    tapped again. Every proposal and reminder row is rebuilt from the database, not from the tapped message alone:
    on a /proposals list two quick taps each carry the keyboard as it was before the other's edit. `delivery`, the
    tapped approval's, is shown beside it when it did not go through (`DELIVERY_NOTES`)."""
    label = SETTLED.get(outcome) or ("Not applied" if outcome.startswith(CLOSED_PREFIX) else None)
    tapped = found.group(1) if (found := _PROPOSAL_BUTTON.match(query.data or "")) is not None else None
    note = DELIVERY_NOTES.get(delivery or "")
    if label is not None and note is not None:
        label = f"{label} · {note}"
    message = query.message
    if label is None or message is None:
        return
    markup = getattr(message, "reply_markup", None)
    rows = list(markup.inline_keyboard) if markup is not None else []
    proposals = await _row_ids(app, "p", rows, _PROPOSAL_BUTTON)
    statuses = await app.store.proposal_statuses(list(proposals.values()))
    reminders = await _row_ids(app, "r", rows, _REMINDER_BUTTON)
    active = {row["id"] for row in await app.dispatch.reminders.active()} if reminders else set()
    keyboard = []
    settled_proposals: set[str] = set()
    for row in rows:
        data = [button.callback_data or "" for button in row]
        if (raw := _row_id(row, _PROPOSAL_BUTTON)) is not None and statuses.get(proposals.get(raw), "pending") != "pending":
            if raw in settled_proposals:
                continue
            settled_proposals.add(raw)
            text = _PROPOSAL_LABELS.get(statuses[proposals[raw]], "Handled")
            if raw == tapped and note is not None:
                text = f"{text} · {note}"
            keyboard.append([InlineKeyboardButton(text=_numbered_outcome(row, _PROPOSAL_BUTTON, text), callback_data="noop")])
        elif (raw := _row_id(row, _REMINDER_BUTTON)) is not None and reminders.get(raw) not in active:
            ended = "Cancelled" if query.data == f"rem:cancel:{raw}" else "Ended"  # another may have fired since
            keyboard.append([InlineKeyboardButton(text=_numbered_outcome(row, _REMINDER_BUTTON, ended), callback_data="noop")])
        elif any(item.startswith("prop:all:") for item in data) and all(statuses.get(p) != "pending" for p in proposals.values()):
            continue  # nothing left on the page to approve
        else:
            keyboard.append(row)
    if not rows:  # the tapped message's keyboard is unknown: show the outcome alone
        keyboard = [[InlineKeyboardButton(text=label, callback_data="noop")]]
    try:
        await retry_telegram(
            lambda: app.bot.edit_message_reply_markup(
                chat_id=message.chat.id, message_id=message.message_id,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard),
            ),
            sleep=app.sleep,
        )
    except TelegramBadRequest:  # too old to edit, or already showing it; the toast still told the owner
        log.info("could not mark the handled button in chat %s", message.chat.id)


async def _clear_buttons(app: App, query: CallbackQuery) -> None:
    """Remove a card's inline keyboard once closed, used or stale."""
    if query.message is None:
        return
    try:
        await retry_telegram(
            lambda: app.bot.edit_message_reply_markup(
                chat_id=query.message.chat.id, message_id=query.message.message_id, reply_markup=None,
            ),
            sleep=app.sleep,
        )
    except (TelegramBadRequest, TelegramRetryAfter):
        log.info("could not clear card buttons in chat %s", query.message.chat.id)


async def _close_card(app: App, query: CallbackQuery) -> None:
    """Close removes the whole card. Telegram refuses to delete messages older than 48 hours, so then only its buttons go."""
    if query.message is None:
        return
    await app.store.forget_menu_card(query.message.chat.id, query.message.message_id)  # nothing left to expire
    try:
        await retry_telegram(
            lambda: app.bot.delete_message(chat_id=query.message.chat.id, message_id=query.message.message_id),
            sleep=app.sleep,
        )
    except (TelegramBadRequest, TelegramRetryAfter):
        await _clear_buttons(app, query)


async def _replace_with_prompt(app: App, query: CallbackQuery, text: str, markup: InlineKeyboardMarkup) -> None:
    """Rich messages cannot be edited, so the owner's old /status message is deleted and the new one sent after it."""
    if query.message is None:
        return
    chat_id = query.message.chat.id
    await _send(app, chat_id, text, reply_markup=markup)
    await owner.delete_message(app.bot, chat_id, query.message.message_id, sleep=app.sleep)


async def _refresh_status(app: App, query: CallbackQuery) -> None:
    if query.message is None:
        return
    chat_id = query.message.chat.id
    await owner.show_view(app, chat_id, await owner.render_status(app))
    await owner.delete_message(app.bot, chat_id, query.message.message_id, sleep=app.sleep)


async def _handle_override(app: App, query: CallbackQuery, action: str, raw_chat_id: str) -> None:
    """The Wake / Sleep buttons under /status: the owner's /wake or /sleep, then refresh that message."""
    if app.owner_id is None or query.from_user.id != app.owner_id:
        await _toast(app, query, "not allowed")
        return
    try:
        chat_id = int(raw_chat_id)
    except ValueError:
        await _toast(app, query, "unknown chat")
        await _clear_buttons(app, query)
        return
    result = await owner.override_chat(app, chat_id, _OVERRIDES[action], _person(query.from_user.full_name))
    await _toast(app, query, result.message if result else "unknown chat")
    if result is not None:
        await _refresh_status(app, query)
    else:
        await _clear_buttons(app, query)


async def _handle_leave(app: App, query: CallbackQuery, action: str, raw_chat_id: str) -> None:
    """The Leave buttons and `status:refresh` (the confirmation's Cancel). The owner confirms before Dom leaves."""
    if app.owner_id is None or query.from_user.id != app.owner_id:
        await _toast(app, query, "not allowed")
        return
    who = _person(query.from_user.full_name)
    if action == "status":
        await _toast(app, query)
        if raw_chat_id == "refresh":
            await owner.record_event(app, f"{who} refreshed the /status list")
            await _refresh_status(app, query)
        return
    try:
        chat_id = int(raw_chat_id)
    except ValueError:
        await _toast(app, query, "unknown chat")
        await _clear_buttons(app, query)
        return
    if action == "leaveyes":
        result, left = await owner.leave_chat(app, chat_id, who)
        await _toast(app, query, result)
        if left:
            await _refresh_status(app, query)
        else:
            await _clear_buttons(app, query)
        return
    chat = await owner.leavable_chat(app, chat_id)
    if chat is None:
        await _toast(app, query, "unknown chat")
        await _clear_buttons(app, query)
        return
    title = owner.display_title(chat, app.owner_id)
    await _toast(app, query)
    await owner.record_event(app, f"{who} tapped Leave on {title} (asked to confirm)")
    await _replace_with_prompt(app, query, f"Leave {title}? Friends will see Dom leave.", InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Yes, leave", callback_data=f"leaveyes:{chat['chat_id']}"),
        InlineKeyboardButton(text="Cancel", callback_data="status:refresh"),
    ]]))


async def _handle_preset(app: App, query: CallbackQuery, action: str, data: str) -> None:
    owner_id = app.owner_id
    if (
        owner_id is None or query.from_user.is_bot or query.from_user.id != owner_id
        or query.message is None or query.message.chat.id != owner_id or query.message.chat.type != "private"
    ):
        await _toast(app, query, "not allowed")
        return
    raw_id, _, name = data.partition(":")
    if raw_id == "all":
        if action == "preset":
            await _toast(app, query)
            await _clear_buttons(app, query)
            await owner.choose_preset(app, None)
            return
        text = await owner.set_global_preset(app, name, _person(query.from_user.full_name))
        await _toast(app, query, None if text else "preset unavailable")
        await _clear_buttons(app, query)
        if text:
            await _send(app, owner_id, text)
        return
    chat = await owner.approved_chat(app, raw_id)
    if chat is None:
        await _toast(app, query, "unknown chat")
        await _clear_buttons(app, query)
        return
    if action == "preset":
        await _toast(app, query)
        await _clear_buttons(app, query)
        await owner.choose_preset(app, chat)
        return

    text = await owner.set_preset(app, chat, name)
    if text is None:
        await _toast(app, query, "preset or chat unavailable")
        await _clear_buttons(app, query)
        return
    await _toast(app, query)
    await _clear_buttons(app, query)
    await _send(app, owner_id, text)


def _item_id(raw: str) -> int | None:
    if raw.isascii() and raw.isdecimal() and len(raw) <= 19:
        number = int(raw)
        if 0 < number < 2**63:
            return number
    return None


async def _settle_confirm(app: App, query: CallbackQuery, label: str) -> None:
    if query.message is None:
        return
    markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label, callback_data="noop")]])
    try:
        await retry_telegram(
            lambda: app.bot.edit_message_reply_markup(
                chat_id=query.message.chat.id, message_id=query.message.message_id,
                reply_markup=markup,
            ),
            sleep=app.sleep,
        )
    except (TelegramBadRequest, TelegramRetryAfter):  # the delete is done either way; a second tap answers "stale"
        log.info("could not settle confirmation buttons in chat %s", query.message.chat.id)


async def _confirm_delete_plugin(app: App, name: str, expected_hash: str | None = None) -> str | None:
    from dom.plugins.manifest import validate_name

    try:
        validate_name(name)
    except ValueError:
        return "Unknown plugin"
    row = next((r for r in await app.plugins.listing() if r["name"] == name), None)
    if row is None:
        return "Unknown plugin"
    if expected_hash is not None and not hash_matches(row["hash"], expected_hash):
        return STALE_MESSAGE
    digest = row["hash"][:16]
    await owner.send_delete_confirm(
        app,
        f"Delete plugin {name}? Its files and database state are moved to the deletion archive before removal.",
        f"plugin:delyes:{name}:{digest}", f"plugin:delno:{name}",
    )
    return None


async def _confirm_delete_skill(app: App, name: str, expected_hash: str | None = None) -> str | None:
    from dom import skills

    try:
        skills._validate_name(name)
        live_hash = await asyncio.to_thread(skills.skill_hash, app.home, name)
    except (ValueError, FileNotFoundError):
        return f"Skill {name} not found."
    if expected_hash is not None and not hash_matches(live_hash, expected_hash):
        return STALE_MESSAGE
    yes_data = await owner.skill_callback(app, "delyes", name, live_hash)
    no_data = await owner.skill_callback(app, "delno", name)
    await owner.send_delete_confirm(
        app,
        f"Delete skill {name}? Its files are moved to the deletion archive before removal.",
        yes_data, no_data,
    )
    return None


async def _confirm_delete_reminder(app: App, reminder_id: int, expected_stamp: str | None = None) -> str | None:
    row = await app.store.get_reminder(app.owner_id, reminder_id)
    if row is None:
        return "That reminder is gone."
    if expected_stamp is not None and not stamp_matches(row["created_at"], expected_stamp):
        return STALE_MESSAGE
    token, ref = stamp_token(row["created_at"]), row["public_id"]
    tz = ZoneInfo(app.config.timezone)
    due = owner.reminder_time(datetime.fromisoformat(row["due_at"]).astimezone(tz), app.dispatch.now().astimezone(tz))
    preview = shorten(" ".join(row["text"].split()), 130)
    await owner.send_delete_confirm(
        app, f"Delete reminder ‘{preview}’ ({due})? A copy is saved to the deletion archive.",
        f"rem:delyes:{ref}:{token}", f"rem:delno:{ref}",
    )
    return None


async def _confirm_delete_desktop_task(app: App, task_id: int, expected_stamp: str | None = None) -> str | None:
    row = await app.store.get_desktop_task(app.owner_id, task_id) if app.owner_id is not None else None
    if row is None:
        return "That desktop task is gone."
    if row["status"] in ("queued", "running", "waiting_owner"):
        return f"Cannot delete that desktop task while it is {row['status'].replace('_', ' ')}."
    if expected_stamp is not None and not stamp_matches(row["created_at"], expected_stamp):
        return STALE_MESSAGE
    token, ref = stamp_token(row["created_at"]), row["public_id"]
    brief = shorten(" ".join(row["brief"].split()), 120)
    await owner.send_delete_confirm(
        app, f"Delete desktop task ‘{brief}’? Its record and attachments are moved to the deletion archive.",
        f"desktop:delyes:{ref}:{token}", f"desktop:delno:{ref}",
    )
    return None


async def _confirm_delete_own_task(app: App, task_id: int, expected_stamp: str | None = None) -> str | None:
    row = await app.store.get_self_task(task_id)
    if row is None:
        return "That task is gone."
    if row["status"] in ("planned", "running"):
        return f"Cannot delete that task while it is {row['status']}."
    if expected_stamp is not None and not stamp_matches(row["announced_at"], expected_stamp):
        return STALE_MESSAGE
    token, ref = stamp_token(row["announced_at"]), row["public_id"]
    goal = shorten(" ".join(row["goal"].split()), 120)
    await owner.send_delete_confirm(
        app, f"Delete self-directed task ‘{goal}’ and its screenshots? They are moved to the deletion archive.",
        f"own:delyes:{ref}:{token}", f"own:delno:{ref}",
    )
    return None


async def _confirm_delete_proposal(app: App, proposal_id: int, expected_stamp: str | None = None) -> str | None:
    row = await app.store.get_proposal(proposal_id)
    if row is None:
        return "That proposal is gone."
    if row["status"] == "pending":
        return "That proposal is still pending. Approve or reject it before deleting."
    if expected_stamp is not None and not stamp_matches(row["created_at"], expected_stamp):
        return STALE_MESSAGE
    token, ref = stamp_token(row["created_at"]), row["public_id"]
    title = shorten(row["title"], 120)
    await owner.send_delete_confirm(
        app, f"Delete settled proposal ‘{title}’? A copy is saved to the deletion archive.",
        f"prop:delyes:{ref}:{token}", f"prop:delno:{ref}",
    )
    return None


async def _send_job_preview(app: App, proposal_id: int, *, reply_to: int | None) -> None:
    owner_id = app.owner_id
    if owner_id is None:
        return
    row = await app.store.get_proposal(proposal_id)
    if row is None or row["kind"] != "job" or row["status"] != "pending":
        return
    ref = row["public_id"]
    try:
        result = await app.proposals.preview_job(proposal_id)
    except Exception as exc:
        log.warning("job proposal preview %s failed (%s)", ref, type(exc).__name__)
        result = {"state": "failed", "text": None, "cost": 0.0, "detail": "preview failed"}
    state = result["state"]
    cost = float(result.get("cost") or 0.0)
    cost_note = f"≈ ${cost:.3f}" if 0 < cost < 0.01 else f"≈ ${cost:.2f}"
    reply_kw = {"reply_parameters": ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)} if reply_to else {}
    path = f"/app/waiting?proposal={ref}"
    if state == "preview" and result.get("text"):
        lines = [line for line in str(result["text"]).splitlines() if line.strip()] or [str(result["text"])]
        await send_notice(
            app, owner_id, f"Preview: {row['title']}", lines,
            path=path, tag=f"Preview only · not sent · {cost_note}",
            max_lines=30, line_limit=1500, disable_notification=True, **reply_kw,
        )
    elif state == "nothing":
        await send_notice(
            app, owner_id, f"Preview: nothing to send for {row['title']}",
            ["The job returned no_response for today's results."],
            path=path, tag=f"Preview only · {cost_note}", disable_notification=True, **reply_kw,
        )
    else:
        await send_notice(
            app, owner_id, f"Preview {state}: {row['title']}",
            [str(result.get("detail") or f"Preview ended with {state}.")],
            path=path, tag="Preview only", disable_notification=True, **reply_kw,
        )


async def _make_reminder_job(app: App, proposal_id: int) -> None:
    """Turn a reminder card into a job card (one drafting call) and show the new card."""
    try:
        job_ref, _ = await app.proposals.convert_reminder_to_job(proposal_id)
        row = await app.store.get_proposal(await app.store.resolve("p", job_ref))
        await app.proposals.send(row, full=True)
    except (LookupError, ValueError) as exc:
        await send_notice(app, app.owner_id, "No job card was made", [str(exc)])
    except Exception as exc:
        log.warning("could not turn reminder proposal %s into a job (%s)", proposal_id, type(exc).__name__)


async def _handle_proposal(app: App, query: CallbackQuery, data: str) -> None:
    action, _, payload = data.partition(":")
    if action == "all":
        # A list from before revisions names an id range; a list too old for its revisions to be kept names nothing.
        # Either way nothing is approved: the owner gets the list as it stands now.
        issued = await owner.issued_page(app, payload) if ":" not in payload else None
        if issued is None:
            await _toast(app, query, OUT_OF_DATE)
            await _clear_buttons(app, query)
            await owner.show_proposals(app)
            return
        outcome = await owner.approve_proposal_page(app, issued)
        await _toast(app, query, outcome)
        await _settle_button(app, query, "already handled")
        return
    raw_id, _, token = payload.partition(":")
    proposal_id = _item_id(raw_id) if action == "page" else await app.store.resolve("p", raw_id)  # a page number is no id
    if proposal_id is None:
        await _toast(app, query, OUT_OF_DATE)
        return
    if action in ("yes", "no"):
        # `token` is the revision the card was sent with; a card from before revisions has none and is reviewed again.
        outcome = await app.proposals.decide(proposal_id, action == "yes", revision=token or None)
        await _toast(app, query, outcome.message)
        if outcome.approval == "changed":  # nothing was decided: the current version, with buttons that name it
            if (row := await app.store.get_proposal(proposal_id)) is not None and row["status"] == "pending":
                await _mark_changed(app, query, raw_id)
                await app.proposals.send(row, full=True)
            return
        settled = {"approved": "Approved", "rejected": "Rejected", "handled": "already handled", "expired": "Expired"}
        await _settle_button(app, query, settled.get(outcome.approval, outcome.message), delivery=outcome.delivery)
    elif action == "job" and not token:
        row = await app.store.get_proposal(proposal_id)
        if row is None or row["status"] != "pending" or row["kind"] != "reminder":
            await _toast(app, query, "already handled")
            await _settle_button(app, query, "already handled")
            return
        if not app.config.jobs.enabled:
            await _toast(app, query, "Scheduled jobs are off.")
            return
        await _toast(app, query, "Making a job card…")
        app.dispatch._spawn(_make_reminder_job(app, proposal_id))
    elif action == "preview" and not token:
        row = await app.store.get_proposal(proposal_id)
        if row is None or row["status"] != "pending" or row["kind"] != "job":
            await _toast(app, query, "already handled")
            await _settle_button(app, query, "already handled")
            return
        if not app.config.jobs.enabled:
            await _toast(app, query, "Scheduled jobs are off.")
            return
        await _toast(app, query, "Running preview…")
        reply_to = query.message.message_id if query.message is not None else None
        app.dispatch._spawn(_send_job_preview(app, proposal_id, reply_to=reply_to))
    elif action == "secret" and token.isdigit():  # a plugin card's Save button: the secure card for one secret it uses
        row = await app.store.get_proposal(proposal_id)
        names = json.loads(row["body_json"]).get("secrets") or [] if row is not None and row["kind"] == "plugin" else []
        if row is None or row["status"] != "pending" or int(token) >= len(names):
            await _toast(app, query, "already handled")
            return
        from dom.plugins import secrets as plugin_secrets

        try:
            created = await plugin_secrets.ask_for(app, json.loads(row["body_json"])["name"], names[int(token)])
        except ValueError as error:
            await _toast(app, query, str(error))
            return
        await _toast(app, query, "The secure card is in your DM." if created["card_sent"] else
                     "The secure entry waits on the dashboard's Waiting page.")
    elif action == "page" and not token:
        await _toast(app, query)
        await _clear_buttons(app, query)
        await owner.show_proposals(app, proposal_id)
        await owner.record_event(app, "Paged through pending proposals")
    elif action == "show" and not token:
        row = next((row for row in await app.proposals.pending() if row["id"] == proposal_id), None)
        await _toast(app, query, None if row else "already handled")
        if row:
            await app.proposals.send(row, full=True)
            await owner.record_event(app, f"Viewed proposal #{await app.store.public_id('p', proposal_id)}")
        else:
            await _settle_button(app, query, "already handled")
    elif action == "del":
        error = await _confirm_delete_proposal(app, proposal_id, token or None)
        await _toast(app, query, error)
    elif action == "delyes":
        ok, message = await app.proposals.delete(proposal_id, token)
        await _toast(app, query, "Deleted proposal." if ok else message)
        if ok:
            await _settle_confirm(app, query, "Deleted")
    elif action == "delno":
        await _toast(app, query, "Cancelled")
        await _settle_confirm(app, query, "Cancelled")


async def handle_callback(app: App, query: CallbackQuery) -> None:
    action, _, raw_chat_id = (query.data or "").partition(":")
    if action == "noop":  # a button that only shows how something was settled
        await _toast(app, query)
        return
    if action == "card" and raw_chat_id == "close":
        if app.owner_id is None or query.from_user.is_bot or query.from_user.id != app.owner_id:
            await _toast(app, query, "not allowed")
            return
        await _toast(app, query)
        await _close_card(app, query)
        return
    if action in ("preset", "presetset"):
        await _handle_preset(app, query, action, raw_chat_id)
        return
    if action in _OVERRIDES:
        await _handle_override(app, query, action, raw_chat_id)
        return
    if action in ("leave", "leaveyes", "status"):
        await _handle_leave(app, query, action, raw_chat_id)
        return
    owner_id = app.owner_id
    if owner_id is None or query.from_user.id != owner_id:
        return
    if action == preferred_name.CALLBACK:  # a confirm card for a preferred name (dom/preferred_name.py)
        if query.from_user.is_bot or query.message is None:
            return
        decision, _, token = raw_chat_id.partition(":")
        if decision in ("yes", "no") and token:
            text, settled = await app.name_cards.tap(
                token, decision == "yes", user_id=query.from_user.id, chat_id=query.message.chat.id,
                chat_type=query.message.chat.type, message_id=query.message.message_id,
            )
            await _toast(app, query, text)
            if settled is not None:
                await _settle_confirm(app, query, settled)
        return
    if action == "pac":
        if (
            query.from_user.is_bot or query.message is None
            or query.message.chat.id != owner_id or query.message.chat.type != "private"
        ):
            return
        await _toast(app, query, await app.active_context.notes.callback(raw_chat_id, query.message.message_id))
        return
    if action == "escalation":
        if (not query.from_user.is_bot and query.message is not None
                and query.message.chat.id == owner_id and query.message.chat.type == "private"):
            decision, _, token = raw_chat_id.partition(":")
            if decision in ("switch", "keep", "retry", "dismiss"):
                outcome = app.dispatch.escalation.choose(token, decision, owner_id, query.message.message_id)
                await _toast(app, query, outcome)
        return
    if action in {"t3send", "t3cancel", "t3reconnect", "t3update", "t3skip"}:
        if (app.t3 is not None and not query.from_user.is_bot and query.message is not None
                and query.message.chat.id == owner_id and query.message.chat.type == "private"):
            await _toast(app, query)
            await app.t3.callback(owner_id, action, raw_chat_id)
        return
    if action == "dperm":
        if (
            query.from_user.is_bot or query.message is None
            or query.message.chat.id != owner_id or query.message.chat.type != "private"
        ):
            return
        decision, _, payload = raw_chat_id.partition(":")
        raw_id, _, token = payload.partition(":")
        request_id = _item_id(raw_id)
        if request_id is not None and decision in ("once", "always", "session", "invites", "reject") and token:
            ok, label = await app.desktop_permissions.decide(request_id, decision, via="telegram", token=token)
            await _toast(app, query, label if ok or isinstance(label, Refusal) else "already handled")
        return
    if action == REVOKE_CALLBACK:  # Revoke day pass, on a notice in the owner DM
        if (
            query.from_user.is_bot or query.message is None
            or query.message.chat.id != owner_id or query.message.chat.type != "private"
        ):
            return
        decision, _, raw_id = raw_chat_id.partition(":")
        number = _item_id(raw_id.removeprefix("-"))  # Telegram gives groups negative ids and private chats positive
        chat_id = None if number is None else -number if raw_id.startswith("-") else number
        if decision == "revoke" and chat_id is not None:
            had = await app.guest_desktop.revoke_pass(chat_id)
            await _toast(app, query, "Day pass revoked" if had else "It already ended")
            await _settle_confirm(app, query, "Day pass revoked" if had else "Day pass ended")
        return
    if action == "sreq":
        if (
            query.from_user.is_bot or query.message is None
            or query.message.chat.id != owner_id or query.message.chat.type != "private"
        ):
            return
        subaction, _, raw_id = raw_chat_id.partition(":")
        request_id = await app.store.resolve("k", raw_id)
        if subaction == "cancel":
            if request_id is None:
                await _toast(app, query, OUT_OF_DATE)
                return
            cancelled = await app.secret_requests.cancel(request_id=request_id)
            await _toast(app, query, "Cancelled" if cancelled else "already handled")
        return
    if action == DOCTOR_CALLBACK:
        if (
            query.from_user.is_bot or query.message is None
            or query.message.chat.id != owner_id or query.message.chat.type != "private"
        ):
            return
        choice, _, raw_id = raw_chat_id.partition(":")
        finding_id = _item_id(raw_id)
        if finding_id is not None:
            await _toast(app, query, await app.memory_doctor.answer(finding_id, choice, query.message.message_id))
        return
    if action == STARTED_CALLBACK:  # Good or Not this, under a message Dom started in the owner's DM
        if (
            query.from_user.is_bot or query.message is None
            or query.message.chat.id != owner_id or query.message.chat.type != "private"
        ):
            return
        verdict, _, raw_id = raw_chat_id.partition(":")
        started_id = _item_id(raw_id)
        if verdict in STARTED_VERDICTS and started_id is not None:
            _, said = await app.started.rate(started_id, verdict)
            await _toast(app, query, said)
        return
    if action == "undo":
        if (
            query.from_user.is_bot or query.message is None
            or query.message.chat.id != owner_id or query.message.chat.type != "private"
        ):
            return
        subaction, _, raw_id = raw_chat_id.partition(":")
        item_id = _item_id(raw_id)
        if subaction == "cancel" and item_id is not None:
            await _toast(app, query, await app.dispatch.cross_chat.cancel_send(item_id))
        elif subaction == "unsend" and item_id is not None:
            await _toast(app, query, await app.dispatch.cross_chat.unsend(item_id, query.message.message_id))
        elif subaction == "dont":
            raw_item, _, choice = raw_id.partition(":")
            if (dont_id := _item_id(raw_item)) is not None:
                await _toast(app, query, await app.dispatch.cross_chat.dont(dont_id, query.message.message_id, choice or None))
        return
    if action == "desktop":
        if (
            query.from_user.is_bot or query.message is None
            or query.message.chat.id != owner_id or query.message.chat.type != "private"
        ):
            return
        decision, _, payload = raw_chat_id.partition(":")
        raw_id, _, rest = payload.partition(":")
        task_id = await app.store.resolve("d", raw_id)
        if task_id is None:
            await _toast(app, query, OUT_OF_DATE)
        else:
            if decision == "cancel" and not rest and app.desktop_worker is not None:
                changed = await app.desktop_worker.cancel(owner_id, task_id)
                await _toast(app, query, "Cancelled" if changed else "already handled")
                await _clear_buttons(app, query)
            elif decision == "done" and app.desktop_worker is not None and (steps := _item_id(rest)) is not None:
                changed = await app.desktop_worker.resume(owner_id, task_id, steps)
                await _toast(app, query, "Resumed" if changed else "already handled")
            elif decision in ("more", "wrap") and app.desktop_worker is not None and rest:
                changed = await app.desktop_worker.extend(owner_id, task_id, rest, decision == "more")
                await _toast(app, query, ("Keeping going" if decision == "more" else "Wrapping up") if changed else "already handled")
            elif decision == "again" and not rest:
                from dom.plugins.tools import TRY_AGAIN_GONE, try_again

                started, message = await try_again(app, task_id)
                await _toast(app, query, message)
                if started:
                    await _settle_confirm(app, query, "Started again")
                elif message in TRY_AGAIN_GONE:  # an old button: it goes, rather than offer what can't happen
                    await _settle_confirm(app, query, "No longer applies")
            elif decision == "del":
                error = await _confirm_delete_desktop_task(app, task_id, rest or None)
                await _toast(app, query, error)
            elif decision == "delyes":
                ok, message = await owner.delete_desktop_task(app, task_id, rest)
                await _toast(app, query, "Deleted desktop task." if ok else message)
                if ok:
                    await _settle_confirm(app, query, "Deleted")
            elif decision == "delno":
                await _toast(app, query, "Cancelled")
                await _settle_confirm(app, query, "Cancelled")
        return
    if action == "notice":
        if (
            query.from_user.is_bot or query.message is None
            or query.message.chat.id != owner_id or query.message.chat.type != "private"
        ):
            return
        decision, _, raw_id = raw_chat_id.partition(":")
        item_id = await app.store.resolve("n", raw_id)
        if item_id is None:
            await _toast(app, query, OUT_OF_DATE)
        elif decision in ("do", "no", "never"):
            accept = decision == "do"
            row = await app.store.get_noticing(item_id)
            pitch = row is not None and row["kind"] == "plugin"
            if decision == "never":
                ok, message, after = await app.noticings.decline(item_id, settle_telegram=False)
            else:
                ok, message, after = await app.noticings.decide(item_id, accept=accept, settle_telegram=False)
            if not ok and after is not None and after["status"] == "pending":  # nothing started yet: the card stays
                await _toast(app, query, message)
                return
            await _toast(app, query, message if ok else "already handled")
            if ok:
                done = {"never": "Not that", "no": "Not now", "do": "✅ Build it" if pitch else "✅ Let's do it"}
                await _settle_confirm(app, query, done[decision])
            else:
                await _settle_confirm(app, query, "Already handled")
        return
    if action == "own":
        if (
            query.from_user.is_bot or query.message is None
            or query.message.chat.id != owner_id or query.message.chat.type != "private"
        ):
            return
        decision, _, payload = raw_chat_id.partition(":")
        raw_id, _, token = payload.partition(":")
        item_id = await app.store.resolve("s", raw_id)
        if item_id is None:
            await _toast(app, query, OUT_OF_DATE)
        else:
            if decision == "cancel" and not token:
                changed = await app.self_work.cancel(item_id)
                await _toast(app, query, "Cancelled" if changed else "already handled")
                await _clear_buttons(app, query)
            elif decision == "del":
                error = await _confirm_delete_own_task(app, item_id, token or None)
                await _toast(app, query, error)
            elif decision == "delyes":
                ok, message = await app.self_work.delete(item_id, token)
                await _toast(app, query, "Deleted self-directed task." if ok else message)
                if ok:
                    await _settle_confirm(app, query, "Deleted")
            elif decision == "delno":
                await _toast(app, query, "Cancelled")
                await _settle_confirm(app, query, "Cancelled")
        return
    if action in ("prop", "plugin", "skill"):
        if (
            query.from_user.is_bot or query.message is None or query.message.chat.id != owner_id
            or query.message.chat.type != "private"
        ):
            return
        if action == "prop":
            await _handle_proposal(app, query, raw_chat_id)
        elif action == "skill":
            decision, _, payload = raw_chat_id.partition(":")
            resolved = await owner.resolve_skill_callback(app, payload)
            if decision == "delno":
                await _toast(app, query, "Cancelled")
                await _settle_confirm(app, query, "Cancelled")
            elif resolved is None:
                await _toast(app, query, "Unknown skill")
            else:
                name, digest = resolved
                if decision == "retire":
                    _, message = await owner.retire_skill(app, name)
                    await _toast(app, query, message)
                    await _clear_buttons(app, query)
                elif decision == "restore":
                    _, message = await owner.restore_skill(app, name)
                    await _toast(app, query, message)
                    await _clear_buttons(app, query)
                elif decision == "del":
                    error = await _confirm_delete_skill(app, name, digest or None)
                    await _toast(app, query, error)
                elif decision == "delyes":
                    ok, message = await owner.delete_skill(app, name, digest)
                    await _toast(app, query, message)
                    if ok:
                        await _settle_confirm(app, query, f"Deleted {name}")
        elif raw_chat_id.startswith("disable:"):
            await _toast(app, query, await owner.disable_plugin(app, raw_chat_id.removeprefix("disable:")))
            await _clear_buttons(app, query)
        elif raw_chat_id.startswith("del:"):
            name, _, digest = raw_chat_id.removeprefix("del:").partition(":")
            error = await _confirm_delete_plugin(app, name, digest or None)
            await _toast(app, query, error)
        elif raw_chat_id.startswith("delyes:"):
            name, _, digest = raw_chat_id.removeprefix("delyes:").partition(":")
            outcome = await owner.delete_plugin(app, name, digest)
            await _toast(app, query, outcome)
            if outcome == "Deleted":
                await _settle_confirm(app, query, f"Deleted {name}")
        elif raw_chat_id.startswith("delno:"):
            await _toast(app, query, "Cancelled")
            await _settle_confirm(app, query, "Cancelled")
        return
    if action == "update":
        if (
            query.from_user.is_bot or query.message is None or query.message.chat.id != owner_id
            or query.message.chat.type != "private"
        ):
            return
        decision, _, nonce = raw_chat_id.partition(":")
        if decision in ("go", "no"):
            await _toast(app, query, await owner.decide_update(app, decision, nonce))
            await _clear_buttons(app, query)
        return
    if action == "rem":
        decision, _, payload = raw_chat_id.partition(":")
        raw_id, _, token = payload.partition(":")
        if (
            query.from_user.is_bot or query.message is None
            or query.message.chat.id != owner_id or query.message.chat.type != "private"
        ):
            return
        item_id = await app.store.resolve("r", raw_id)
        if item_id is None:
            await _toast(app, query, OUT_OF_DATE)
            return
        if decision == "cancel" and not token:
            changed = await app.dispatch.reminders.cancel(item_id)
            outcome = "Cancelled" if changed else "already handled"
            await _toast(app, query, outcome)
            await _settle_button(app, query, outcome)
        elif decision == "del":
            error = await _confirm_delete_reminder(app, item_id, token or None)
            await _toast(app, query, error)
        elif decision == "delyes":
            ok, message = await app.dispatch.reminders.delete(item_id, token)
            await _toast(app, query, "Deleted reminder." if ok else message)
            if ok:
                await _settle_confirm(app, query, "Deleted")
        elif decision == "delno":
            await _toast(app, query, "Cancelled")
            await _settle_confirm(app, query, "Cancelled")
        return
    try:
        chat_id = int(raw_chat_id)
    except ValueError:
        return
    if action not in owner.PENDING_DECISIONS:
        return
    chat, label = await owner.decide_pending_chat(app, chat_id, action, _person(query.from_user.full_name))
    await _toast(app, query, label)  # a tap from before a restart is too old to answer, but the card still updates
    if chat is not None and query.message is not None:
        await edit_text(
            app.bot, query.message.chat.id, query.message.message_id, f"{label}: {chat['title'] or chat_id}",
            sleep=app.sleep, literal=True,
        )
    elif chat is None:
        await _clear_buttons(app, query)


UPGRADE_CHECK_TRIES = 3


async def _upgraded_to(app: App, chat_id: int) -> int | None:
    """The supergroup a basic group became, as Telegram answers for the old id; None if it did not, or if Telegram
    could not say after a few tries (the store then keeps the group's status for an upgrade that follows)."""
    for attempt in range(UPGRADE_CHECK_TRIES):
        try:
            await app.bot.get_chat(chat_id, request_timeout=5)
            return None
        except TelegramMigrateToChat as exc:
            return exc.migrate_to_chat_id
        except (TelegramForbiddenError, TelegramBadRequest, TelegramNotFound):
            return None  # removed: Telegram answered for the old id itself
        except TelegramRetryAfter as exc:
            wait = min(exc.retry_after, 5)
        except (TelegramNetworkError, TelegramServerError, TimeoutError) as exc:
            log.info("chat %s: could not ask Telegram about an upgrade (%s)", chat_id, type(exc).__name__)
            wait = 1 + attempt
        except Exception:
            log.exception("chat %s: could not ask Telegram about an upgrade", chat_id)
            return None
        if attempt + 1 < UPGRADE_CHECK_TRIES:
            await app.sleep(wait)
    return None


async def _note_removed(app: App, update: ChatMemberUpdated, owner_id: int) -> None:
    """Dom is no longer in a group it knew: stop listening to it and tell the owner once."""
    chat = next((c for c in await app.store.list_chats() if c["chat_id"] == str(update.chat.id)), None)
    if chat is None or chat["authorization_status"] not in owner.LEAVABLE:  # unknown, already left, or blocked
        return
    if update.chat.type == "group" and (new_chat_id := await _upgraded_to(app, update.chat.id)) is not None:
        # The old group's "left" can arrive before the upgrade's own service message: carry the group over instead.
        await app.dispatch.migrate_chat(update.chat.id, new_chat_id, title=update.chat.title or "")
        return
    await app.store.set_chat_auth_status(chat["chat_id"], "left")
    title = update.chat.title or chat["title"] or chat["chat_id"]
    own_choice = update.new_chat_member.status == "left" and update.from_user.id == app.bot_id
    await _send(app, owner_id, f"Dom left {title}" if own_choice else f"Dom was removed from {title}", literal=True)


async def handle_my_chat_member(app: App, update: ChatMemberUpdated) -> None:
    """Dom was added to a group (it starts pending and the owner is asked) or removed from one (it is `left`)."""
    owner_id = app.owner_id
    if update.chat.type not in ("group", "supergroup") or owner_id is None:
        return
    status = update.new_chat_member.status
    app.dispatch.note_admin(update.chat.id, status in ("administrator", "creator"))
    if status in ("left", "kicked"):
        await _note_removed(app, update, owner_id)
        return
    if status not in ("member", "administrator"):
        return
    await app.store.set_chat_reachable(update.chat.id, True)
    inviter = f"@{update.from_user.username}" if update.from_user.username else update.from_user.full_name
    if (await app.store.get_chat_auth_status(update.chat.id))["authorization_status"] in ("left", "ignored"):
        await app.store.set_chat_auth_status(update.chat.id, "pending_approval", approval_prompt_sent=False)
    await gate.request_approval(
        app.bot, app.store, owner_id, update.chat.id, update.chat.title or str(update.chat.id), "group", inviter,
        sleep=app.sleep,
    )


def build_router(app: App) -> Router:
    router = Router()

    @router.message()
    async def on_message(message: Message) -> None:
        await handle_message(app, message)

    @router.edited_message()
    async def on_edited(message: Message) -> None:
        await handle_edited_message(app, message)

    # Every button goes to handle_callback, which checks the sender and ignores unknown data.
    # A prefix list here once dropped /preset and plugin buttons without any error.
    @router.callback_query()
    async def on_callback(query: CallbackQuery) -> None:
        await handle_callback(app, query)

    @router.my_chat_member()
    async def on_my_chat_member(update: ChatMemberUpdated) -> None:
        await handle_my_chat_member(app, update)

    return router
