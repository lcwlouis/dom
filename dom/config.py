"""Instance configuration: ``DOM_HOME/config.toml`` plus secrets from ``.env``."""

from __future__ import annotations

import copy
from contextlib import contextmanager

import fcntl
import ipaddress
import logging
import os
import re
import stat
import tempfile
import threading
import tomllib
from collections.abc import Iterable, Iterator
from importlib import resources
from pathlib import Path
from typing import Annotated, Literal, get_args
from urllib.parse import urlsplit, urlunsplit

import httpx

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


SearchProvider = Literal["searxng", "openrouter", "deepseek", "tavily", "firecrawl"]
SEARCH_PROVIDERS = get_args(SearchProvider)

ModelRole = Literal["chat", "media", "drafting", "search", "escalation", "embedding"]
# Roles edited by Settings → Models: every routed role. Embedding serves meaning search (dom/knowledge.py). The backup
# chat role of earlier versions ([models.fallback]) is read as chat's own fallbacks by fold_legacy_fallback, which
# Config's `models` validator runs on every load and the dashboard's writer (dom.web.model_settings.set_role) on save.
MODEL_ROLES = get_args(ModelRole)
MODEL_ROUTE_ROLES = MODEL_ROLES
# Endpoints that may list fallbacks: every routed role, and triage (the Decisions API), which tries its own in order.
FALLBACK_ROLES = (*MODEL_ROUTE_ROLES, "triage")

# The kinds of paid work a monthly limit can cover (dom/usage.py maps each usage kind to one).
SpendArea = Literal["chat", "media", "search", "desktop", "memory"]
SPEND_AREAS = get_args(SpendArea)

# How firmly the outbound leak check holds a message back. Jev scores a message 0-3 against four anchors: 0 nothing
# private, 1 a vague allusion, 2 reveals a private fact, 3 reveals several or sensitive facts. A message is held when its
# score reaches the cutoff. Standard (1.2) sits just past "a vague allusion", the cutoff before levels existed. Strict
# (0.7) holds from a little more than "nothing private", so a hint is enough. Relaxed (2.0) holds only what reveals a
# private fact, so allusions and innocent mentions pass.
LeakScan = Literal["strict", "standard", "relaxed", "off"]
LEAK_SCAN_CUTOFFS = {"strict": 0.7, "standard": 1.5, "relaxed": 2.0}
LEAK_LEVEL_TOLERANCE = 0.1  # a legacy `leak_threshold` this close to a level's cutoff is shown as that level

# The service a saved provider talks to: any OpenAI-compatible endpoint, OpenRouter, Google Gemini (direct, for media)
# or a search service.
ProviderKind = Literal["openai", "openrouter", "anthropic", "gemini", "searxng", "deepseek", "tavily", "firecrawl"]

# What a saved provider is for (owner decision E70): chat completions (the model roles), studio media (the cloud
# backups), OpenRouter's Decisions API (triage) or web search. One service can be saved once per type, each with
# its own key variable.
ProviderType = Literal["chat", "media", "decisions", "search"]
SEARCH_KINDS = ("searxng", "deepseek", "tavily", "firecrawl")
TYPE_KINDS: dict[str, tuple[str, ...]] = {
    "chat": ("openai", "openrouter", "anthropic"),
    "media": ("openrouter", "gemini"),
    "decisions": ("openrouter",),
    "search": SEARCH_KINDS,
}
# A media provider's address is fixed by its service: the studio's cloud backups call these (StudioFallback.base_url).
MEDIA_BASE_URLS = {"openrouter": "https://openrouter.ai/api/v1", "gemini": "https://generativelanguage.googleapis.com/v1beta"}


def default_type(kind: str) -> ProviderType:
    """The type of a provider table that names none: search for the search services, else chat."""
    return "search" if kind in SEARCH_KINDS else "chat"

# A provider reports its own effort names (low, medium, high, and more); config.toml takes any one lowercase word.
EFFORT_PATTERN = r"^[a-z][a-z0-9_-]{0,23}$"
PROVIDER_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}$"


def deepseek_chat_host(host: str | None) -> bool:
    return bool(host and host.rstrip(".").lower() == "api.deepseek.com")


# DeepSeek's own API: thinking stays off unless a route asks for one of these levels (api-docs.deepseek.com/guides/thinking_mode).
DEEPSEEK_EFFORTS = ("low", "high", "max")
# Jev picks the level per turn (dom.effort). Only the chat route and its fallbacks take it, and it is their default.
AUTO_EFFORT = "auto"
AUTO_EFFORT_ERROR = 'reasoning_effort = "auto" is for models.chat and its fallbacks only.'
DEEPSEEK_EFFORT_ERROR = "Direct DeepSeek takes a low, high or max reasoning effort, or none to keep thinking off."


class TruncatedToolCallsError(httpx.RemoteProtocolError, ValueError):
    """A provider stopped early (e.g. token limit or content filter) while emitting tool calls."""

# What OpenRouter may do with a studio backup's request (its provider routing preferences). zdr routes only to
# zero-data-retention endpoints; no_training excludes endpoints that may train on or sell the data
# (data_collection "deny") but allows ones that keep it; any adds no preference. The account's own privacy settings
# apply on top: "ZDR endpoints only" there still refuses every non-ZDR endpoint. Only media backups take a policy:
# routes that carry chat content through OpenRouter always send zdr.
DataPolicy = Literal["zdr", "no_training", "any"]
DATA_POLICY_FIELD = (
    "OpenRouter data policy for this media backup: zdr (zero data retention, the default), no_training (providers that "
    "may keep but never train on the data) or any. Ignored by direct Gemini."
)
MEDIA_KEY_RULE = (
    "A studio backup needs its own key variable, such as OPENROUTER_MEDIA_API_KEY: {name} is also used by a model "
    "role or a saved provider. Use a separate variable for studio backups."
)
MEDIA_PROVIDER_KEY_RULE = (
    "A media provider needs its own key variable, such as OPENROUTER_MEDIA_API_KEY: {name} is also used by a model "
    "role or a chat or decisions provider. Use a separate variable for media."
)
MEDIA_ADDRESS_RULE = "A media provider uses its service's fixed address: {url}."


def routing_preferences(policy: DataPolicy) -> dict:
    """The `provider` preferences an OpenRouter request carries for a route's data policy."""
    if policy == "zdr":
        return {"zdr": True}
    if policy == "no_training":
        return {"data_collection": "deny"}
    return {}


class TuningPin(BaseModel):
    """Reply hints measured for one model (dom.tuning, `dom bench tailor`)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    catalogue: int = Field(description="Version of the hint catalogue the hints were measured with.")
    hints: tuple[Annotated[str, Field(pattern=r"^[a-z][a-z-]{0,39}$")], ...] = Field(
        min_length=1, max_length=2, description="One or two hint IDs from the catalogue.",
    )
    route: str = Field(pattern=r"^sha256:[0-9a-f]{64}$", description="Digest of the address, model and reasoning effort.")
    identity: str = Field(
        pattern=r"^sha256:[0-9a-f]{64}$", description="Digest of what the server's model list said it was serving.",
    )

    @field_validator("hints")
    @classmethod
    def _distinct(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("Name each hint once.")
        return value


class ProviderEndpoint(BaseModel):
    model_config = ConfigDict(frozen=True)

    base_url: str = Field(description="Provider API base URL, including its API version path.")
    model: str = Field(
        "",
        description="Provider model ID. Required for chat, media, drafting, escalation, embedding, triage and OpenRouter web search; leave empty for SearXNG, DeepSeek web search and Tavily.",
    )
    api_key_env: str | None = Field(None, description="Secret variable name. Leave unset for a compatible endpoint without authentication.")
    reasoning_effort: str | None = Field(
        None, pattern=EFFORT_PATTERN,
        description="Thinking effort sent to the provider, such as low, medium or high (any level the provider lists). "
        "Omit it to use the provider default. Higher effort takes longer and costs more. On models.chat and its "
        "fallbacks, auto (also what an omitted effort means there) lets Jev pick per message: thinking off for small "
        "talk, the model's lowest level for tools and lookups, more only for hard questions, and never more than the "
        "lowest level in groups.",
    )
    provider: SearchProvider | None = Field(
        None, description="Search provider for models.search: searxng, openrouter, deepseek or tavily.",
    )
    input: tuple[Literal["text", "image", "audio", "video"], ...] | None = Field(
        None, description="What this model accepts as input, for example [\"text\", \"image\"]. Omit it to use the "
        "provider's model list (OpenRouter lists each model's input types) or, for other OpenAI-compatible servers, a "
        "one-off test with a tiny generated image. Dom sends a photo, voice note or video to the model itself only when "
        "this says the model takes it; with nothing known the model is treated as text-only. Set it to override what "
        "the list or the test found.",
    )
    stream_draft_page: bool | None = Field(
        None, description="Send `draft_plugin.page` as JSON text on streamed local chat requests so buffering parsers "
        "(such as vLLM's Qwen parser) stream it incrementally. Unset infers from Qwen model metadata; set `true` to "
        "opt in for an opaque local alias such as `default`, or `false` to opt out. Ignored on hosted and non-chat routes.",
    )
    tuning: TuningPin | None = Field(
        None, description="Measured reply hints for this model, on models.chat and its fallbacks only, as printed by "
        "`dom bench tailor`; add it by hand. They apply only to normal replies, and only while the address, the model "
        "and what a server on your own network says it serves are unchanged. Otherwise, and on hosted endpoints, the "
        "request is the same as without it.",
    )

    @model_validator(mode="after")
    def _direct_deepseek_effort(self) -> ProviderEndpoint:
        if self.reasoning_effort is not None and self.reasoning_effort not in (*DEEPSEEK_EFFORTS, "none", AUTO_EFFORT):
            try:
                host = httpx.URL(self.base_url).host
            except httpx.InvalidURL:
                return self
            if deepseek_chat_host(host):
                raise ValueError(DEEPSEEK_EFFORT_ERROR)
        return self


class ModelEndpoint(ProviderEndpoint):
    fallbacks: tuple[ProviderEndpoint, ...] = Field((), description="Additional providers to try in order when this role's primary fails.")


class ProviderSetup(BaseModel):
    """A provider saved from the dashboard's Providers tab. Model roles and studio backups keep their own address and
    key variable, so routing never depends on this table; the dashboard uses it to offer each role the providers of
    its type and to fetch their model lists."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: ProviderKind = Field(
        "openai", description="The service: openai (any OpenAI-compatible endpoint), openrouter, gemini (direct Google "
        "Gemini, media only), searxng, deepseek or tavily.",
    )
    type: ProviderType = Field(
        "chat", description="What the provider is for: chat (model roles), media (studio cloud backups), decisions "
        "(triage) or search. Unset means search for the search services, else chat.",
    )
    base_url: str = Field(description="Provider API base URL, including its API version path.")
    api_key_env: str | None = Field(None, description="Secret variable name. Leave unset for an endpoint without authentication.")

    @model_validator(mode="before")
    @classmethod
    def _typed(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        if data.get("kind") == "jev":  # before v0.8.3 a decisions provider was its own kind, always OpenRouter's API
            data = {**data, "kind": "openrouter", "type": data.get("type", "decisions")}
        if "type" not in data:
            data = {**data, "type": default_type(data.get("kind", "openai"))}
        return data

    @model_validator(mode="after")
    def _kind_fits_type(self) -> ProviderSetup:
        if self.kind not in TYPE_KINDS[self.type]:
            raise ValueError(f"A {self.type} provider uses {' or '.join(TYPE_KINDS[self.type])}, not {self.kind}.")
        fixed = MEDIA_BASE_URLS.get(self.kind) if self.type == "media" else None
        if fixed and self.base_url.rstrip("/") != fixed:
            raise ValueError(MEDIA_ADDRESS_RULE.format(url=fixed))
        return self


class OpenersConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(False, description="Allow Dom to start conversations in the owner's DM.")
    groups: bool = Field(False, description="Allow Dom to start conversations in approved groups.")
    friends: bool = Field(False, description="Allow Dom to start conversations in approved friends' DMs.")
    max_per_day: int = Field(2, ge=0, description=(
        "Maximum number of openers per chat per day in the configured timezone. Outside your DM, openers also share "
        "`between_chats.daily_budget` with follow-ups: once the day's budget is spent, no chat gets another, whatever "
        "this says."
    ))


class AskFirstConfig(BaseModel):
    """Which switches mean Ask first rather than Off (dom/access.py reads it, and nothing else does). A capability set
    to Ask first keeps its own switch off, so a release that does not know this table, or code that reads the switch
    directly, sees Off, never Allow."""

    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(False, description=(
        "Rollout flag for Ask first. Off, every switch below is ignored and those capabilities are Off or Allow as "
        "their own switch says."
    ))
    openers_groups: bool = Field(False, description=(
        "With `openers.groups` off: Dom drafts his first message in an approved group and sends it only once you "
        "approve its card in your DM, within 2 hours and before anyone writes there. Text only."
    ))
    openers_friends: bool = Field(False, description=(
        "With `openers.friends` off: the same for approved friends' DMs."
    ))


PLAN_TIME = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")


class AssistantConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(
        False,
        description=(
            "Assistant mode, owner DM only: Dom keeps your day in view with a morning plan, an evening wrap-up and "
            "check-ins on reminders and goals. When off, the plans and check-ins stop. Assistant mode runs only in the owner's DM. "
            "Switch it with `/assistant on`, `/assistant off` and `/assistant status` in your DM, or in Settings → What Dom may do."
        ),
    )
    morning: str = Field(
        "08:00",
        description="Local time (24-hour `HH:MM`, in `timezone`) of the morning plan. Empty turns the morning plan off.",
    )
    evening: str = Field(
        "21:30",
        description="Local time (24-hour `HH:MM`, in `timezone`) of the evening wrap-up. Empty turns the wrap-up off.",
    )

    @field_validator("morning", "evening")
    @classmethod
    def _a_time_or_nothing(cls, value: str) -> str:
        if value and not PLAN_TIME.fullmatch(value):
            raise ValueError("a time of day such as 08:00, or empty to turn it off")
        return value


JobSpendLimit = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)] | Literal["unlimited"]
JobCountLimit = Annotated[int, Field(strict=True, ge=0)] | Literal["unlimited"]


class PagesConfig(BaseModel):
    """Plugin pages on an apps origin of their own (plugins-as-builds spec §7)."""

    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(False, description="Serve approved plugins' pages on a listener of their own. Needs `origin`.")
    bind: str = Field("127.0.0.1", description="Address of the pages listener. Put it behind its own public hostname.")
    port: int = Field(8081, ge=1, le=65535, description="TCP port of the pages listener (not the dashboard's).")
    origin: str = Field(
        "", description="Public HTTPS origin the pages listener is reached at, such as `https://apps.example.com`: a "
        "hostname of its own, never the dashboard's, and with no Cloudflare Access login in front of it.",
    )

    @field_validator("origin")
    @classmethod
    def _origin(cls, value: str) -> str:
        value = value.strip().rstrip("/").lower().removesuffix(":443")  # as a browser sends it in Origin
        if value and not re.fullmatch(r"https://[a-z0-9.-]+(?::\d{1,5})?", value):
            raise ValueError("plugins.pages.origin must be https://host, with no path.")
        return value

    mini_app: str = Field(
        "", description="The direct link of the Telegram Mini App that opens shared pages, `https://t.me/<bot>/<app>`, "
        "made with BotFather's /newapp with its URL set to `<origin>/m`. Without it, pages can't be shared into chats.",
    )

    @field_validator("mini_app")
    @classmethod
    def _mini_app(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if value and not re.fullmatch(r"https://t\.me/[A-Za-z][A-Za-z0-9_]{3,31}/[A-Za-z0-9_]{3,64}", value):
            raise ValueError("plugins.pages.mini_app must be https://t.me/<bot>/<app>, with nothing after it.")
        return value


class PluginsConfig(BaseModel):
    """Plugins Dom makes as builds (docs/superpowers/specs/2026-12-07-plugins-as-builds.md)."""

    model_config = ConfigDict(frozen=True)

    pitches: bool = Field(
        True, description="Let Dom offer, at most once a week in your DM, to build a plugin for something you keep "
        "asking him for that he can't do. He never builds one until you tap Build it.",
    )
    pages: PagesConfig = Field(PagesConfig(), description="Plugin pages on an apps origin of their own (below).")


class JobsConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(False, description="Run owner-approved scheduled jobs in the owner's DM.")
    day_usd: JobSpendLimit = Field(
        0.30, description='Daily USD cap for all jobs and previews. 0 blocks every run; "unlimited" removes this cap.',
    )
    run_usd: JobSpendLimit = Field(0.10, description='USD cap for one scheduled slot or preview. "unlimited" removes this cap.')
    active_limit: JobCountLimit = Field(10, description='Maximum active jobs. "unlimited" removes the count cap.')

    @field_validator("day_usd", "run_usd", "active_limit", mode="before")
    @classmethod
    def _unlimited(cls, value: object) -> object:
        if isinstance(value, str) and value.strip().lower() == "unlimited":
            return "unlimited"
        return value


class WorkspaceConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    share_with_chats: bool = Field(
        False,
        description=(
            "Let groups and friends' DMs read the workspace's `shared/` folder: Dom may list and read files there for "
            "them, never write, and nothing else in the workspace. A document someone sends in such a chat then lands in "
            "`shared/inbox/<chat id>/`, readable only by that chat. Off, only your DM reaches the workspace. Settings → "
            "What Dom may do."
        ),
    )


class SelfWorkConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(
        True,
        description=(
            "Let Dom plan self-directed reading during nightly reflection and run it while he sleeps, in a local desktop "
            "container once a verified network guard blocks the LAN. Inert without a local desktop host; plans nothing "
            "without a decisions model ([models.triage]) to check the topics."
        ),
    )
    max_tasks: int = Field(1, ge=1, le=3, description="Most self-directed tasks Dom may plan in one night.")
    delay_hours: float = Field(
        3, ge=0, le=48, allow_inf_nan=False,
        description=(
            "Hours after the plan is announced before a task may start. Tasks start only while Dom is asleep, so a delay "
            "that outlasts the night leaves them to expire."
        ),
    )
    max_minutes: int = Field(30, ge=1, le=60, description="Largest working-time budget, in minutes, that one task may plan.")
    max_steps: int = Field(40, ge=1, le=60, description="Largest step budget (tool calls and model turns) that one task may plan.")
    build_nights: bool = Field(
        False,
        description=(
            "Let a night's one task be a build on one of Dom's own projects (projects/own/) instead of reading. Each build "
            "night needs your tap on its Ask card; it runs on the home model in the self-work container, cut off from "
            "the internet, installs no packages, and ends with a receipt Dom's code checked twice. Off until you approve "
            "the first plan."
        ),
    )


MIN_TRIAGE_CONFIDENCE, MAX_TRIAGE_CONFIDENCE = 0.0, 1.0
DEFAULT_TRIAGE_CONFIDENCE = 0.35
MIN_BOT_DEPTH_LIMIT, MAX_BOT_DEPTH_LIMIT = 0, 20
DEFAULT_BOT_DEPTH_LIMIT = 3
MIN_BOT_REPLY_INTERVAL_SECONDS, MAX_BOT_REPLY_INTERVAL_SECONDS = 0, 300
DEFAULT_BOT_REPLY_INTERVAL_SECONDS = 10


class SelfTestConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(
        True,
        description=(
            "Let Dom test himself once a night, while he sleeps and nobody is talking to him, and tell you in your DM "
            "only when something broke. Every route and feature that is switched on is tried for real with made-up data "
            "that never touches your chats, memory or reminders (about a cent or two a night). `dom selftest` runs it on "
            "demand."
        ),
    )


class DispatchConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    fast_lane: bool = Field(
        True,
        description=(
            "Give the owner's DM a compose lane of its own, so the owner's turns (including turns started by approval cards) "
            "never wait for a turn in another chat. Off, every chat's turns compose one at a time, owner first."
        ),
    )
    triage_confidence: float = Field(
        DEFAULT_TRIAGE_CONFIDENCE,
        ge=MIN_TRIAGE_CONFIDENCE,
        le=MAX_TRIAGE_CONFIDENCE,
        allow_inf_nan=False,
        description=(
            "Minimum Jev confidence (0 to 1) to act on a stay-quiet or react-only triage verdict without calling the "
            "chat model. Lower values let Dom stay silent or react-only more readily; 1 almost always lets the chat "
            "model decide. Staying silent also needs Jev's probability of it at 0.65, and at 0.85 in your DM, so a "
            "message to him there gets an answer unless it clearly needs none."
        ),
    )
    group_rule: Literal["off", "watch", "on"] = Field(
        "watch",
        description=(
            "Whether Dom stays out of a person's group message that replies to another person and is not for him: neither "
            "message tags him, replies to him or calls him by name (aloud in a voice note counts, and one nobody could "
            "transcribe might), he is not in the middle of an exchange with its sender, and no other message there is "
            "unread. Worked out on this computer, without a model. `watch` (the default) changes nothing and records in "
            "the turn's trace what `on` would have done. `on`: Jev is not asked whether to speak and Dom says nothing; "
            "where a ping to you is possible it is still asked whether someone wants you."
        ),
    )
    bot_depth_limit: int = Field(
        DEFAULT_BOT_DEPTH_LIMIT,
        ge=MIN_BOT_DEPTH_LIMIT,
        le=MAX_BOT_DEPTH_LIMIT,
        description=(
            "How many consecutive bot-only turns Dom replies to before sending one short closing message and stopping "
            "until a human speaks. Zero makes the very first bot-only turn the closing message."
        ),
    )
    bot_reply_interval_seconds: int = Field(
        DEFAULT_BOT_REPLY_INTERVAL_SECONDS,
        ge=MIN_BOT_REPLY_INTERVAL_SECONDS,
        le=MAX_BOT_REPLY_INTERVAL_SECONDS,
        description=(
            "Minimum seconds between Dom's replies to the same bot in one chat; faster messages from that bot are "
            "dropped quietly."
        ),
    )
    bot_media: bool = Field(
        False,
        description=(
            "Let Dom see and hear photos, stickers, voice notes and videos sent by other bots (never documents). "
            "Off by default so other bots cannot spend media budget."
        ),
    )
    think_more: bool = Field(
        False,
        description=(
            "Answer now, think more, follow up: when Jev judges that a careful second look would add real value, Dom "
            "answers quickly at light effort, then thinks it over at deep effort and sends a follow-up only if it "
            "corrects, completes or adds to his answer. In groups only an answer someone asked him for gets one, and "
            "Jev must agree it adds something. Dropped "
            "when anyone writes first, at a spend cap, and after four in an hour in one chat. Needs Jev; a chat route with "
            "a fixed reasoning effort uses it for both passes."
        ),
    )
    first_beat: bool = Field(
        True,
        description=(
            "Show he is there before a slow answer is ready: within about two seconds Dom reacts to your message "
            "with the emoji that fits it. Never when the answer will be quick, never twice within 90 seconds, and "
            "not on every slow turn. Only DMs get one (a group's reply is checked for leaks first). Needs Jev."
        ),
    )
    companion: bool = Field(
        True,
        description=(
            "Three small things in conversations Dom is already part of; none sends anything new. In your DM, when you "
            "are back on something he gave his view on, he is reminded of it and holds it unless you give him a reason. "
            "A joke you both use is not stopped by the repeat check now and then, until it goes unused for a month or "
            "someone asks him to drop it. His weekly interest card tells you what he found in his reading instead of "
            "offering to. The first two need a decisions model (Jev). Off, all three behave as before."
        ),
    )
    sticker_cooldown_seconds: int = Field(
        180,
        ge=0,
        le=3600,
        description=(
            "Minimum seconds between stickers Dom sends in one chat when the reply also has text bubbles. "
            "Zero disables the cooldown."
        ),
    )


class PresenceConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    seen_reaction: bool = Field(
        True,
        description=(
            "While a DM is online, react 👀 to the newest message Dom read when no reply is sent (never in groups). "
            "It stands in for a read receipt and is never sent while Dom is asleep or offline."
        ),
    )


STT_ENV_PATTERN = re.compile(r"^STT_[A-Z0-9_]{1,59}$")
STT_URL_RULE = "Local STT must use an http(s) address on your own network (localhost, private LAN, Tailscale or .local) without credentials, a query or a fragment."
STT_ENV_RULE = "Local STT API key variable must be empty or start with STT_ (for example STT_API_KEY)."


def validate_local_stt_url(value: str) -> str:
    clean = value.strip()
    if not clean:
        return ""
    if any(char.isspace() or ord(char) < 32 or char in "\\?#" for char in clean):
        raise ValueError(STT_URL_RULE)
    from dom.usage import on_own_network, unroutable_address

    try:
        parts = urlsplit(clean)
        port = parts.port
        host = (parts.hostname or "").lower()
        if (
            parts.scheme in ("http", "https") and host
            and parts.username is None and "%" not in parts.netloc and not parts.netloc.endswith(":")
            and (port is None or port > 0)
            and not unroutable_address(host) and on_own_network(host)
        ):
            return clean
    except ValueError:
        pass
    raise ValueError(STT_URL_RULE)


class SttConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    base_url: str = Field(
        "",
        description=(
            "Base URL of a local OpenAI-compatible speech-to-text server on your own network (such as whisper-server, "
            "mlx-audio or faster-whisper-server, e.g. `http://192.0.2.24:8000/v1`). Voice notes, audio files and "
            "video-note soundtracks try this server first when the chat model does not accept audio natively, and fall "
            "back to `[models.media]` if it is unreachable or fails. Empty disables local STT."
        ),
    )
    model: str = Field(
        "whisper-1",
        max_length=120,
        description="Model name sent to `/audio/transcriptions` (e.g. `mlx-community/whisper-large-v3-turbo` or `whisper-1`).",
    )
    api_key_env: str = Field(
        "",
        description="Optional `STT_*` environment variable holding a bearer token for the local STT server (for example `STT_API_KEY`). Leave empty if none is needed.",
    )
    language: str = Field(
        "",
        max_length=16,
        description="Optional ISO-639-1 language hint (for example `en`); empty lets the model auto-detect (best for mixed languages).",
    )

    @field_validator("base_url")
    @classmethod
    def _local_url(cls, value: str) -> str:
        return validate_local_stt_url(value)

    @field_validator("api_key_env")
    @classmethod
    def _stt_env(cls, value: str) -> str:
        clean = value.strip()
        if clean and not STT_ENV_PATTERN.fullmatch(clean):
            raise ValueError(STT_ENV_RULE)
        return clean

    @property
    def configured(self) -> bool:
        return bool(self.base_url.strip())


class VideoLinksConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(
        True,
        description=(
            "Offer the `watch_video` tool in every chat, for YouTube and TikTok links: the title, YouTube's captions, "
            "a short download for clips without them, and top comments. Only the video's own address is sent out."
        ),
    )
    download: bool = Field(
        True,
        description=(
            "Download a short low-resolution copy of a TikTok, or of a video without captions, with `yt-dlp` and "
            "`ffmpeg` (when both are installed), to hear it and look at its frames. Off, only titles, YouTube captions "
            "and comments are read."
        ),
    )
    max_minutes: int = Field(3, ge=1, le=5, description="Most minutes downloaded from one video, from its start.")
    max_download_mb: int = Field(25, ge=1, le=100, description="Largest download, in MB, for one video.")
    comments: int = Field(10, ge=0, le=30, description="Most top comments read with a video. Zero reads none.")
    per_chat_daily: int = Field(
        10, ge=0, description="New videos fetched for one chat per day in `timezone`; a cached one doesn't count. Zero fetches none.",
    )
    daily: int = Field(
        30, ge=0,
        description=(
            "New videos fetched across all chats per day. The owner's DM counts toward it but isn't stopped by it; "
            "zero fetches none anywhere else."
        ),
    )
    cache_hours: int = Field(
        24, ge=0, le=720, description="Hours what was fetched about a video is reused before it is fetched again. Zero keeps nothing.",
    )


class KnowledgeConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    min_similarity: float = Field(
        0.35, ge=0, le=1, allow_inf_nan=False,
        description=(
            "Meaning search drops a hit whose embedding cosine similarity to the query is below this. 0.35 suits "
            "qwen3-vl-embedding-2b, where unrelated short texts score about 0.1 to 0.3 and related ones 0.45 and up; "
            "another embedding model may sit on a different scale. Zero keeps every hit."
        ),
    )
    min_score: float = Field(
        0.15, ge=0, le=1, allow_inf_nan=False,
        description=(
            "Meaning search drops a blended hit (keyword relevance and similarity, weighted by recency) scoring "
            "below this. The best possible score is 1; a hit found by meaning alone peaks at 0.55."
        ),
    )


class MemoryConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    layered: bool = Field(
        False,
        description=(
            "Layered memory: facts live in the database with who said them, where and when, the prompt reads "
            "*Always in mind* and the pages of the people in the chat, and every change can be undone from the "
            "Memory page. On the first start with this on, Dom backs up every note file under "
            "`memory/_pre_redesign_backup/` and moves the notes over once (`dom memory migrate --dry-run` shows the "
            "counts first). Off: the Markdown notes as before."
        ),
    )
    always_in_mind_tokens: int = Field(
        2000, ge=200, le=20000,
        description=(
            "Soft budget for *Always in mind*, the facts read on every turn, in tokens (about four characters each). "
            "Never a hard cap: overnight Dom keeps it to about two thirds of this, the facts that matter most (yours, "
            "confirmed, used often) first. He moves facts nobody mentioned for three weeks to *Recalled when needed*, "
            "and facts he keeps recalling up, logging each move with its reason; a fact you moved yourself stays "
            "until you say otherwise."
        ),
    )


class WorldConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    place: str = Field(
        "", max_length=60,
        description=(
            "The owner's place, as Dom should name it in the weather line of the prompt (for example `Singapore`). "
            "Empty, the default, turns the line off."
        ),
    )
    latitude: float | None = Field(
        None, ge=-90, le=90, allow_inf_nan=False,
        description="Latitude of the place, in degrees. Without it and the longitude the weather line stays off.",
    )
    longitude: float | None = Field(
        None, ge=-180, le=180, allow_inf_nan=False, description="Longitude of the place, in degrees.",
    )

    country: str = Field(
        "", max_length=2,
        description=(
            "Two-letter ISO country code (for example `SG`) for the public holidays in Dom's turn note. Independent of "
            "the place. Empty, the default, turns the holidays off."
        ),
    )

    news: bool = Field(
        True,
        description=(
            "Each evening, before the sleep window, Dom searches the web for the top news and the events in the next few days "
            "where the owner is (the `place`, or else the `country`), keeps a few headlines as `memory/NEWS.md`, and the "
            "turn note carries one or two of them for 36 hours. It needs a place or country, the triage model and a web search route that "
            "returns result lists, and its calls count toward the search spending limit. Off when no search route is set up."
        ),
    )

    @field_validator("country", mode="before")
    @classmethod
    def _country_code(cls, value: object) -> object:
        if isinstance(value, str) and value.strip():
            code = value.strip().upper()
            if len(code) != 2 or not code.isascii() or not code.isalpha():
                raise ValueError("[world] country is a two-letter ISO country code such as SG")
            return code
        return "" if isinstance(value, str) else value

    @model_validator(mode="after")
    def _coordinates_together(self) -> WorldConfig:
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("[world] needs latitude and longitude together, or neither")
        if self.latitude is not None and not self.place.strip():
            raise ValueError("[world] needs a place with its latitude and longitude")
        return self

    @property
    def configured(self) -> bool:
        return bool(self.place.strip()) and self.latitude is not None and self.longitude is not None


class TracerConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    retention_days: int = Field(
        7, ge=1, le=90,
        description=(
            "Days the debug tracer keeps each turn's full trace (prompts, model requests and responses, tool calls and "
            "deliveries, for every chat). Older traces are deleted once a day."
        ),
    )
    max_mb: int = Field(
        256, ge=16, le=10000,
        description=(
            "Size cap of the trace store (`traces.db` in Dom's home), in megabytes of compressed traces. Past it the "
            "oldest traces are deleted first."
        ),
    )


class WebConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(False, description="Serve the owner dashboard inside the bot process.")
    bind: str = Field("127.0.0.1", description="Dashboard listener address. Use loopback with a development token.")
    port: int = Field(8080, ge=1, le=65535, description="Dashboard listener TCP port.")
    access_team: str = Field("", description="Bare Cloudflare Access team name.")
    access_aud: str = Field("", description="Cloudflare Access application audience tag.")
    access_emails: list[str] = Field([], description="Optional allowlist for the Access assertion's email claim.")
    dev_token_env: str = Field("", description="Variable holding a local dashboard bearer token, at least 32 characters. Mutually exclusive with Access settings.")
    public_url: str = Field("", description="HTTPS dashboard base URL for links in Dom's notices and desktop handoff messages, and the base of the Google OAuth redirect URI (`/api/integrations/google/callback`).")


HOST_NAME = r"^[a-z0-9][a-z0-9-]{0,23}$"
LOCAL_MEMORY_FLOOR_MB = 512  # what a local host keeps free, besides the container's own limit, unless set


class DesktopHost(BaseModel):
    """A machine that runs desktop containers. A local host is this machine's Docker; a remote host is one
    sandbox API that Dom connects to (it cannot start containers there)."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(pattern=HOST_NAME, description="Host name: lowercase letters, digits and hyphens. A remote host's name is also its container's name.")
    mode: Literal["local", "remote"] = Field(description="local runs Docker containers on this machine. remote connects to one sandbox API.")
    url: str = Field("", description="Sandbox API base URL of a remote host.")
    api_key_env: str = Field("SANDBOX_API_KEY", description="Secret variable for a remote host's sandbox API key.")
    remote_isolation_confirmed: bool = Field(False, description="Set after verifying the remote host cannot reach your LAN or Dom host.")
    guest: bool = Field(
        False,
        description="Keep this remote desktop host exclusively for guest tasks (groups and friends). Requires mode = 'remote' and remote_isolation_confirmed = true.",
    )
    max_containers: int = Field(1, ge=1, description="Most containers that may run at once on a local host. A remote host runs one.")
    min_free_memory_mb: int | None = Field(
        None, ge=0,
        description="Memory the host must still have free after a container's own limit. Dom refuses to start a container that would breach it. Unset means 512 for a local host and 0 (unchecked) for a remote one.",
    )
    @model_validator(mode="before")
    @classmethod
    def _no_guest_host(cls, data: object) -> object:
        if isinstance(data, dict) and data.get("name") == "guest":
            raise ValueError("a desktop host cannot be named guest: the name belongs to the container for groups and friends")
        return data

    @model_validator(mode="after")
    def _limits(self) -> DesktopHost:
        if self.mode == "remote" and self.max_containers != 1:
            raise ValueError("a remote host runs one container; list another host for more")
        if self.guest and self.mode != "remote":
            raise ValueError("guest = true is only for a dedicated remote desktop host; local hosts already spin up an ephemeral guest container")
        if self.guest and not self.remote_isolation_confirmed:
            raise ValueError("a remote guest host must set remote_isolation_confirmed = true after verifying it cannot reach your LAN or Dom host")
        return self

    @property
    def memory_floor_mb(self) -> int:
        if self.min_free_memory_mb is not None:
            return self.min_free_memory_mb
        return LOCAL_MEMORY_FLOOR_MB if self.mode == "local" else 0


MIN_DESKTOP_STEPS, MAX_DESKTOP_STEPS = 10, 100


# The sandbox Dom starts for engine B is reached only through Docker's `sbx` CLI (Docker Sandboxes): a microVM per
# build with its own kernel, whose network is deny-by-default and whose model credentials the host-side proxy adds.
SubscriptionAgent = Literal["claude", "codex"]
SUBSCRIPTION_HOSTS: dict[str, tuple[str, ...]] = {  # the vendor endpoints each agent may reach, and nothing else
    "claude": ("api.anthropic.com",),
    # A ChatGPT-plan login talks to chatgpt.com/backend-api/codex and renews its token at auth.openai.com; an API key
    # talks to api.openai.com.
    "codex": ("api.openai.com", "chatgpt.com", "auth.openai.com"),
}
SUBSCRIPTION_LABELS: dict[str, str] = {"claude": "Claude Code", "codex": "Codex"}
_HOST = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


class SubscriptionBuildsConfig(BaseModel):
    """Engine B (coding-agency design §1): a build typed by Claude Code or Codex on the owner's subscription, with its
    tools on, inside a Docker Sandboxes microVM that holds only that project. Every run waits for the owner's tap."""

    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(
        False,
        description="Let Dom offer a build typed by your subscription coding agent (engine B). Every run asks you first, "
        "on a card with the brief, its limits and the agent that runs it; if the agent or its rules change before it "
        "runs, it asks again. It runs in a Docker Sandboxes microVM (the `sbx` CLI) that holds "
        "only that project, reaches only the agent's vendor, and never sees Dom's home, keys or your login. Off: "
        "start_desktop_task refuses engine = subscription, and a card tapped later does not start one.",
    )
    agent: SubscriptionAgent = Field(
        "claude", description="The coding agent: claude (Claude Code, through claude-agent-acp) or codex (through codex-acp).",
    )
    sbx: str = Field("sbx", min_length=1, description="Docker's Sandboxes CLI, by name on PATH or as a full path.")
    command: list[str] = Field(
        default_factory=list,
        description="The agent's ACP adapter inside the sandbox, as a command and its arguments. Empty: claude-agent-acp "
        "for claude, codex-acp for codex. The sandbox installs nothing, so its template must already hold it.",
    )
    template: str = Field(
        "", description="The sandbox template image (`sbx create --template`). Empty: the agent's own image.",
    )
    hosts: list[str] = Field(
        default_factory=list,
        description="The only hosts the sandbox may reach. Empty: api.anthropic.com for claude; api.openai.com, "
        "chatgpt.com and auth.openai.com for codex (an API key or a ChatGPT-plan login). Before each run Dom checks that "
        "these are allowed and that common other hosts are denied.",
    )
    minutes: int = Field(20, ge=1, le=60, description="Wall-clock minutes one run may take; then it is stopped.")
    max_steps: int = Field(
        50, ge=5, le=200, description="Tool calls the agent may make in one run (counted from its updates); then it is stopped.",
    )
    cpus: int = Field(2, ge=1, le=16, description="CPUs the sandbox gets.")
    memory_gb: int = Field(4, ge=1, le=32, description="Memory the sandbox gets, in GiB.")

    @field_validator("hosts")
    @classmethod
    def _hosts(cls, value: list[str]) -> list[str]:
        for host in value:
            if not _HOST.fullmatch(host):
                raise ValueError(f"{host!r} is not a plain host name: no scheme, port, path or wildcard")
        return value

    @field_validator("command")
    @classmethod
    def _command(cls, value: list[str]) -> list[str]:
        if value and (not value[0] or value[0].startswith("-")):
            raise ValueError("command must start with the adapter's name, not an option")
        return value

    def allowed_hosts(self) -> tuple[str, ...]:
        return tuple(self.hosts) or SUBSCRIPTION_HOSTS[self.agent]

    def adapter(self) -> list[str]:
        if self.command:
            return list(self.command)
        default, args = ACP_COMMANDS[self.agent]
        return [default, *args]

    def policy(self) -> dict:
        """What decides who receives a build's project and under which rules: the agent, the adapter it runs as, the
        sandbox's image and CLI, and the only hosts it may reach. A build's card shows it and its snapshot binds it
        (dom.projects.policy_change): a run under any other policy waits for the owner's OK again."""
        return {"agent": self.agent, "command": self.adapter(), "template": self.template,
                "hosts": sorted(self.allowed_hosts()), "sbx": self.sbx}  # sorted: reordering is no change


class BuildsConfig(BaseModel):
    """Builds: desktop tasks on a project in `<home>/projects/`, with Dom's own checks afterwards (owner DM only)."""

    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(
        True,
        description="Let Dom start a build when you ask him to make or change a small program in your DM. It runs on a local "
        "desktop container, which sees only that one project at /projects and only during the build. It uses the owner task's "
        "steps and time, installs no packages, and ends with a receipt Dom's own code checked. Off: start_desktop_task refuses "
        "a project, and an approval card tapped later does not start one.",
    )
    test_seconds: int = Field(
        100, ge=10, le=100,
        description="Seconds the project's test command may run, for the build's run_tests tool and for the check after it.",
    )
    serve_seconds: int = Field(
        30, ge=5, le=60,
        description="Seconds the project's run command has to answer on its port, for the build's serve tool and for the "
        "run check after it.",
    )
    project_mb: int = Field(
        200, ge=10, le=5000,
        description="Megabytes one project may hold, dependency folders (node_modules, .venv) included. Measured after "
        "every step of a build; a build that passes it stops.",
    )
    total_mb: int = Field(
        2000, ge=100, le=50000,
        description="Megabytes all projects may hold together, dependency folders included. A build that passes it stops. "
        "Backups keep at most 2,000 MB of projects, newest files first, and never their dependency folders.",
    )
    subscription: SubscriptionBuildsConfig = Field(
        default_factory=SubscriptionBuildsConfig,
        description="Engine B: builds typed by a subscription coding agent in a Docker sandbox, as a "
        "[desktop.builds.subscription] table.",
    )




class GuestDesktopConfig(BaseModel):
    """Tasks that groups and friends ask for: one at a time, on a desktop of their own, after the owner's OK."""

    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(
        True,
        description="Let Dom offer a desktop task to a group or a friend's DM. The first one waits for your Allow, which also "
        "lets that chat run more read-only tasks until midnight in your timezone; there is no Allow always. Inert without a "
        "desktop host with room for another container.",
    )
    max_steps: int | None = Field(
        None, ge=5, le=MAX_DESKTOP_STEPS,
        description="Step budget (tool calls and model turns) of one guest task. Unset: the same as desktop.max_steps. "
        "A task that runs out of steps is extended once without asking, then you are asked, up to three times this budget and 150 steps in all.",
    )
    max_minutes: int = Field(
        10, ge=1, le=30, description="Working-time budget of one guest task, in minutes. Running out of it wraps the task up; no extension adds time.",
    )
    task_cost_cap_usd: float = Field(
        0.25, ge=0, allow_inf_nan=False, description="Per-guest-task USD limit, counting its model calls and the reply. Zero disables this limit.",
    )
    daily_cost_cap_usd: float = Field(
        1.0, ge=0, allow_inf_nan=False, description="USD a chat's guest tasks may cost in one day. Zero disables this limit.",
    )
    queue_minutes: float = Field(
        10, gt=0, le=60, allow_inf_nan=False, description="Minutes an approved guest task waits for the desktop (an owner task, or memory) before it gives up.",
    )
    allow_screenshots: bool = Field(
        False,
        description="Allow approved guest desktop tasks to take and send browser screenshots to the asking chat. Even when off, you can grant screenshots for a timed session.",
    )
    session_hours: float = Field(
        3.0, gt=0, le=24, allow_inf_nan=False,
        description="Default hours a timed guest desktop session approval lasts (including screenshots).",
    )
    keep_artifacts_days: int = Field(
        14, ge=0, le=365,
        description="Days Dom keeps the screenshots a guest task sent to its chat, for you to look at under Work, then "
        "Files, then Guest desktop. They are kept apart from the workspace. Zero keeps none.",
    )


class DesktopConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    image: str = Field("ghcr.io/agent-infra/sandbox:latest", description="Pre-pulled local sandbox image, used by every local container.")
    url: str = Field("", description="Sandbox API base URL in remote mode.")
    api_key_env: str = Field("SANDBOX_API_KEY", description="Secret variable for the remote sandbox API key. Local mode generates a key.")
    start_timeout_seconds: float = Field(
        180, gt=0, allow_inf_nan=False, description="Seconds for the local sandbox API and browser to become ready.",
    )
    idle_minutes: float = Field(10, gt=0, allow_inf_nan=False, description="Idle minutes before a local desktop container stops. Each container has its own timer.")
    profile_dir: str = Field("", description="Local browser profile outside the instance home. Empty uses the sibling desktop-profile directory. A container named x keeps its profile in the same directory name plus -x.")
    network: str = Field("dom-desktop", description="Docker bridge name for local isolation. Every local container joins it.")
    subnet: str = Field("172.30.0.0/24", description="IPv4 CIDR of the desktop bridge. Choose a subnet separate from your LAN and other bridges.")
    plugin_network: str = Field(
        "dom-plugins", description="Docker bridge for network plugins: they run in the container runner on every host, "
        "reaching the internet but not the LAN. "
        "dom desktop-setup creates it with inter-container traffic off.",
    )
    plugin_subnet: str = Field("172.30.1.0/24", description="IPv4 CIDR of the plugin bridge. It must not overlap subnet or your LAN.")
    plugin_dns: list[str] = Field(
        ["1.1.1.1", "9.9.9.9"], min_length=1, max_length=3,
        description="Public IPv4 DNS servers that network plugins look names up with. Docker asks them from inside the "
        "plugin container, where a LAN or Tailscale resolver is cut off with the rest of the LAN.",
    )
    port: int = Field(18080, ge=1, le=65535, description="Loopback host port for the default local container. Further containers take the next free ports.")
    max_steps: int = Field(
        50, ge=MIN_DESKTOP_STEPS, le=MAX_DESKTOP_STEPS,
        description="Step budget (tool calls and model turns) of a desktop task the owner asked for. One automatic extension "
        "on running out of steps or time, then the owner is asked. Owner builds stop at 100 steps for a decision unless "
        "a new check passed in the last 20 steps. Continuing automatically there adds steps only. After 150 steps, each "
        "additional 50 steps of an owner build requires fresh approval. Other desktop tasks stop at three times the starting "
        "budget or 150 steps, whichever comes first. Guest tasks use this starting budget unless [desktop.guest] max_steps is set. "
        "Dom's own tasks keep their planned budgets.",
    )
    max_minutes: int = Field(
        20, ge=5, le=60,
        description="Working-time budget, in minutes, of a desktop task the owner asked for; waiting for the owner does not "
        "count. Each extension adds a proportional share of this time up to one full block. Automatic continuation "
        "at 100 steps adds no time. The task wraps up shortly before time runs out.",
    )
    task_cost_cap_usd: float = Field(0.5, ge=0, allow_inf_nan=False, description="Per-desktop-task USD limit. Zero disables this limit.")
    lan_probes: list[str] = Field([], description="LAN targets local mode must prove it cannot reach, as IPv4:port or <name>.local:port (resolved on every check). Required in local mode.")
    probe_image: str = Field("alpine:3.22", description="Pre-pulled image used for local isolation probes.")
    probe_control: str = Field("1.1.1.1:443", description="Public IPv4:port target that the local isolation probe must reach.")
    remote_isolation_confirmed: bool = Field(False, description="Set after verifying the remote desktop cannot reach your LAN or Dom host.")
    fallback_usd_per_1k_tokens: float = Field(0.002, ge=0, allow_inf_nan=False, description="USD per 1,000 tokens when a desktop call reports no cost. Used for the task limit only.")
    hosts: list[DesktopHost] = Field([], description="Desktop hosts, as [[desktop.hosts]] tables. Empty means one host built from desktop.mode and the keys above.")
    guest: GuestDesktopConfig = Field(default_factory=GuestDesktopConfig, description="Desktop tasks for groups and friends.")
    builds: BuildsConfig = Field(default_factory=BuildsConfig, description="Builds on Dom's projects, as a [desktop.builds] table.")

    @property
    def guest_max_steps(self) -> int:
        """The step budget of a guest task: its own setting, or the owner's desktop budget when that is unset."""
        return self.guest.max_steps if self.guest.max_steps is not None else self.max_steps

    @field_validator("hosts")
    @classmethod
    def _hosts(cls, hosts: list[DesktopHost]) -> list[DesktopHost]:
        if len({host.name for host in hosts}) != len(hosts):
            raise ValueError("desktop host names must be unique")
        if sum(host.mode == "local" for host in hosts) > 1:
            raise ValueError("list at most one local host: Docker runs on this machine")
        remote_urls = [host.url.strip().rstrip("/").lower() for host in hosts if host.mode == "remote" and host.url.strip()]
        if len(set(remote_urls)) != len(remote_urls):
            raise ValueError("remote desktop hosts must use distinct URLs so guest and owner sandboxes are never shared")
        return hosts

    @field_validator("lan_probes")
    @classmethod
    def _probe_targets(cls, targets: list[str]) -> list[str]:
        for target in targets:
            host, _, _ = target.rpartition(":")
            if mdns_name(host):
                _port(target)
            else:
                _ipv4_target(target)
        return targets

    @field_validator("plugin_dns")
    @classmethod
    def _plugin_dns(cls, servers: list[str]) -> list[str]:
        for server in servers:
            try:
                public = ipaddress.IPv4Address(server).is_global
            except ValueError:
                public = False
            if not public:
                raise ValueError("plugin_dns must list public IPv4 addresses: the plugin firewall drops private ones")
        return servers

    @field_validator("probe_control")
    @classmethod
    def _control_target(cls, target: str) -> str:
        if not _ipv4_target(target).is_global:
            raise ValueError("probe_control must be a public IPv4 address")
        return target


_MDNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.IGNORECASE)


def mdns_name(host: str) -> bool:
    """A multicast DNS host name such as `<name>.local`: the LAN resolves it, so the address may change."""
    labels = host.split(".")
    return (
        len(host) <= 253 and len(labels) >= 2 and labels[-1].lower() == "local"
        and all(label.isascii() and _MDNS_LABEL.fullmatch(label) for label in labels[:-1])
    )


def _port(target: str) -> int:
    port = target.rpartition(":")[2]
    if not port.isascii() or not port.isdecimal() or not 1 <= int(port) <= 65535:
        raise ValueError("probe targets must look like ipv4:port or <name>.local:port")
    return int(port)


def _ipv4_target(target: str) -> ipaddress.IPv4Address:
    host, _, port = target.rpartition(":")
    try:
        address = ipaddress.IPv4Address(host)
    except ValueError:
        raise ValueError("probe targets must look like ipv4:port or <name>.local:port") from None
    _port(target)
    return address


class T3Config(BaseModel):
    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(False, description="Allow the T3 Code bridge in the owner's DM.")
    port: int = Field(39731, ge=1, le=65535, description="Loopback port for the T3 Code user service.")
    base_url: str = Field(
        default_factory=lambda data: f"http://127.0.0.1:{data['port']}",
        description="Loopback HTTP origin for T3 OAuth and MCP. Defaults to 127.0.0.1 at the configured port.",
    )
    version: str = Field(
        "0.1.10",
        pattern=r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?$",
        description="Exact version of the installed t3 npm package.",
    )
    node: str = Field("~/.local/node/bin/node", description="Path to the user-local Node.js executable.")
    auto_update: bool = Field(
        True,
        description="Update the T3 Code bridge by itself to a release at least 7 days old in the same 0.MINOR, and roll back if it fails. Anything bigger, or this off: Dom offers it in your DM.",
    )
    ignore_scripts: bool = Field(
        True,
        description="Install T3 Code updates without running npm install scripts. The current releases have none.",
    )


REPO_URL = "https://github.com/lcwlouis/dom.git"


class UpdateConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    repo_url: str = Field(REPO_URL, description="Public Git repository whose vX.Y.Z tags /update offers and deploys (https).")

    @field_validator("repo_url")
    @classmethod
    def _repo(cls, url: str) -> str:
        # https only (file:// for local mirrors): no ssh prompts, no git transports that run commands.
        if not re.fullmatch(r"(?:https://[^\s/@]+|file://)/[^\s]+", url):
            raise ValueError("update.repo_url must be an https:// (or file://) Git URL")
        return url


KNOWN_SECRETS = (
    "TELEGRAM_BOT_TOKEN", "JEV_API_KEY", "KLIPY_API_KEY", "DOM_MASTER_KEY", "DOM_MASTER_KEY_PREVIOUS",
    "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_PICKER_API_KEY", "GOOGLE_PROJECT_NUMBER",
    "DOM_TODAY_GITHUB_TOKEN", "DOM_TODAY_HA_TOKEN", "DOM_TODAY_PVE_TOKEN",
)


OUTFIT_NAME = r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$"


class StudioTier(BaseModel):
    voice_daily: int = Field(1, ge=0, description="Voice notes per rolling 24 hours.")
    video_weekly: int = Field(1, ge=0, description="Round video notes per rolling week when the daily limit is unset.")
    video_daily: int | None = Field(None, ge=0, description="Round video notes per rolling 24 hours when set. false uses the weekly limit.")
    image_daily: int | None = Field(None, ge=0, description="Images per rolling 24 hours when set. false uses the weekly limit.")
    image_weekly: int = Field(1, ge=0, description="Images per rolling week when the daily limit is unset.")
    special_daily: int = Field(0, ge=0, description="Special video notes per rolling 24 hours. Only the owner DM can use them.")
    gap_minutes: int = Field(360, ge=0, le=10080, description="Minimum minutes between generation deliveries in a chat. It applies to every kind that has no gap of its own below.")
    voice_gap_minutes: int | None = Field(None, ge=0, le=10080, description="Minimum minutes between voice notes in a chat, counted from the last voice note only. Unset: the general gap applies.")
    video_gap_minutes: int | None = Field(None, ge=0, le=10080, description="Minimum minutes between round video notes in a chat, counted from the last one only. Unset: the general gap applies.")
    image_gap_minutes: int | None = Field(None, ge=0, le=10080, description="Minimum minutes between photos in a chat, counted from the last photo only. Unset: the general gap applies.")
    special_gap_minutes: int | None = Field(None, ge=0, le=10080, description="Minimum minutes between special video notes in a chat, counted from the last one only. Unset: the general gap applies.")

    @field_validator("video_daily", "image_daily", "voice_gap_minutes", "video_gap_minutes", "image_gap_minutes", "special_gap_minutes", mode="before")
    @classmethod
    def _weekly(cls, value):
        # TOML has no null, so false unsets a daily limit whose default is set, and the weekly limit applies.
        return None if value is False else value


class OwnerStudioTier(StudioTier):
    voice_daily: int = Field(3, ge=0)
    video_daily: int | None = Field(1, ge=0)
    image_daily: int | None = Field(2, ge=0)
    special_daily: int = Field(1, ge=0)
    gap_minutes: int = Field(30, ge=0, le=10080)


class FriendStudioTier(StudioTier):
    video_weekly: int = Field(2, ge=0)
    image_daily: int | None = Field(1, ge=0)
    gap_minutes: int = Field(180, ge=0, le=10080)


class StudioLimits(BaseModel):
    owner_dm: OwnerStudioTier = Field(default_factory=OwnerStudioTier)
    friend_dm: FriendStudioTier = Field(default_factory=FriendStudioTier)
    group: StudioTier = Field(default_factory=StudioTier)
    daily: int = Field(12, ge=0, description="Studio items across all chats in a rolling 24 hours.")


class StudioTimeouts(BaseModel):
    health: float = Field(10, gt=0, allow_inf_nan=False, description="Health check request deadline in seconds.")
    voice: float = Field(65, gt=0, allow_inf_nan=False, description="Voice request deadline in seconds.")
    video_notes: float = Field(185, gt=0, allow_inf_nan=False, description="Round video request deadline in seconds.")
    special: float = Field(425, gt=0, allow_inf_nan=False, description="Special video request deadline in seconds.")
    images: float = Field(125, gt=0, allow_inf_nan=False, description="Image request deadline in seconds.")
    portrait: float = Field(10, gt=0, allow_inf_nan=False, description="Wardrobe portrait request deadline in seconds.")


# Gemini TTS's prebuilt voices (https://ai.google.dev/gemini-api/docs/speech-generation#voices). A direct Gemini backup, and
# OpenRouter's Google speech models, take only these; other OpenRouter speech models name their own voices.
GEMINI_VOICES = frozenset((
    "Zephyr", "Puck", "Charon", "Kore", "Fenrir", "Leda", "Orus", "Aoede", "Callirrhoe", "Autonoe", "Enceladus",
    "Iapetus", "Umbriel", "Algieba", "Despina", "Erinome", "Algenib", "Rasalgethi", "Laomedeia", "Achernar", "Alnilam",
    "Schedar", "Gacrux", "Pulcherrima", "Achird", "Zubenelgenubi", "Vindemiatrix", "Sadachbia", "Sadaltager", "Sulafat",
))
DEFAULT_VOICE = "Achird"
StudioProvider = Literal["openrouter_image", "openrouter_tts", "gemini_tts", "openrouter_video"]


class StudioFallback(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: StudioProvider = Field(description="Cloud media provider.")
    model: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$", description="Provider model ID.")
    api_key_env: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$", description="Secret variable paired with the provider's fixed HTTPS origin.")
    paid: bool = Field(False, description="Owner confirms this direct Gemini key uses Paid Services. Required for Gemini. Gemini reports tokens, not a price, so its calls are recorded at no cost and do not count toward daily_spend_cap_usd; only OpenRouter-reported costs do.")
    voice: str | None = Field(
        None, pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$",
        description="Voice backups only: the provider's voice name, such as a Gemini TTS voice (`Achird` when unset). "
        "A direct Gemini backup, and an OpenRouter Google model, accept only Gemini's prebuilt voice names.",
    )
    supports_reference: bool = Field(True, description="For OpenRouter photo models that accept an image reference.")
    allow_without_reference: bool = Field(False, description="Allow cloud photos when an approved reference cannot be sent.")
    data_policy: DataPolicy = Field(
        "zdr", description=DATA_POLICY_FIELD + " OpenRouter video keeps its output for download, so a video backup "
        "needs no_training or any.",
    )

    @property
    def base_url(self) -> str:
        return MEDIA_BASE_URLS[self.kind]

    @property
    def kind(self) -> ProviderKind:
        """The media provider service this backup calls."""
        return "gemini" if self.provider == "gemini_tts" else "openrouter"

    @model_validator(mode="after")
    def _model_id(self) -> StudioFallback:
        if self.provider == "gemini_tts" and ("/" in self.model or ":" in self.model):
            raise ValueError("Direct Gemini requires a bare model ID")
        if self.provider == "openrouter_video" and self.data_policy == "zdr":
            raise ValueError(
                "OpenRouter video keeps each video for download, so no video endpoint offers zero data retention. "
                "Set data_policy to no_training or any for a video backup."
            )
        if self.voice is not None:
            if self.provider not in ("openrouter_tts", "gemini_tts"):
                raise ValueError("Only a voice backup takes a voice")
            if (self.provider == "gemini_tts" or self.model.startswith("google/")) and self.voice not in GEMINI_VOICES:
                raise ValueError(f"{self.voice} is not a Gemini voice; use one of: {', '.join(sorted(GEMINI_VOICES))}")
        return self


StudioChain = Literal["voice", "image", "video"]
STUDIO_CHAINS = get_args(StudioChain)
CHAIN_PROVIDERS: dict[str, tuple[str, ...]] = {
    "voice": ("openrouter_tts", "gemini_tts"), "image": ("openrouter_image",), "video": ("openrouter_video",),
}


class StudioConfig(BaseModel):
    enabled: bool = Field(False, description="Connect to a self-hosted media studio.")
    base_url: str = Field("", description="Studio server origin, without /v1.")
    token_env: str = Field("STUDIO_TOKEN", description="Environment variable holding the studio bearer token.")
    voice: bool = Field(False, description="Allow outbound voice notes.")
    video_notes: bool = Field(False, description="Allow everyday round video notes.")
    images: bool = Field(False, description="Allow outbound photos.")
    special: bool = Field(False, description="Allow special video notes in the owner DM.")
    profile_photo_follows_preset: bool = Field(False, description="Use the Everywhere preset's portrait as the bot profile photo.")
    profile_photo_every_days: Literal[1, 7, 14, 30] = Field(
        14, description="Days between profile photo changes at most: 1, 7, 14 or 30. The first change after the switch "
        "is turned on may happen at once, and the photo changes only when the outfit has.",
    )
    default_outfit: str = Field("", pattern=r"^(?:[a-zA-Z0-9][a-zA-Z0-9_-]{0,63})?$",
                               description="Wardrobe ID to use when the active preset has no outfit list.")
    keep_cap_mb: int = Field(
        2048, ge=0, description="Disk space, in MB, for the photos, voice notes and video notes Dom has sent, and the frame "
        "strips of incoming clips, kept under the home's media/ folder (media/<chat id>/<month>/<message id>.<ext>). "
        "Past it the oldest files are removed; "
        "Telegram's file_id stays on the message so Telegram can still provide them. Zero keeps nothing.",
    )
    look_owner_dm: bool = Field(
        True, description="In the owner's DM, Dom looks at a generated photo (or a video note's first frame, when ffmpeg "
        "is installed) before sending it, and regenerates it once if it does not match the scene. A cloud video "
        "note is redone only when its first frame is clearly wrong. A finished video note filmed from a still is looked at "
        "too: a clearly broken one is made once more, and not sent if it is still broken. Needs a chat model that "
        "accepts images.",
    )
    look_friend_dm: bool = Field(False, description="The same look before sending, in friends' DMs.")
    look_group: bool = Field(False, description="The same look before sending, in groups.")
    video_scenes: bool = Field(
        True, description="Start each video note from a fresh still of Dom in a scene that fits the moment, made by the "
        "image model with the outfit's approved portrait as the identity reference, instead of animating the portrait "
        "itself. The still counts toward the studio-wide daily total and its cost (when a cloud image backup makes it) "
        "is recorded and capped like any photo; it does not use the chat's photo allowance. If the still can't be made, "
        "the note uses the portrait.",
    )
    spontaneity: Literal["rarely", "sometimes", "often"] = Field(
        "sometimes", description="How readily Dom adds a voice note, video note or photo unprompted, in replies and when "
        "Dom writes first: rarely (the prompt says to keep them for when they matter, per-chat limits are halved and gaps "
        "doubled), sometimes (the default) or often (the prompt invites them, per-chat limits double and gaps halve). "
        "When `studio.proactive` is on, the pace also sets how often good-moment nudges and opener media fire (rarely: "
        "20% DM / 10% group, at most one every 6 hours; sometimes: 35% DM / 15% group, every 4 hours; often: 50% DM / "
        "25% group, every 3 hours). It never passes the global daily total, the spend caps or the switches above. The "
        "level is your own baseline: an event day can only raise a limit, and its ceiling (`event_day_max_multiplier`) "
        "bounds only what the day adds, so when the level already puts a limit above the ceiling the day adds nothing.",
    )
    proactive: bool = Field(
        True, description="When on, Dom gets good-moment nudges for voice notes, photos and round video notes and may "
        "include media when Dom writes first (openers), at all three paces (`studio.spontaneity` sets the draw chance "
        "and spacing). When off, no good-moment nudges fire and openers stay text at any pace; media you ask for and "
        "media the model adds on its own in replies still follow the normal limits.",
    )
    local_exempt_from_budget: bool = Field(
        False,
        description="When on, media generated on your local Studio does not count against the global daily budget cap, while still obeying per-chat frequency limits, spontaneity and cooldown gaps.",
    )
    event_day_max_multiplier: float = Field(
        2, ge=0, le=10, allow_inf_nan=False, description="The most Dom can raise the media limits on a special day "
        "in Dom's life (a trip, a concert, a birthday): every per-chat limit and the studio-wide daily total are "
        "multiplied by up to this. Each item beyond the normal limit must also fit the month's unused budget under "
        "`monthly_spend_cap_usd`. Zero turns event days off.",
    )
    event_days_per_week: int = Field(
        1, ge=0, le=7, description="Most event days Dom may declare within any rolling week (a cancelled one doesn't count).",
    )
    limits: StudioLimits = Field(default_factory=StudioLimits)
    timeouts: StudioTimeouts = Field(default_factory=StudioTimeouts)

    voice_fallbacks: tuple[StudioFallback, ...] = Field((), description="Ordered cloud backups for voice notes.")
    image_fallbacks: tuple[StudioFallback, ...] = Field((), description="Ordered cloud backups for photos.")
    video_fallbacks: tuple[StudioFallback, ...] = Field(
        (), description="Ordered cloud backups for everyday and special round video notes (openrouter_video).",
    )

    @model_validator(mode="after")
    def _fallback_kinds(self) -> StudioConfig:
        for chain in STUDIO_CHAINS:
            kinds = CHAIN_PROVIDERS[chain]
            if any(p.provider not in kinds for p in getattr(self, f"{chain}_fallbacks")):
                raise ValueError(f"studio.{chain}_fallbacks takes {' or '.join(kinds)} providers")
        return self

    @property
    def fallbacks(self) -> tuple[StudioFallback, ...]:
        return self.voice_fallbacks + self.image_fallbacks + self.video_fallbacks

    @field_validator("base_url")
    @classmethod
    def _origin(cls, value: str) -> str:
        if not value:
            return value
        try:
            url = httpx.URL(value)
        except httpx.InvalidURL as error:
            raise ValueError("studio.base_url must be an HTTP(S) origin") from error
        if (url.scheme not in {"http", "https"} or not url.host or url.userinfo
                or url.path != "/" or url.query or url.fragment):
            raise ValueError("studio.base_url must be an HTTP(S) origin")
        return str(url).rstrip("/")


# Subscription agents (v0.8.6 W7, owner decision D20): coding agents reached over the Agent Client Protocol on the
# owner's own plan. A pilot, each behind its own switch (off by default), for the owner's DM only, and only in the two
# roles below: never chat, triage or media. dom/acp.py runs them.
AcpName = Literal["codex", "claude", "antigravity"]
ACP_NAMES = get_args(AcpName)
AcpRole = Literal["escalation", "drafting"]
ACP_ROLES = get_args(AcpRole)
ACP_LABELS = {"codex": "Codex", "claude": "Claude", "antigravity": "Antigravity"}
# What starts each agent's ACP server: the adapter's own command and arguments.
ACP_COMMANDS: dict[str, tuple[str, tuple[str, ...]]] = {
    "codex": ("codex-acp", ()),
    "claude": ("claude-agent-acp", ()),
    "antigravity": ("agy", ("acp",)),
}
# An agent is enabled only when Dom can switch its own tools off (dom/acp.py); these cannot be, so they never start.
# Antigravity's `agy acp` takes no per-session settings or mode, and its only tool rules are a deny list in the
# owner's global settings.json, which Dom neither writes nor can check (docs/guides/models-and-providers.md#subscription-agents-pilot).
ACP_NO_TOOLS_OFF = {
    "antigravity": "no way to turn its tools off yet",
    "codex": "it needs its own sign-in and a live check that its tools stay off first",
}
# Variables Dom sets itself to run an agent in isolation (its tool switches, its dedicated home, the plain environment):
# `auth_env` may never name them, or the owner's own value would undo the isolation (dom.acp holds the values).
ACP_RESERVED_ENV = frozenset({
    "PATH", "HOME", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "CODEX_HOME", "CODEX_CONFIG", "INITIAL_AGENT_MODE",
    "ENABLE_CLAUDEAI_MCP_SERVERS",
})
ACP_NOT_ZDR = (
    "Not zero data retention: the provider keeps your prompts under its consumer terms and may train on them unless "
    "you opt out in its settings. Running a bot on a subscription may break the provider's terms."
)


class AcpAgent(BaseModel):
    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(
        False, description="The switch. Off, the agent is never started. On, it is tried first in the roles below, "
        "in the owner's DM turns only. Codex and Antigravity cannot be switched on yet (Dom can't turn all their tools off): the "
        "dashboard refuses them, and a hand-written `true` is refused at each call. " + ACP_NOT_ZDR,
    )
    roles: tuple[AcpRole, ...] = Field(
        ACP_ROLES, description="Roles the agent serves: escalation (the model switch you approve) and drafting "
        "(skill and plugin drafts). Never chat, triage or media.",
    )
    command: str | None = Field(
        None, pattern=r"^[A-Za-z0-9_./+@][A-Za-z0-9_./+@-]{0,199}$",
        description="The adapter's executable. Unset uses the agent's usual one: codex-acp, claude-agent-acp or agy.",
    )
    args: tuple[str, ...] | None = Field(
        None, description="Arguments for the command. Unset uses the agent's usual ones (`acp` for agy).",
    )
    host: str | None = Field(
        None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,99}$",
        description="An SSH destination (a name in ~/.ssh/config, key login) to run the agent on, for an adapter that "
        "does not run on this machine, such as a Mac. Unset runs it here. Sign the agent in on that host.",
    )
    auth_env: tuple[str, ...] = Field(
        (), description="Names of secret variables (from .env) the agent's own process receives, such as an API key "
        "for it. Not for a subscription login, which the agent keeps itself. Not allowed with `host`.",
    )
    timeout_seconds: float = Field(
        120, ge=5, le=900, allow_inf_nan=False, description="Hard limit for one call. At the limit Dom cancels the "
        "prompt and kills the agent's process.",
    )

    @field_validator("auth_env")
    @classmethod
    def _auth_names(cls, names: tuple[str, ...]) -> tuple[str, ...]:
        for name in names:
            if not re.fullmatch(r"[A-Z_][A-Z0-9_]{0,63}", name):
                raise ValueError("auth_env holds variable names such as CODEX_API_KEY")
            if name in ACP_RESERVED_ENV:
                raise ValueError(f"auth_env cannot set {name}: Dom sets it to keep the agent's tools and home isolated")
        return names

    @model_validator(mode="after")
    def _remote_without_secrets(self) -> AcpAgent:
        if self.host and self.auth_env:
            raise ValueError("auth_env cannot be used with host: secrets are never sent to another machine. Sign in on that host.")
        return self


class AcpConfig(BaseModel):
    """The `[acp.codex]`, `[acp.claude]` and `[acp.antigravity]` tables."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    codex: AcpAgent = Field(default_factory=AcpAgent, description="Codex (OpenAI), through codex-acp.")
    claude: AcpAgent = Field(default_factory=AcpAgent, description="Claude (Anthropic), through claude-agent-acp.")
    antigravity: AcpAgent = Field(default_factory=AcpAgent, description="Antigravity (Google), through `agy acp`.")

    def agents(self, role: str) -> Iterator[tuple[AcpName, AcpAgent]]:
        """The switched-on agents that serve a role, in the order codex, claude, antigravity."""
        for name in ACP_NAMES:
            agent = getattr(self, name)
            if agent.enabled and role in agent.roles:
                yield name, agent


PAC_DEFAULT_JEV = "typesafe/jev-1.14-20261014"  # the dated Jev build the alias resolved to in November 2026


class ActiveContextConfig(BaseModel):
    """What other chats may know: Protected Active Context (docs/superpowers/specs/2026-11-29-protected-active-context.md)."""

    model_config = ConfigDict(frozen=True)

    mode: Literal["off", "shadow", "on"] = Field(
        "off", description="off: nothing. shadow: Dom works out what each chat would hear from your DMs and shows you, "
        "and no chat hears anything. on: chats you turned on hear one short line you approved. On needs the leak guard.",
    )
    covers: bool = Field(False, description="Allow the two cover stories ('too tired to hang out', 'has a lot on') "
                         "when you're staying in or skipping something. Off by default.")
    hold_seconds: int = Field(30, ge=30, le=45, description="Seconds a new or more revealing line waits after its note "
                              "reaches you before any chat sees it, so you can Undo it.")
    notify: Literal["silent", "sound"] = Field("silent", description="Whether the note in your DM makes a sound.")
    jev_model: str = Field(PAC_DEFAULT_JEV, min_length=3, max_length=120, description="The dated Jev build every "
                           "activity-sharing check uses, with no fallbacks. Never the floating -latest alias.")

    @field_validator("jev_model")
    @classmethod
    def _pinned(cls, value: str) -> str:
        if value.startswith("~") or "latest" in value:
            raise ValueError("active_context.jev_model must name a dated Jev build, not a floating alias")
        return value


class BetweenChatsConfig(BaseModel):
    """What Dom does across his chats on his own (docs/superpowers/specs/2026-12-07-cross-chat-initiative.md)."""

    model_config = ConfigDict(frozen=True)

    pings: Literal["off", "shadow", "on"] = Field(
        "shadow", description="When someone in a group or a friend's DM asks for you, Dom tells you in your DM and, in "
        "that chat, knows he did, so a second ask gets \"I told him\" instead of a second ping. off: only today's short "
        "alert when you are mentioned by your handle or replied to. shadow: the same alert, and Dom only logs what he "
        "would have done on the Between chats page. on: Dom does it.",
    )
    follow_ups: Literal["off", "shadow", "on"] = Field(
        "shadow", description="Dom checks back on something a person told him, at a sensible time, in the chat where "
        "they said it (\"so how did the interview go?\"). off: never. shadow: Dom notices what he would check back on and "
        "when, decides whether he would, and only logs it on the Between chats page as \"would have\"; he sends nothing. "
        "on: he asks, in his own words, in a reply to that person when he is already talking there or as a message of "
        "his own at a quiet moment. On applies in every approved chat, whatever the openers' group and friend switches "
        "say; each chat's own switch, Dom may check back here (chat info), turns it off there. Switching back to shadow "
        "or off settles anything he was about to ask as not sent.",
    )
    pass_on: Literal["off", "shadow", "on"] = Field(
        "shadow", description="Dom passes on news he heard in a group (a plan, a change of plan, an invitation) to someone "
        "who was there and missed it, or to another group. Never anything from your DM or a friend's DM, nothing "
        "sensitive, nothing someone asked to keep in the chat, never to someone who wasn't in that group. off: never. "
        "shadow: Dom notices what he would pass on and to whom, decides whether he would, and only logs it on the "
        "Between chats page as \"would have\"; he sends nothing and asks you nothing. on: he drafts it in his own words "
        "and asks you on a card, at most two a day; nothing goes until you approve it, and who may hear it is checked "
        "again at the send.",
    )
    daily_budget: int = Field(
        4, ge=0, le=20, description="At most this many messages a day that Dom starts on his own outside your DM, "
        "openers and follow-ups together (one per chat, and one follow-up per person every 3 days). An opener in a "
        "chat counts toward its one.",
    )
    quiet_hours: str = Field(
        "22:00-08:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d$",
        description="Local hours (HH:MM-HH:MM) in which Dom sends no follow-ups and asks you about no news on a card. Openers have their own timing and ignore it.",
    )


class Config(BaseModel):
    model_config = ConfigDict(frozen=True, populate_by_name=True)

    home: Path
    owner_id: int | None = Field(None, description="Telegram user ID recorded after a successful /claim.")
    timezone: str = Field("UTC", description="IANA timezone for presence and daily jobs. Init writes the machine timezone or the supplied --timezone.")
    models: dict[str, ModelEndpoint] = {}
    provider_setups: dict[str, ProviderSetup] = Field(
        default_factory=dict, alias="providers",
        description="Saved providers by name, the `[providers.<name>]` tables the dashboard's Providers tab writes.",
    )
    desktop_mode: Literal["local", "remote", "off"] = Field("off", description="Desktop mode. Use off to disable it, local for Docker, or remote for a separate sandbox host.")
    desktop: DesktopConfig = Field(default_factory=DesktopConfig)
    window_budget_tokens: int = Field(
        32000, ge=2000, description="Prompt size at which a chat's window is trimmed. The window grows without sliding "
        "until the chat's prompt (system prefix, notes and messages, as the model reports it) reaches this, so the "
        "model host's prompt cache keeps hitting; then one trim drops the oldest messages down to "
        "`window_keep_tokens`. The default is about 3.5 times Dom's usual prompt (9k tokens), so a trim comes every "
        "few hundred messages, and far below the 262k context of the home model: a bigger budget keeps more history "
        "and trims less often, but every cache miss (after a trim or a note change) then recomputes a longer prompt, "
        "and long prompts answer worse.",
    )
    window_keep_tokens: int = Field(
        20000, ge=1000, description="Prompt size a trim brings the window down to (about; messages are estimated at "
        "one token per three bytes). It must be below `window_budget_tokens`; the gap sets how many messages go in one trim.",
    )
    window_size: int = Field(
        500, ge=10, description="Safety bound on the messages in one chat's window, for chats of very short messages: "
        "past it a trim also happens, down to 60% of it. Not the normal trigger.",
    )
    group_own_history: int = Field(
        4, description="How many of Dom's latest messages in a group's window stay in the prompt when the window trims "
        "or starts fresh; his older ones are left out so he copies himself less. Everyone else's messages stay, and "
        "his own newer ones pile up again until the next trim. Nothing is deleted: search and the memory pass still "
        "read them, and a reply to one of them quotes its start. DMs are not affected. Zero or less shows them all.",
    )
    daily_spend_cap_usd: float = Field(1.0, ge=0, allow_inf_nan=False, description="Daily USD cap, the normal pace: once today's paid calls reach it, friends' and groups' chats and their background work pause until midnight in `timezone`. The owner's DM is exempt unless `cap_owner_dm` is on, and so is background work done for it (reflection, the memory pass, the look before a send, aged media), which obeys only the monthly cap and the area limits. Zero disables the cap.")
    monthly_spend_cap_usd: float = Field(0.0, ge=0, allow_inf_nan=False, description="Monthly USD ceiling for the calendar month in `timezone`, over every paid call: chat, media, search, desktop tasks, embeddings, summaries and studio cloud backups. Once reached, friends' and groups' chats and all background work, the owner's included, pause until the 1st; one-offs such as event days draw only on the month's unused budget and never pass it. The owner's own turns in the DM are exempt unless `cap_owner_dm` is on. Zero disables the cap.")
    cap_owner_dm: bool = Field(False, description="Make the owner's DM obey both spend caps. Off (the default), the owner's own chat is never paused by a cap, though what it spends still counts toward them. A cap is checked before each paid call and the cost counts once it returns, so calls already in flight (one per lane, the owner DM's included, plus background work) can finish past it by their own cost.")
    area_spend_caps_usd: dict[SpendArea, Annotated[float, Field(ge=0, allow_inf_nan=False)]] = Field(
        default_factory=dict,
        description="Optional monthly USD limit per area (`chat`, `media`, `search`, `desktop`, `memory`), as a `[area_spend_caps_usd]` table. An area at its limit pauses that kind of work for the rest of the month while the others go on. An area left out, or set to zero, has no limit of its own.",
    )
    openers: OpenersConfig = Field(default_factory=OpenersConfig)
    ask_first: AskFirstConfig = Field(default_factory=AskFirstConfig)
    assistant: AssistantConfig = Field(default_factory=AssistantConfig)
    jobs: JobsConfig = Field(default_factory=JobsConfig)
    plugins: PluginsConfig = Field(default_factory=PluginsConfig)
    workspace: WorkspaceConfig = Field(default_factory=WorkspaceConfig)
    dispatch: DispatchConfig = Field(default_factory=DispatchConfig)
    presence: PresenceConfig = Field(default_factory=PresenceConfig)
    stt: SttConfig = Field(default_factory=SttConfig)
    video_links: VideoLinksConfig = Field(default_factory=VideoLinksConfig)
    self_work: SelfWorkConfig = Field(default_factory=SelfWorkConfig)
    selftest: SelfTestConfig = Field(default_factory=SelfTestConfig)
    studio: StudioConfig = Field(default_factory=StudioConfig)
    knowledge: KnowledgeConfig = Field(default_factory=KnowledgeConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    world: WorldConfig = Field(default_factory=WorldConfig)
    web: WebConfig = Field(default_factory=WebConfig)
    tracer: TracerConfig = Field(default_factory=TracerConfig)
    t3: T3Config = Field(default_factory=T3Config)
    acp: AcpConfig = Field(default_factory=AcpConfig)
    update: UpdateConfig = Field(default_factory=UpdateConfig)
    active_context: ActiveContextConfig = Field(default_factory=ActiveContextConfig)
    between_chats: BetweenChatsConfig = Field(default_factory=BetweenChatsConfig)
    lifecycle_notices: bool = Field(True, description="Send a short system notice to the owner's DM when Dom shuts down (`restarting`, `updating to vX.Y.Z` or `stopped`), and at start only after an unexpected stop (a crash, a kill, a power cut) or a version change. Code writes it, not the model, and Dom notes it in the DM's history. It never goes to a group.")
    ephemeral_replies: bool = Field(False, description="Allow owner-only ephemeral replies in groups. Telegram sends these only from a bot that is an admin of the group. In other groups the private reply goes to the owner's DM with a note explaining why.")
    owner_group_mail: Literal["off", "preview", "requested"] = Field(
        "requested", description="Your direct request in an approved Telegram group can start a private lookup when Gmail reading is on. With requested, asking explicitly to share one verified time or deadline here uses your usual undo window. Other clear times get a private approval card. With preview, always ask before sharing. Ask for a private answer in the message to skip sharing. Off disables group requests.",
    )
    cross_chat_auto_send: bool = Field(True, description="Let a message for another chat go out without an approval card. These paths qualify. One: a message Dom drafts for an approved group or friend's DM while answering you in your DM (at your request or at Dom's suggestion) is shown in your DM first as \"Sending to <chat> in N s\" with a Cancel button, and goes out by itself when the time is up unless you cancel (`cross_chat_undo_seconds`). Two: your own /relay <chat> <text> in your DM sends your typed text, verbatim, to the approved group whose title matches exactly, at once. Three: an explicit request from you for this group to hear one verified time from an email (see owner_group_mail) uses the same undo window. In every case the private-text check and a Jev leak score under 0.5 must pass: a draft that fails the score or has none (Jev down) gets the usual approval card instead, and /relay refuses. A draft Dom starts in your DM outside a reply to you (a noticing follow-up, an opener or a plan), or in a reply that read outside content such as web pages, mail or files, gets a card, and groups and friends' DMs can't draft one. The one exception: in a reply that read outside content, a draft may still go out after the undo window when your own message in that turn named that chat and what to send. Off, every message waits for your Approve or Reject.")
    cross_chat_undo_seconds: int = Field(30, ge=10, le=300, description="How long, in seconds, you can cancel a message Dom drafted before it goes out by itself (see `cross_chat_auto_send`). A pending send that is overdue when Dom restarts becomes an approval card instead.")
    memory_self_edit: bool = Field(False, description="Allow Dom to propose edits to notes in the owner's DM. Each proposal appears on an approval card with a unified diff and a one-line reason; nothing changes until the owner approves.")
    core_memory_cap: int = Field(30, ge=1, description="Most core memories (pinned note lines) across all of Dom's notes, the owner's pins included. Core memories never fade and the memory pass never rewrites them. At the cap Dom must unpin a line previously pinned by Dom before pinning another.")
    media_input_images: int = Field(
        2, ge=0, le=8, description="Most images (photos, stickers, and the frame strips of a clip) Dom is shown as the real picture in "
        "one prompt, newest first, when the chat model accepts images; a clip with fewer free slots than strips is shown "
        "as fewer, combined images. Older media stays as its tag in the window. Zero turns image input off.",
    )
    media_input_audio: int = Field(
        1, ge=0, le=4, description="Most voice notes or audio files Dom hears as the real recording in one prompt. "
        "Zero turns audio input off.",
    )
    media_input_video: int = Field(
        1, ge=0, le=2, description="Most videos Dom is shown as the real clip in one prompt, for chat models that accept "
        "video. Zero turns video input off.",
    )
    media_input_max_mb: float = Field(
        6, gt=0, le=20, allow_inf_nan=False, description="Largest attachment, in MB, that is sent to the chat model itself; "
        "a bigger one is described by the media model instead. A clip the chat model can't take as video is cut into frame "
        "strips instead (a Telegram bot can download up to 20 MB), whatever its size.",
    )
    leak_check: bool = Field(True, description="Use Jev to screen eligible outbound text and network plugin calls for private information.")
    leak_scan: LeakScan | None = Field(
        None,
        description="How strictly the leak check holds messages back: `strict` (0.7), `standard` (1.5) or `relaxed` (2.0) as the minimum Jev score on a 0-3 scale, or `off`, which skips the Jev check (the local check for private text and credentials in public files and plugin inputs always stays on). Unset, the legacy `leak_threshold` applies.",
    )
    leak_threshold: float = Field(1.5, ge=0, le=3, description="Legacy: minimum Jev score on a 0-3 scale that holds back an outbound reply or online plugin call. Used only while `leak_scan` is unset; a value near a level is shown as that level, any other as custom.")
    leak_focus: Literal["off", "watch", "on"] = Field(
        "watch",
        description="Whether a plain reply in a group or a friend's DM is scored only against the private facts it could be about, found on this computer by the words and numbers they share. `watch` (the default) changes nothing and records in the turn's trace what `on` would have done. `on`: with no related fact only the local backup check runs, and with some only those are sent to Jev, so what does not share the words or number needed, such as a rewording or a hint, is not checked by Jev. Everything else, and a reply that used a tool other than searching the chat or the web, was composed with activity lines, or has layered memory off, keeps the full check.",
    )
    menu_card_minutes: float = Field(
        45, ge=0, le=2880, allow_inf_nan=False,
        description="Minutes after which Telegram menu cards (`/status`, `/chats`, `/preset`, `/plugins`, `/proposals`, `/reminders`) delete themselves, checked once a minute and at startup. Telegram cannot delete a message older than 48 hours, so a card that old only loses its buttons. Zero keeps cards until closed.",
    )

    @field_validator("models", mode="before")
    @classmethod
    def _legacy_fallback_role(cls, value: object) -> object:
        return fold_legacy_fallback(value) if isinstance(value, dict) else value

    @model_validator(mode="after")
    def _window_marks(self) -> Config:
        if self.window_keep_tokens >= self.window_budget_tokens:
            raise ValueError("window_keep_tokens must be below window_budget_tokens")
        return self

    @model_validator(mode="after")
    def _fallbacks_only_on_roles(self) -> Config:
        for name, endpoint in self.models.items():
            if endpoint.fallbacks and name not in FALLBACK_ROLES:
                raise ValueError(f"models.{name} cannot have fallbacks; supported roles: {', '.join(FALLBACK_ROLES)}")
            endpoints = (endpoint, *endpoint.fallbacks)
            if name != "chat" and any(item.reasoning_effort == AUTO_EFFORT for item in endpoints):
                raise ValueError(AUTO_EFFORT_ERROR)
            if name != "chat" and any(item.tuning is not None for item in endpoints):
                raise ValueError(f"models.{name} cannot set tuning; only models.chat can")
            if name != "search":
                for item in endpoints:
                    if item.provider is not None:
                        raise ValueError(f"models.{name} cannot set provider; only models.search can")
                    if not item.model:
                        raise ValueError(f"models.{name} requires a model ID")
            else:
                for item in endpoints:
                    if (item.provider or "openrouter") == "openrouter" and not item.model:
                        raise ValueError("OpenRouter search requires a model ID")
        return self

    @model_validator(mode="after")
    def _studio_key_pairing(self) -> Config:
        fallbacks = self.studio.fallbacks
        if not fallbacks:
            return self
        studio = self.studio.model_copy(update={f"{chain}_fallbacks": () for chain in STUDIO_CHAINS})
        reserved = self.model_copy(update={"models": {}, "provider_setups": {}, "studio": studio}).secret_names()
        model_routes = [*(endpoint for _, endpoint in self.model_endpoints()), *self.provider_setups.values()]
        chat_keys = self.chat_keys()
        for provider in fallbacks:
            if provider.api_key_env in chat_keys or self.media_key_shared(provider.api_key_env):  # a media key's looser data policy never reaches chat content
                raise ValueError(MEDIA_KEY_RULE.format(name=provider.api_key_env))
            origin = httpx.URL(provider.base_url).copy_with(path="/")
            if provider.api_key_env in reserved or any(
                endpoint.api_key_env == provider.api_key_env
                and httpx.URL(endpoint.base_url).copy_with(path="/", query=None, fragment=None) != origin
                for endpoint in (*model_routes, *fallbacks)
            ):
                raise ValueError("A studio key variable must be paired only with its provider's HTTPS origin")
        return self

    @model_validator(mode="after")
    def _media_keys_apart(self) -> Config:
        """A media provider's key may take a looser data policy (E66), so no chat or decisions route may share it."""
        chat_keys = self.chat_keys()
        for setup in self.provider_setups.values():
            if setup.type == "media" and setup.api_key_env and (
                setup.api_key_env in chat_keys or self.media_key_shared(setup.api_key_env)
            ):
                raise ValueError(MEDIA_PROVIDER_KEY_RULE.format(name=setup.api_key_env))
        return self

    def check_key_rules(self) -> Config:
        """Run the studio and media key rules again, for a config built with model_copy. Raises ValueError."""
        return self._studio_key_pairing()._media_keys_apart()

    def chat_keys(self) -> set[str]:
        """Key variables that carry conversation content: the model roles' and the chat, decisions and search
        providers'. Studio backups and media providers never use one."""
        routes = [*(endpoint for _, endpoint in self.model_endpoints()),
                  *(setup for setup in self.provider_setups.values() if setup.type != "media")]
        return {route.api_key_env for route in routes if route.api_key_env}

    def media_key_shared(self, name: str, *, extra_chat_values: Iterable[str] = ()) -> bool:
        """Whether a studio backup's key variable holds the same value as a key a chat, decisions or search route uses
        under another name, or as any running chat client's key value (e.g. after rotating .env without a restart)."""
        try:
            env = _read_dotenv(self.home / ".env")
        except UnicodeDecodeError:  # a malformed .env must not break settings; other I/O errors still surface
            logging.getLogger("dom.config").warning(".env is not valid UTF-8; comparing keys from the environment only")
            env = {}
        value = env.get(name) or os.environ.get(name)
        if not value:
            return False
        if any(other_value and other_value == value for other_value in extra_chat_values):
            return True
        return any(
            (env.get(other) or os.environ.get(other)) == value for other in self.chat_keys() if other != name)

    def media_secret(self, name: str, *, extra_chat_values: Iterable[str] = ()) -> str | None:
        """A studio backup's key value, or None when it is unset or also a chat route's key (E66): a media key may
        take a looser data policy, so it never carries a credential that chat content uses."""
        return None if self.media_key_shared(name, extra_chat_values=extra_chat_values) else self.secret(name)

    @field_validator("provider_setups")
    @classmethod
    def _provider_names(cls, value: dict[str, ProviderSetup]) -> dict[str, ProviderSetup]:
        for name in value:
            if not re.fullmatch(PROVIDER_NAME_PATTERN, name):
                raise ValueError("Provider names use letters, digits, spaces, dots, dashes or underscores (at most 40).")
        return value

    def providers(self, role: ModelRole | Literal["triage"]) -> tuple[ProviderEndpoint, ...]:
        primary = self.models.get(role)
        return (primary, *primary.fallbacks) if primary is not None else ()

    def model_endpoints(self) -> Iterator[tuple[str, ProviderEndpoint]]:
        for name, endpoint in self.models.items():
            yield name, endpoint
            for index, provider in enumerate(endpoint.fallbacks):
                yield f"{name}.fallbacks[{index}]", provider

    @property
    def leak_cutoff(self) -> float | None:
        """The Jev score that holds a message back, or None while the Jev leak check is off."""
        if not self.leak_check or self.leak_scan == "off":
            return None
        return LEAK_SCAN_CUTOFFS[self.leak_scan] if self.leak_scan else self.leak_threshold

    @property
    def leak_level(self) -> str:
        """strict, standard, relaxed or off; `custom` for a legacy threshold that matches no level."""
        if not self.leak_check or self.leak_scan == "off":
            return "off"
        if self.leak_scan:
            return self.leak_scan
        level, cutoff = min(LEAK_SCAN_CUTOFFS.items(), key=lambda item: abs(item[1] - self.leak_threshold))
        return level if abs(cutoff - self.leak_threshold) <= LEAK_LEVEL_TOLERANCE else "custom"

    @property
    def desktop_hosts(self) -> list[DesktopHost]:
        """The hosts Dom may use: the [[desktop.hosts]] tables, or one host made from the single-desktop keys."""
        if self.desktop_mode == "off":
            return []
        if self.desktop.hosts:
            return list(self.desktop.hosts)
        return [DesktopHost(
            name="default", mode=self.desktop_mode, url=self.desktop.url, api_key_env=self.desktop.api_key_env,
            remote_isolation_confirmed=self.desktop.remote_isolation_confirmed,
        )]

    def secret_names(self) -> set[str]:
        """Every environment variable that holds an instance credential: the keys named by any `*_env` setting
        (so a new one is covered as soon as it exists) and the fixed names Dom reads."""
        names = set(KNOWN_SECRETS)

        def walk(value: object) -> None:
            if isinstance(value, dict):
                for key, item in value.items():
                    if isinstance(key, str) and key.endswith("_env") and isinstance(item, str) and item:
                        names.add(item)
                    else:
                        walk(item)
            elif isinstance(value, (list, tuple)):
                for item in value:
                    walk(item)

        walk(self.model_dump(mode="python"))
        for name in ACP_NAMES:
            names.update(getattr(self.acp, name).auth_env)
        return names

    def secret(self, name: str) -> str | None:
        """Read a secret from ``home/.env`` first, then the process environment."""
        return _read_dotenv(self.home / ".env").get(name) or os.environ.get(name)


def _read_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]{0,63}")
_ENV_VALUE = re.compile(r"[\x21-\x7e]{1,512}")  # printable ASCII, no spaces: a pasted key or token
_DOTENV_LOCK = threading.Lock()


def set_dotenv_many(
    home: Path, updates: dict[str, str | None], *, private: bool = False, template: Path | None = None,
) -> bool:
    """Atomically set or drop several secrets in ``home/.env`` in one file replacement (mode 0600 when new or when private is requested). Returns whether the file changed.

    Serialised across threads via a process-wide lock and across processes via an exclusive flock on ``home/.env.lock``.
    """
    if not updates:
        return False
    for name, value in updates.items():
        if not _ENV_NAME.fullmatch(name):
            raise ValueError("not a variable name")
        if value is not None and not _ENV_VALUE.fullmatch(value):
            raise ValueError("a secret is one run of printable characters without spaces")
    path = home / ".env"
    lock_path = home / ".env.lock"
    with _DOTENV_LOCK:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                old = path.read_bytes().decode("utf-8") if path.is_file() else None
                source = old if old is not None else template.read_text() if template and template.is_file() else ""
                lines = source.splitlines()
                placed = {name: (value is None) for name, value in updates.items()}
                kept = []
                for line in lines:
                    key = line.strip().partition("=")[0].strip()
                    if line.lstrip().startswith("#") or key not in updates:
                        kept.append(line)
                    elif not placed[key]:
                        kept.append(f"{key}={updates[key]}")
                        placed[key] = True
                for name, value in updates.items():
                    if not placed[name] and value is not None:
                        kept.append(f"{name}={value}")
                prior_mode = stat.S_IMODE(path.stat().st_mode) if old is not None else None
                mode = 0o600 if private or prior_mode is None else prior_mode
                if private and old is not None and all(_read_dotenv(path).get(name) == value for name, value in updates.items()):
                    if prior_mode == mode:
                        return False
                    _replace_file(path, old, mode=mode)
                    return True
                _replace_file(path, "\n".join(kept) + "\n" if kept else "", mode=mode)
                return True
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def set_dotenv(home: Path, name: str, value: str | None) -> None:
    """Set one secret in ``home/.env``, or drop it with None, leaving every other line as it was. The file is replaced
    atomically and keeps its mode (0600 when new). The value is only ever written, never returned."""
    set_dotenv_many(home, {name: value})


def starter_config() -> dict:
    starter = resources.files("dom").joinpath("starter_home", "config.toml")
    return tomllib.loads(starter.read_text(encoding="utf-8"))


def load_config(home: Path) -> Config:
    return validate_config(home, tomllib.loads((home / "config.toml").read_text()))


def _table(value: object) -> object:
    """An endpoint as its table: built in code it is a model, read from config.toml a dict."""
    return value.model_dump(exclude_none=True) if isinstance(value, BaseModel) else value


def fold_legacy_fallback(models: dict) -> dict:
    """Read the backup chat role of earlier versions (`[models.fallback]`, before that `[models.chat_fallback]`) as
    the last fallbacks of chat: chat always tried its own providers, then that role's primary and fallbacks, so the
    chain is unchanged. Without a chat table the backup role is the chat chain. `models` is not changed."""
    name = "fallback" if "fallback" in models else "chat_fallback"  # the older name counts only without the newer
    if name not in models:
        return models
    legacy = _table(models[name])
    if not isinstance(legacy, dict):
        raise ValueError(f"models.{name} must be a table: the backup chat model, with base_url and model")
    if not isinstance(legacy.get("fallbacks", ()), list | tuple):
        raise ValueError(f"models.{name}.fallbacks must be a list of tables")
    models = {key: value for key, value in models.items() if key not in ("fallback", "chat_fallback")}
    if models.get("chat") is None:
        models["chat"] = legacy
        return models
    chat = _table(models["chat"])
    if not isinstance(chat, dict) or not isinstance(chat.get("fallbacks", ()), list | tuple):
        return {**models, name: legacy}  # unfolded, so validation names chat's own mistake
    backups = [{key: value for key, value in legacy.items() if key != "fallbacks"}, *legacy.get("fallbacks", ())]
    models["chat"] = {**chat, "fallbacks": [*chat.get("fallbacks", ()), *backups]}
    return models


def validate_config(home: Path, raw: dict) -> Config:
    """Apply starter defaults and validate an instance's parsed TOML table."""
    defaults = starter_config()["models"]
    models = {key: defaults[key] for key in ("triage", "media", "drafting")}
    models.update(raw.get("models", {}))
    if "search" in models and isinstance(models["search"], dict):
        search_raw = models["search"]
        # An OpenRouter search table (the only kind before v0.8.2) keeps taking omitted fields from the starter.
        if search_raw.get("provider") in (None, "openrouter"):
            models["search"] = {**defaults["search"], **search_raw}
    desktop = raw.get("desktop", {})
    mode = desktop.get("mode")
    if mode is None:
        hosts = [host.get("mode") for host in desktop.get("hosts", []) if isinstance(host, dict)]
        # Listing hosts turns the desktop on; the mode key can still switch it off.
        mode = ("local" if "local" in hosts else "remote") if hosts else Config.model_fields["desktop_mode"].default
    return Config.model_validate({**raw, "home": home, "models": models, "desktop_mode": mode})


_OWNER_LINE = re.compile(r"^\s*owner_id\s*=.*$", re.MULTILINE)
_FIRST_TABLE = re.compile(r"^\s*\[", re.MULTILINE)


@contextmanager
def config_write_lock(home: Path):
    """Serialize short config commits across the bot, dashboard and host commands."""
    fd = os.open(home / ".config.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def save_owner(home: Path, owner_id: int) -> None:
    """Set the root-level ``owner_id`` in config.toml, leaving every other line as it was.

    The new text is parsed and checked before it replaces the file (atomically), and the file is
    checked again afterwards, so a claim is never reported for an owner that was not saved.
    """
    path = home / "config.toml"
    text = path.read_text()
    line = f"owner_id = {owner_id}"
    table = _FIRST_TABLE.search(text)
    at = table.start() if table else len(text)
    root, rest = text[:at], text[at:]  # a key inside a [table] is not the root key
    if _OWNER_LINE.search(root):
        root = _OWNER_LINE.sub(line, root, count=1)
    else:
        if root and not root.endswith("\n"):
            root += "\n"
        root += f"{line}\n" + ("\n" if rest else "")
    new_text = root + rest
    if tomllib.loads(new_text).get("owner_id") != owner_id:
        raise ValueError("could not set owner_id in config.toml")
    _replace_file(path, new_text)
    if tomllib.loads(path.read_text()).get("owner_id") != owner_id:
        raise ValueError("owner_id was not saved to config.toml")


def _replace_file(path: Path, text: str, *, mode: int | None = None, durable: bool = True) -> None:
    """Atomically replace `path`. `durable` waits for the disk (fsync), which can take seconds on an SD card:
    a backup copy that a crash may lose skips it."""
    if mode is None:
        mode = stat.S_IMODE(path.stat().st_mode)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as file:
        temp = Path(file.name)
        try:
            os.fchmod(file.fileno(), mode)
            file.write(text.encode("utf-8"))
            file.flush()
            if durable:
                os.fsync(file.fileno())
            file.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def _url_hosts(raw: dict):
    """Each URL-valued key that names a host, as (key path, table, field): model base URLs and desktop sandbox URLs."""
    for name, endpoint in (raw.get("models") or {}).items():
        if isinstance(endpoint, dict) and isinstance(endpoint.get("base_url"), str):
            yield f"models.{name}.base_url", endpoint, "base_url"
        if isinstance(endpoint, dict) and isinstance(endpoint.get("fallbacks"), list):
            for index, provider in enumerate(endpoint["fallbacks"]):
                if isinstance(provider, dict) and isinstance(provider.get("base_url"), str):
                    yield f"models.{name}.fallbacks[{index}].base_url", provider, "base_url"
    desktop = raw.get("desktop") or {}
    if isinstance(desktop.get("url"), str):
        yield "desktop.url", desktop, "url"
    for number, host in enumerate(desktop.get("hosts") or []):
        if isinstance(host, dict) and isinstance(host.get("url"), str):
            yield f"desktop.hosts.{host.get('name', number)}.url", host, "url"


def host_places(raw: dict) -> dict[str, list[str]]:
    """Each host named by a model or desktop URL or a desktop LAN probe, with the keys that name it."""
    places: dict[str, list[str]] = {}
    for key, table, field in _url_hosts(raw):
        try:
            host = urlsplit(table[field]).hostname
        except ValueError:
            host = None
        if host:
            places.setdefault(host, []).append(key)
    for target in (raw.get("desktop") or {}).get("lan_probes") or []:
        if isinstance(target, str) and ":" in target:
            places.setdefault(target.rpartition(":")[0], []).append("desktop.lan_probes")
    return {host: list(dict.fromkeys(keys)) for host, keys in places.items()}


def _moved(raw: dict, old: str, new: str) -> dict:
    """`raw` with IPv4 host `old` replaced by `new` in model and desktop URLs and LAN probes."""
    raw = copy.deepcopy(raw)
    for _, table, field in _url_hosts(raw):
        parts = urlsplit(table[field])
        if parts.hostname == old:
            table[field] = urlunsplit(parts._replace(netloc=parts.netloc.replace(old, new, 1)))
    desktop = raw.get("desktop") or {}
    if isinstance(desktop.get("lan_probes"), list):
        desktop["lan_probes"] = [
            f"{new}:{target.rpartition(':')[2]}" if isinstance(target, str) and target.rpartition(":")[0] == old
            else target for target in desktop["lan_probes"]
        ]
    return raw


def replace_host(home: Path, old: str, new: str) -> None:
    """Move a LAN host from one IPv4 address to another in config.toml, leaving every other line as it was.

    The edited text must parse to exactly the expected change, or nothing is written.
    """
    old, new = str(ipaddress.IPv4Address(old)), str(ipaddress.IPv4Address(new))
    path = home / "config.toml"
    text = path.read_text()
    raw = tomllib.loads(text)
    expected = _moved(raw, old, new)
    if expected == raw:
        raise ValueError(f"config.toml no longer uses {old}")
    new_text = re.sub(rf"(?<![\w.-]){re.escape(old)}(?![\w-]|\.\w)", new, text)
    if tomllib.loads(new_text) != expected:
        raise ValueError(f"config.toml uses {old} somewhere else too; change it by hand")
    validate_config(home, expected)
    _replace_file(path, new_text)
