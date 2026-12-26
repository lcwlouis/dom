"""Owner settings JSON contract: models, providers and permissions.

GET /api/models returns ModelSettings. POST /api/models replaces one ModelUpdate
role and returns ModelSettings. POST /api/models/test takes ProviderTest and
returns TestResult. Index 0 is the role's primary, followed by its own fallbacks. Triage (Jev, a decision model)
is edited and tested like a role, with fallbacks but no effort; its test is a real decisions request. The backup chat
role of earlier versions is chat's own fallbacks now (dom.config.fold_legacy_fallback); a chat save writes it there.
ModelSettings.providers lists the saved `[providers.<name>]` tables plus every other address the roles use;
dom/web/provider_settings.py adds, edits, tests and removes them and fetches their model lists.
For search, omitting index (null) tests the saved chain in order and reports
which provider answered. GET /api/permissions returns Permissions; POST
/api/permissions sets one PermissionUpdate and returns Permissions. Every POST
takes the GET revision (a hash of config.toml, shared by both GETs) so a stale
page cannot modify or test a moved slot. POST /api/permissions/desktop-steps sets
the step budget of the owner's desktop tasks (DesktopStepsUpdate) and returns Permissions.
POST /api/permissions/level sets one control to Off, Ask first or Allow (LevelUpdate, K2): a switch against the file's
revision, or a desktop or Google action against that action's own `level_revision`.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import tomllib
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import timezone
from functools import cache
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Annotated, Literal, TypeVar, get_args
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
import tomlkit
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from dom.config import AUTO_EFFORT, AUTO_EFFORT_ERROR, config_write_lock
from dom.config import (
    ACP_NO_TOOLS_OFF,
    DEEPSEEK_EFFORT_ERROR,
    MAX_BOT_DEPTH_LIMIT,
    MAX_BOT_REPLY_INTERVAL_SECONDS,
    MAX_DESKTOP_STEPS,
    MAX_TRIAGE_CONFIDENCE,
    TuningPin,
    MEDIA_ADDRESS_RULE,
    MEDIA_KEY_RULE,
    MEDIA_PROVIDER_KEY_RULE,
    MIN_BOT_DEPTH_LIMIT,
    MIN_BOT_REPLY_INTERVAL_SECONDS,
    MIN_DESKTOP_STEPS,
    MIN_TRIAGE_CONFIDENCE,
    MODEL_ROLES,
    SEARCH_KINDS,
    SEARCH_PROVIDERS,
    STUDIO_CHAINS,
    MEDIA_BASE_URLS,
    Config,
    DataPolicy,
    ProviderEndpoint,
    ProviderKind,
    ProviderType,
    SearchProvider,
    StudioChain,
    StudioFallback,
    _replace_file,
    fold_legacy_fallback,
    set_dotenv_many,
    validate_config,
)
from dom import access, model_lists
from dom.desktop.permissions import DesktopAction
from dom.review import CHANGED, ReviewChanged
from dom import effort
from dom.adapters import Generic, adapter_for
from dom.cross_chat import RELAY_SETTING
from dom.doctor import _probe_hint, is_zdr_refusal
from dom.effort import TurnEffort
from dom.embedding import EmbeddingProvider
from dom.jev import DEFAULT_BASE_URL as DECISIONS_BASE_URL, JevClient, JevUnavailable
from dom.llm import ChatClient, FallbackClient, MissingProviderKey, ProviderBudgetError, openrouter_host, turn_effort
from dom.provider_budget import budget_line
from dom.search import PROVIDER_INFO, NoResults, SearchClient, SearchOutcome, search_provider_kind
from dom.secret_patterns import API_KEY, BEARER_TOKEN, TELEGRAM_BOT_TOKEN
from dom.usage import ModelCallSkipped, is_local_url, model_request, on_own_network, provider_address, unroutable_address
from dom.studio.policy import switch_servable
from dom.studio.profile import PROFILE_AT
from dom.web.shared import _bounded_stream, owner_app

if TYPE_CHECKING:
    from dom.telegram.handlers import App

router = APIRouter()
API_PATH = "/api/models"
PERMISSIONS_PATH = "/api/permissions"
DESKTOP_STEPS_PATH = PERMISSIONS_PATH + "/desktop-steps"
DESKTOP_STEPS = ("desktop", "max_steps")
PROFILE_INTERVAL_PATH = PERMISSIONS_PATH + "/profile-interval"
PROFILE_INTERVAL = ("studio", "profile_photo_every_days")
REPLY_CONTROLS_PATH = PERMISSIONS_PATH + "/reply-controls"
JOBS_LIMITS_PATH = PERMISSIONS_PATH + "/jobs"
PINGS_PATH = PERMISSIONS_PATH + "/between-chats"
PINGS = ("between_chats", "pings")
FOLLOW_UPS_PATH = PINGS_PATH + "/follow-ups"
FOLLOW_UPS = ("between_chats", "follow_ups")
PASS_ON_PATH = PINGS_PATH + "/pass-on"
PASS_ON = ("between_chats", "pass_on")
LEVEL_PATH = PERMISSIONS_PATH + "/level"
MAX_JOB_SPEND_USD = 100_000.0
MAX_JOB_ACTIVE_LIMIT = 1_000
# Serialises the dashboard's config.toml writes, which run in a thread.
_CONFIG_WRITE = asyncio.Lock()
JSON_POSTS = {
    API_PATH, API_PATH + "/test", PERMISSIONS_PATH, DESKTOP_STEPS_PATH, PROFILE_INTERVAL_PATH, REPLY_CONTROLS_PATH, PINGS_PATH,
    JOBS_LIMITS_PATH, FOLLOW_UPS_PATH, PASS_ON_PATH, LEVEL_PATH,
}
MAX_BODY = 32 * 1024
MAX_FALLBACKS = 5
URL_RULE = ("Use an HTTPS API base URL without credentials, a query or a fragment. "
            "HTTP is accepted only for localhost, a private address or a local network name.")
TEST_TIMEOUT = 8
ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]{0,63}")
REVISION = r"^[a-f0-9]{64}$"
CREDENTIAL_PATTERNS = (API_KEY, BEARER_TOKEN, TELEGRAM_BOT_TOKEN)
# Decision models (Jev's decisions API) edited beside the routing roles: a primary and fallbacks, no effort.
DECISION_ROLES = ("triage",)
SettingsRole = Literal["chat", "media", "drafting", "search", "escalation", "embedding", "triage"]
# Roles that may be left unset; the others always have a primary.
CLEARABLE_ROLES = ("search", "escalation", "embedding")
SETTINGS_ROLES = get_args(SettingsRole)
assert SETTINGS_ROLES == (*MODEL_ROLES, *DECISION_ROLES)


def _looks_like_secret(value: str) -> bool:
    return any(pattern.search(value) for pattern in CREDENTIAL_PATTERNS)


def _validate_url(value: str) -> str:
    if not value or any(char.isspace() or ord(char) < 32 or char in "\\?#" for char in value):
        raise ValueError(URL_RULE)
    try:
        parts = urlsplit(value)
        port = parts.port
        parsed = httpx.URL(value)
        if (
            parts.scheme in ("http", "https") and parts.hostname and parsed.host
            and parts.username is None and "%" not in parts.netloc and not parts.netloc.endswith(":")
            and (port is None or port > 0) and not _looks_like_secret(value)
            and not unroutable_address(parsed.host)
            and (parts.scheme == "https" or on_own_network(parsed.host))
        ):
            return value
    except (ValueError, httpx.InvalidURL):
        pass
    raise ValueError(URL_RULE)


class ProviderInput(ProviderEndpoint):
    model_config = ConfigDict(extra="forbid")

    @field_validator("base_url")
    @classmethod
    def _url(cls, value: str) -> str:
        return _validate_url(value)

    @field_validator("model")
    @classmethod
    def _model(cls, value: str) -> str:
        if any(char.isspace() or not char.isprintable() for char in value) or _looks_like_secret(value):
            raise ValueError("Enter a model ID without spaces or credentials.")
        return value

    @field_validator("tuning")
    @classmethod
    def _tuning(cls, value: object) -> object:
        if value is not None:
            raise ValueError("Add measured reply hints in config.toml.")
        return value

    @field_validator("api_key_env")
    @classmethod
    def _key_env(cls, value: str | None) -> str | None:
        if value is not None and (not ENV_NAME.fullmatch(value) or _looks_like_secret(value)):
            raise ValueError("Enter an environment variable name or leave it unset.")
        return value


def _validate_slot_for_role(role: SettingsRole, slot: ProviderInput) -> ProviderInput:
    if slot.reasoning_effort == AUTO_EFFORT and role in ("media", "drafting", "escalation"):
        raise ValueError(AUTO_EFFORT_ERROR)
    if role in DECISION_ROLES:
        if slot.provider is not None or slot.reasoning_effort is not None:
            raise ValueError("Triage takes a decisions endpoint, a model ID and a key variable only.")
        if not slot.model:
            raise ValueError("Enter a model ID without spaces or credentials.")
        return slot
    if role != "search":
        if slot.provider is not None:
            raise ValueError("Only the search role accepts a search provider type.")
        if role == "embedding" and slot.reasoning_effort is not None:
            raise ValueError("Embedding models do not take a reasoning effort.")
        if not slot.model:
            raise ValueError("Enter a model ID without spaces or credentials.")
        return slot
    kind = search_provider_kind(slot)
    if slot.reasoning_effort is not None:
        raise ValueError("Search providers do not take a reasoning effort.")
    if kind == "openrouter":
        if not slot.model:
            raise ValueError("Enter a model ID without spaces or credentials.")
    else:
        if slot.model:
            raise ValueError("Leave model ID empty for SearXNG, DeepSeek web search and Tavily.")
    if kind in ("deepseek", "tavily", "firecrawl") and not slot.api_key_env:
        raise ValueError("Enter an API key variable for this cloud search provider.")
    return slot.model_copy(update={"provider": kind})


class ModelUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str = Field(pattern=REVISION)
    role: SettingsRole
    primary: ProviderInput | None
    fallbacks: list[ProviderInput] = Field(max_length=MAX_FALLBACKS)

    @model_validator(mode="after")
    def _validate_role_slots(self) -> ModelUpdate:
        if self.primary is None and (self.role not in CLEARABLE_ROLES or self.fallbacks):
            raise ValueError("Only search, escalation and embedding may be left empty.")
        if self.primary is not None:
            self.primary = _validate_slot_for_role(self.role, self.primary)
        self.fallbacks = [_validate_slot_for_role(self.role, provider) for provider in self.fallbacks]
        return self


class KeyPairing(ValueError):
    """A key variable would be sent to a host it was never paired with."""


def _address(url: str) -> str | None:
    """Scheme, host and port: a key paired with an https endpoint doesn't follow it to http on the same host."""
    try:
        parsed = httpx.URL(url)
        return f"{parsed.scheme}://{provider_address(parsed)}"
    except httpx.InvalidURL:
        return None


def _keyed_routes(config: Config) -> list:
    """Everything in config.toml that sends a key variable to an address, after the starter defaults are applied."""
    return [*(endpoint for _, endpoint in config.model_endpoints()), *config.provider_setups.values(),
            *config.studio.fallbacks]


def _paired(config: Config) -> dict[str, set[str | None]]:
    paired: dict[str, set[str | None]] = {}
    for endpoint in _keyed_routes(config):
        if endpoint.api_key_env:
            paired.setdefault(endpoint.api_key_env, set()).add(_address(endpoint.base_url))
    return paired


@cache
def _preset_owners() -> dict[str, tuple[str, frozenset[str | None]]]:
    """Each key variable a preset defines, with the preset's name and the addresses it ships at."""
    owners: dict[str, tuple[str, frozenset[str | None]]] = {}
    for preset in PROVIDER_PRESETS:
        if preset.api_key_env and preset.base_url:
            label, addresses = owners.get(preset.api_key_env, (preset.name, frozenset()))
            owners[preset.api_key_env] = (label, addresses | {_address(preset.base_url)})
    return owners


def known_key_pairs() -> frozenset[tuple[str, str | None]]:
    """The (key variable, address) pairs Dom ships as presets: a service's own variable name at the service's own
    address. A variable that already holds a value may be bound to such an address, because the key is going to the
    service that issued it."""
    return frozenset((name, address) for name, (_, addresses) in _preset_owners().items() for address in addresses)


def _check_preset_name(name: str | None, address: str | None) -> None:
    """A preset's own key variable (OPENROUTER_API_KEY, GROQ_API_KEY, ...) goes only to that preset's hosts, whatever
    .env holds, so a blank key variable that takes the starter's cannot leak it either."""
    owner = _preset_owners().get(name or "")
    if owner and address not in owner[1]:
        raise KeyPairing(f"{name} belongs to {owner[0]}; use a different key variable for another host.")


def _check_effective_keys(disk: Config, saved: Config) -> None:
    """The rule _check_keys applies to what the owner typed, applied to what the saved file will actually route:
    the starter defaults can fill in a key the owner left blank (an OpenRouter search table takes
    OPENROUTER_API_KEY), so a preset's variable must not reach a host that isn't the preset's, and a key variable
    that holds a value must not reach a host config.toml doesn't pair it with. A hand-edited pairing that breaks
    the first rule loads fine and refuses the save until the slot carrying it is replaced."""
    paired = _paired(disk)
    for endpoint in _keyed_routes(saved):
        name, address = endpoint.api_key_env, _address(endpoint.base_url)
        _check_preset_name(name, address)
        if name and address not in paired.get(name, ()) and disk.secret(name) and (name, address) not in known_key_pairs():
            raise KeyPairing(
                f"This change would send {name} to {address}, which it isn't paired with "
                "(a slot left without a key variable can take the starter's). Give that address its own key variable, "
                "or edit config.toml by hand.")


def _check_keys(disk: Config, providers: list[ProviderEndpoint]) -> None:
    """A key variable may go only to the scheme://host:port that config.toml already pairs it with, in a model
    role or a saved `[providers.<name>]` table (so triage's
    key is allowed on its paired host such as https://openrouter.ai, but not elsewhere). A preset's own variable
    goes only to that preset's hosts (`_check_preset_name`), and may always go there. Any other new name may be used
    for one host, unless it already holds a value, names a non-model instance credential (the bot token, desktop
    keys, KLIPY_API_KEY, or an unpaired JEV_API_KEY), or belongs to another host. Pairing an existing key with any
    other new host stays a hand edit of config.toml."""
    paired = _paired(disk)
    instance = disk.model_copy(update={"models": {}, "provider_setups": {}}).secret_names()
    claimed: dict[str, set[str | None]] = {}
    for provider in providers:
        name, address = provider.api_key_env, _address(provider.base_url)
        if not name:
            continue
        _check_preset_name(name, address)
        if address in paired.get(name, ()) or name in _preset_owners():
            continue
        if name in paired:
            raise KeyPairing(
                "That key variable is already used for a different host. To pair an existing key with a new host, "
                "edit config.toml by hand.")
        if name in instance:
            raise KeyPairing(
                "That key variable holds another credential and cannot be used for a provider here. "
                "To use it anyway, edit config.toml by hand.")
        if disk.secret(name):  # a variable that already holds a value never gains a host here (no laundering via remove + re-add)
            raise KeyPairing(
                "That key variable already holds a value, so it can't be pointed at a new host from the dashboard. "
                "Use a new variable name and add its value to .env afterwards, or edit config.toml by hand.")
        if len(claimed.setdefault(name, set()) | {address}) > 1:
            raise KeyPairing("A new key variable can be used for one host only.")
        claimed[name].add(address)


class SearchProviderInfo(BaseModel):
    id: SearchProvider
    label: str
    default_base_url: str
    default_api_key_env: str
    needs_model: bool
    needs_key: bool
    data_retention: str
    policy_url: str | None = None
    policy_label: str | None = None


class CapabilitiesView(BaseModel):
    """Which controls a provider supports (dom.adapters.Capabilities), so the dashboard offers nothing it can't use.

    `effort` is `per_model` (offer the reasoning effort for a model whose list entry says it reasons, with that
    entry's levels; a server whose list is silent never gets it), `fixed` (always `efforts`) or `unsupported` (never).
    `default_effort` is what the provider does when no effort is sent; "none" means thinking stays off.
    `listing` says whether the provider has a model list to fetch."""

    effort: Literal["per_model", "fixed", "unsupported"]
    efforts: list[str] = []
    default_effort: str | None = None
    listing: bool


NO_EFFORT_ROLES = ("search", "embedding", *DECISION_ROLES)


def capabilities_view(kind: ProviderKind, type_: ProviderType, base_url: str, role: str = "") -> CapabilitiesView:
    """What the provider at an address supports, for a chat provider or a role slot. Only chat providers reason, and
    not for the roles that take no effort (search, embedding, triage)."""
    listing = model_lists.listable(kind, type_, base_url)
    if type_ != "chat" or role in NO_EFFORT_ROLES:
        return CapabilitiesView(effort="unsupported", listing=listing)
    caps = adapter_for(base_url).capabilities
    return CapabilitiesView(effort=caps.effort, efforts=list(caps.efforts), default_effort=caps.default_effort, listing=listing)


class ProviderView(ProviderEndpoint):
    kind: Literal["local", "cloud"]
    key_set: bool
    capabilities: CapabilitiesView | None = None
    data_retention: str | None = None
    policy_url: str | None = None
    policy_label: str | None = None


class RoleView(BaseModel):
    primary: ProviderView | None
    fallbacks: list[ProviderView]


class ProviderUse(BaseModel):
    """A slot that uses a provider: a role's chain position, or a studio backup chain's (voice, image, video)."""

    role: SettingsRole | StudioChain
    index: int


class ProviderSetupView(BaseModel):
    """A provider: a saved `[providers.<name>]` table, or (saved=False) an address a role uses that isn't saved yet."""

    name: str
    kind: ProviderKind
    type: ProviderType
    base_url: str
    api_key_env: str | None
    key_set: bool
    is_local: bool
    saved: bool
    listable: bool
    uses: list[ProviderUse]
    capabilities: CapabilitiesView


class StudioFallbackView(BaseModel):
    """One cloud backup for the local studio ([[studio.<chain>_fallbacks]]); a Gemini voice needs paid=true to run."""

    provider: str
    model: str
    api_key_env: str
    key_set: bool
    paid: bool
    voice: str | None = None
    supports_reference: bool
    allow_without_reference: bool
    data_policy: DataPolicy


class ProviderPreset(BaseModel):
    name: str
    base_url: str
    api_key_env: str | None = None
    kind: ProviderKind = "openai"
    type: ProviderType = "chat"
    model: str | None = None
    capabilities: CapabilitiesView


def _preset(name: str, base_url: str, api_key_env: str | None = None, kind: ProviderKind = "openai",
            type: ProviderType = "chat", model: str | None = None) -> ProviderPreset:
    return ProviderPreset(name=name, base_url=base_url, api_key_env=api_key_env, kind=kind, type=type, model=model,
                          capabilities=capabilities_view(kind, type, base_url))


# Chat presets use the OpenAI-compatible endpoint, including DeepSeek (the separate "deepseek" kind in this editor is
# for search). OpenRouter comes once per type, each with its own key variable: a media key may take a looser data
# policy, so it never serves chat. Each search service is a preset too, so the list covers every service the Service
# menu offers. SearXNG is self-hosted, so its preset leaves the address for the owner.
PROVIDER_PRESETS = (
    _preset("OpenRouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "openrouter"),
    _preset("OpenRouter media", MEDIA_BASE_URLS["openrouter"], "OPENROUTER_MEDIA_API_KEY", "openrouter", "media"),
    _preset("OpenRouter decisions", DECISIONS_BASE_URL, "OPENROUTER_API_KEY", "openrouter", "decisions"),
    _preset("Google Gemini media", MEDIA_BASE_URLS["gemini"], "GEMINI_MEDIA_API_KEY", "gemini", "media"),
    _preset("OpenAI", "https://api.openai.com/v1", "OPENAI_API_KEY"),
    _preset("Anthropic", "https://api.anthropic.com/v1", "ANTHROPIC_API_KEY", "anthropic"),
    _preset("Google Gemini", "https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
    _preset("Groq", "https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    _preset("DeepSeek", "https://api.deepseek.com", "DEEPSEEK_API_KEY", model="deepseek-flash"),
    _preset("Mistral", "https://api.mistral.ai/v1", "MISTRAL_API_KEY"),
    _preset("Together", "https://api.together.ai/v1", "TOGETHER_API_KEY"),
    _preset("Fireworks", "https://api.fireworks.ai/inference/v1", "FIREWORKS_API_KEY"),
    _preset("Ollama", "http://localhost:11434/v1"),
    _preset("LM Studio", "http://localhost:1234/v1"),
    _preset("llama.cpp", "http://llama-server:8080/v1"),
    _preset("vLLM", "http://vllm:8000/v1"),
    *(
        _preset(info.label.partition(" (")[0], info.default_base_url, info.default_api_key_env or None, info.id, "search")
        for info in (PROVIDER_INFO[name] for name in SEARCH_KINDS)
    ),
)


class ModelSettings(BaseModel):
    revision: str
    # Routing roles, then the decision roles (triage), each a primary and its fallbacks.
    roles: dict[SettingsRole, RoleView]
    providers: list[ProviderSetupView]
    provider_presets: tuple[ProviderPreset, ...] = PROVIDER_PRESETS
    studio: dict[StudioChain, list[StudioFallbackView]]
    search_providers: list[SearchProviderInfo]
    restart_required: bool


class ProviderTest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str = Field(pattern=REVISION)
    role: SettingsRole
    index: int | None = Field(None, ge=0)

    @model_validator(mode="after")
    def _index_required_except_search(self) -> ProviderTest:
        if self.role != "search" and self.index is None:
            raise ValueError("Choose a provider slot to test.")
        return self


class TestResult(BaseModel):
    ok: bool
    latency_ms: int
    reply: str | None = None
    error: str | None = None
    provider: str | None = None


@dataclass(frozen=True)
class Snapshot:
    config: Config
    text: str

    @property
    def revision(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


def _snapshot(home: Path) -> Snapshot:
    try:
        text = (home / "config.toml").read_bytes().decode("utf-8")
        return Snapshot(validate_config(home, tomllib.loads(text)), text)
    except (OSError, ValueError, TypeError, AttributeError):
        raise HTTPException(409, "Fix config.toml before editing settings.") from None


def _check_revision(current: Snapshot, revision: str) -> None:
    if current.revision != revision:
        raise HTTPException(409, "Configuration changed. Reload settings and try again.")


def _dump_slot(role: SettingsRole, provider: ProviderEndpoint) -> dict:
    data = provider.model_dump(exclude_none=True, exclude={"fallbacks"})
    if role == "search" and search_provider_kind(provider) != "openrouter":
        data.pop("model", None)
    return data


def _kept(table) -> dict[tuple[str, str], dict]:
    """The `input` and `stream_draft_page` settings in a role's saved table (and its fallbacks), by provider address and
    model: the dashboard's forms don't carry them, so a save puts them back on the providers that stay. A later entry for
    the same provider wins, field by field."""
    found: dict[tuple[str, str], dict] = {}
    if table is None:
        return found
    for entry in (table, *table.get("fallbacks", ())):
        if "base_url" not in entry:
            continue
        overrides = {}
        if entry.get("input") is not None:
            overrides["input"] = tuple(entry["input"])
        if isinstance(entry.get("stream_draft_page"), bool):
            overrides["stream_draft_page"] = entry["stream_draft_page"]
        if overrides:
            key = (str(entry["base_url"]), str(entry.get("model", "")))
            found[key] = found.get(key, {}) | overrides
    return found


def _kept_pins(table, slots: list[ProviderEndpoint]) -> list[TuningPin | None]:
    """The reply-hint pin each new slot keeps from the saved chain `table`. A pin is an approval of one route (address,
    model and key variable), so it stays only where that route is named once before and once after, at the same place.
    Anything moved, renamed, removed from above, or ambiguous loses it: run `dom bench tailor` again."""
    old = [] if table is None else [table, *table.get("fallbacks", ())]
    before = [(str(entry.get("base_url", "")), str(entry.get("model", "")), str(entry.get("api_key_env") or ""))
              for entry in old]
    after = [(slot.base_url, slot.model, slot.api_key_env or "") for slot in slots]
    pins: list[TuningPin | None] = []
    for index, route in enumerate(after):
        pin = None
        if index < len(before) and before[index] == route and before.count(route) == 1 and after.count(route) == 1:
            pin = old[index].get("tuning")
        pins.append(None if pin is None else TuningPin.model_validate(dict(pin)))
    return pins


def set_role(document: tomlkit.TOMLDocument, role: SettingsRole, slots: list[ProviderEndpoint]) -> None:
    """Write one role's whole chain into config.toml's document, or drop the role when `slots` is empty."""

    def models():
        # A fresh view per step: when other tables sit between the [models.*] ones, tomlkit's view of them goes stale
        # after a write (it forgets a key it just inserted), so one view must never span two writes.
        return document["models"]

    kept = _kept(models().get(role))
    saved = models().get(role)
    legacy = [name for name in ("fallback", "chat_fallback") if name in models()]
    if legacy:
        # The backup chat role of earlier versions is read as chat's last fallbacks (fold_legacy_fallback), and any
        # save writes it there. A chat save's chain already holds it, so only its preserved overrides are kept.
        plain = {name: models()[name].unwrap() for name in ("chat", *legacy) if name in models()}
        for name in legacy:
            models().pop(name)
        if role == "chat":
            saved = fold_legacy_fallback(plain).get("chat")
            for name in legacy:
                for key, overrides in _kept(plain[name]).items():
                    kept[key] = overrides | kept.get(key, {})
        elif "chat" in plain:
            # Append the folded backups to chat's own table, so its comments and layout stay as the owner wrote them.
            added = fold_legacy_fallback(plain)["chat"]["fallbacks"][len(plain["chat"].get("fallbacks", ())):]
            chat = models()["chat"]
            if "fallbacks" in chat:
                for backup in added:
                    chat["fallbacks"].append(tomlkit.item(backup))
            else:
                chat["fallbacks"] = tomlkit.item(added)
        else:
            models()["chat"] = fold_legacy_fallback(plain)["chat"]

    def restore(slot: ProviderEndpoint) -> ProviderEndpoint:
        overrides = kept.get((slot.base_url, slot.model), {})
        updates = {field: value for field, value in overrides.items() if getattr(slot, field) is None}
        return slot.model_copy(update=updates) if updates else slot

    # A pin carried in on a slot (a provider moved to a new address or key) is never written: only the saved one is.
    slots = [restore(slot).model_copy(update={"tuning": pin})
             for slot, pin in zip(slots, _kept_pins(saved, slots), strict=True)]
    if not slots:
        models().pop(role, None)
    else:
        primary = _dump_slot(role, slots[0])
        if slots[1:]:
            primary["fallbacks"] = [_dump_slot(role, provider) for provider in slots[1:]]
        models()[role] = primary


def set_backups(document: tomlkit.TOMLDocument, studio_chain: StudioChain, backups: list[StudioFallback]) -> None:
    """Write one studio backup chain ([[studio.<chain>_fallbacks]]) into config.toml's document, or drop it."""
    if "studio" not in document:
        document["studio"] = tomlkit.table()
    key = f"{studio_chain}_fallbacks"
    if backups:
        tables = tomlkit.aot()
        for item in backups:
            tables.append(tomlkit.item(item.model_dump(exclude_defaults=True)))
        document["studio"][key] = tables
    else:
        document["studio"].pop(key, None)


def validated(current: Snapshot, document: tomlkit.TOMLDocument) -> Snapshot:
    text = tomlkit.dumps(document)
    try:
        saved = Snapshot(validate_config(current.config.home, tomllib.loads(text)), text)
    except ValidationError as exc:
        # These validation messages use trusted templates and tell the owner how to fix the setting.
        rules = (MEDIA_KEY_RULE.partition("{name}")[2], MEDIA_PROVIDER_KEY_RULE.partition("{name}")[2],
                 MEDIA_ADDRESS_RULE.partition("{url}")[0], DEEPSEEK_EFFORT_ERROR)
        message = next(
            (error["msg"] for error in exc.errors(include_input=False) if any(rule in error["msg"] for rule in rules)),
            None,
        )
        if message is None:
            raise
        raise HTTPException(422, message.removeprefix("Value error, ")) from None
    if "chat" not in saved.config.models:
        raise HTTPException(422, "Configure a primary chat provider.")
    try:
        _check_effective_keys(current.config, saved.config)
    except KeyPairing as exc:
        raise HTTPException(422, str(exc)) from None
    return saved


TYPE_NAMES = {"chat": "a chat", "media": "a media", "decisions": "a decisions", "search": "a web search"}


def _check_role_types(config: Config, role: SettingsRole, slots: list[ProviderEndpoint]) -> None:
    """A slot on a saved provider's address and key variable must use a provider of the role's type (E70); a custom
    address that matches no saved provider is still allowed."""
    for index, slot in enumerate(slots):
        matches = [(name, setup) for name, setup in config.provider_setups.items()
                   if same_url(setup.base_url, slot.base_url) and setup.api_key_env == (slot.api_key_env or None)]
        if matches and not any(kind_fits(setup.kind, setup.type, role, slot) for _, setup in matches):
            name, setup = matches[0]
            raise HTTPException(422, f"{_slot_label(index)}: {name} is {TYPE_NAMES[setup.type]} provider, which "
                                     f"{role} can't use. Pick a provider of the right type.")


def _submitted(current: Snapshot, update: ModelUpdate) -> list[ProviderEndpoint]:
    """The chain the form sent, refused when it was filled in from settings that have changed since."""
    _check_revision(current, update.revision)
    return [*([update.primary] if update.primary else []), *update.fallbacks]


def _check_submitted_keys(config: Config, submitted: list[ProviderEndpoint]) -> None:
    try:
        _check_keys(config, submitted)
    except KeyPairing as exc:
        raise HTTPException(422, str(exc)) from None


def _save(current: Snapshot, update: ModelUpdate) -> Snapshot:
    """The settings with `update` applied, validated but not written."""
    submitted = _submitted(current, update)
    _check_role_types(current.config, update.role, submitted)
    _check_submitted_keys(current.config, submitted)
    document = tomlkit.parse(current.text)
    set_role(document, update.role, submitted)
    saved = validated(current, document)
    # Starter defaults (e.g. OpenRouter search's default api_key_env) are filled in by validated();
    # re-check role types against the effective chain so an omitted key cannot land on a decisions provider.
    _check_role_types(saved.config, update.role, list(saved.config.providers(update.role)))
    return saved



async def commit(app: App, change: Callable[[Snapshot], Snapshot], failure: str) -> Snapshot:
    """Apply `change` to config.toml and the running routes, or to neither. The new settings and every client they
    route to are built before the file is replaced, so a route that can't be built keeps the old file and runtime.
    One config write at a time; the disk work runs off the loop, and a cancelled request still finishes the swap."""

    async def run() -> Snapshot:
        async with _CONFIG_WRITE:
            try:
                current = await asyncio.to_thread(_snapshot, app.config.home)
                saved = await asyncio.to_thread(change, current)
                chains = [name for name in STUDIO_CHAINS if getattr(current.config.studio, f"{name}_fallbacks")
                          != getattr(saved.config.studio, f"{name}_fallbacks")]
                routes = app.model_routes(saved.config, studio_chains=chains)
                await asyncio.to_thread(_write, current, saved)
            except (OSError, ValueError, httpx.InvalidURL):
                raise HTTPException(409, failure) from None
            app.use_model_routes(routes)
            return saved

    return await asyncio.shield(asyncio.ensure_future(run()))


def _write(current: Snapshot, saved: Snapshot) -> None:
    """Replace config.toml with a validated snapshot, keeping the first original and the last version beside it."""
    home = current.config.home
    path = home / "config.toml"
    with config_write_lock(home):
        if path.read_bytes() != current.text.encode("utf-8"):
            raise HTTPException(409, "Configuration changed. Reload settings and try again.")
        if saved.text == current.text:
            return
        if not (home / "config.toml.orig").exists():  # the file as it was before the first save from here
            _replace_file(home / "config.toml.orig", current.text, mode=0o600, durable=False)
        _replace_file(home / "config.toml.bak", current.text, mode=0o600, durable=False)
        _replace_file(path, saved.text)


def _provider_view(config: Config, endpoint: ProviderEndpoint, *, role: str = "") -> ProviderView:
    # Older hand-written files may include a credential where the settings API expects a name or URL.
    try:
        url = _validate_url(endpoint.base_url)
    except ValueError:
        url = ""
    host = httpx.URL(url).host if url else ""
    variable = endpoint.api_key_env or None
    if variable and (not ENV_NAME.fullmatch(variable) or _looks_like_secret(variable)):
        variable = None
    search_kind = search_provider_kind(endpoint) if role == "search" else None
    info = PROVIDER_INFO[search_kind] if search_kind else None
    return ProviderView(
        base_url=url,
        model="" if _looks_like_secret(endpoint.model) else endpoint.model,
        api_key_env=variable,
        key_set=_key_set(config, variable),
        kind="local" if host and on_own_network(host) else "cloud",
        reasoning_effort=endpoint.reasoning_effort,
        stream_draft_page=endpoint.stream_draft_page,
        capabilities=capabilities_view(*slot_kind(role, endpoint), url, role) if url else None,
        provider=search_kind,
        data_retention=info.data_retention if info else None,
        policy_url=info.policy_url if info else None,
        policy_label=info.policy_label if info else None,
    )


def _search_provider_infos() -> list[SearchProviderInfo]:
    return [SearchProviderInfo.model_validate(PROVIDER_INFO[name], from_attributes=True) for name in SEARCH_PROVIDERS]


def slot_kind(role: SettingsRole, endpoint: ProviderEndpoint) -> tuple[ProviderKind, ProviderType]:
    """The service and type a role's slot implies, for an address not saved under [providers] yet: triage is a
    decisions provider, search a search service (or OpenRouter chat, for OpenRouter's web search), the rest chat."""
    if role in DECISION_ROLES:
        return "openrouter", "decisions"
    if role == "search":  # its provider is explicit: an OpenRouter search route on any host stays OpenRouter
        kind = search_provider_kind(endpoint)
        return kind, "chat" if kind == "openrouter" else "search"
    return adapter_for(endpoint.base_url).kind, "chat"


TYPE_LABELS: dict[str, str] = {"chat": "", "media": "media", "decisions": "decisions", "search": ""}
KIND_LABELS: dict[str, str] = {"openrouter": "OpenRouter", "anthropic": "Anthropic", "gemini": "Google Gemini"} | {
    name: PROVIDER_INFO[name].label for name in ("searxng", "deepseek", "tavily", "firecrawl")
}


def kind_fits(kind: ProviderKind, type_: ProviderType, role: SettingsRole | StudioChain, endpoint) -> bool:
    """Whether a provider can serve the slot (E70): triage takes a decisions provider, a studio backup a media provider
    of its own service, search its own service (OpenRouter's search is a chat provider), the other roles chat."""
    if role in STUDIO_CHAINS:
        return type_ == "media" and kind == endpoint.kind
    if role in DECISION_ROLES:
        return type_ == "decisions"
    if role == "search":
        return kind == search_provider_kind(endpoint) and type_ in ("search", "chat")
    return type_ == "chat"


def _key_set(config: Config, variable: str | None) -> bool:
    try:
        return bool(variable and config.secret(variable))
    except (OSError, ValueError):
        return False


def same_url(a: str, b: str) -> bool:
    """Whether two base URLs name the same address: a trailing slash doesn't make a different provider."""
    return a.rstrip("/") == b.rstrip("/")


def _uses(config: Config) -> Iterator[tuple[SettingsRole | StudioChain, int, ProviderEndpoint | StudioFallback]]:
    """Every slot a provider can serve: each role's chain, then each studio backup chain."""
    for role in SETTINGS_ROLES:
        for index, endpoint in enumerate(config.providers(role)):
            yield role, index, endpoint
    for studio_chain in STUDIO_CHAINS:
        for index, backup in enumerate(getattr(config.studio, f"{studio_chain}_fallbacks")):
            yield studio_chain, index, backup


def _implied_kind(kind: ProviderKind, type_: ProviderType, base_url: str) -> ProviderKind:
    """A chat provider saved as OpenAI-compatible at Anthropic's or OpenRouter's address is that service: Dom has
    always spoken its own protocol to the address, so the dashboard names it by what it is."""
    return adapter_for(base_url).kind if type_ == "chat" and kind == "openai" else kind


def provider_catalog(config: Config) -> list[ProviderSetupView]:
    """Saved providers first, then each other address, key variable and type a role or studio backup uses, with every
    slot that uses it. One address and key is one provider per type (E70), and per search service."""
    found: dict[tuple[str, str | None, str, str | None], ProviderSetupView] = {}
    for name, setup in config.provider_setups.items():
        search_kind = setup.kind if setup.type == "search" else None
        kind = _implied_kind(setup.kind, setup.type, setup.base_url)
        found.setdefault((setup.base_url.rstrip("/"), setup.api_key_env, setup.type, search_kind), ProviderSetupView(
            name=name, kind=kind, type=setup.type, base_url=setup.base_url, api_key_env=setup.api_key_env,
            key_set=_key_set(config, setup.api_key_env), is_local=is_local_url(setup.base_url), saved=True,
            listable=model_lists.listable(kind, setup.type, setup.base_url), uses=[],
            capabilities=capabilities_view(kind, setup.type, setup.base_url),
        ))
    names = {view.name.lower() for view in found.values()}
    for role, index, slot in _uses(config):
        if role in STUDIO_CHAINS:
            kind, type_, base_url, variable = slot.kind, "media", slot.base_url, slot.api_key_env
            if not ENV_NAME.fullmatch(variable) or _looks_like_secret(variable):
                continue  # a hand-written variable the settings API can't show
            key_set = _key_set(config, variable)
        else:
            view = _provider_view(config, slot, role=role)
            if not view.base_url:  # a hand-written address the settings API can't show
                continue
            (kind, type_), base_url, variable, key_set = slot_kind(role, slot), view.base_url, view.api_key_env, view.key_set
        key = (base_url.rstrip("/"), variable, type_, kind if type_ == "search" else None)  # a trailing slash names the same address
        if key not in found:
            service = KIND_LABELS.get(kind) if kind != "openrouter" or openrouter_host(httpx.URL(base_url).host) else None
            label = " ".join(filter(None, (service or httpx.URL(base_url).host, TYPE_LABELS[type_])))
            base = re.sub(r"[^A-Za-z0-9 ._-]+", " ", label).strip()[:36] or "Provider"
            name, n = base, 2
            while name.lower() in names:
                name, n = f"{base} {n}", n + 1
            names.add(name.lower())
            found[key] = ProviderSetupView(
                name=name, kind=kind, type=type_, base_url=base_url, api_key_env=variable, key_set=key_set,
                is_local=is_local_url(base_url), saved=False, listable=model_lists.listable(kind, type_, base_url), uses=[],
                capabilities=capabilities_view(kind, type_, base_url),
            )
        found[key].uses.append(ProviderUse(role=role, index=index))
    return list(found.values())


def _studio_view(config: Config, item, secrets: frozenset[str]) -> StudioFallbackView:
    """A backup as the page shows it. A hand-edited config.toml may hold a credential where a model ID or a variable
    name belongs; such a field is shown blank."""
    def shown(value: str) -> str:
        return "" if _looks_like_secret(value) or any(secret in value for secret in secrets) else value

    return StudioFallbackView(**item.model_dump() | {"model": shown(item.model), "api_key_env": shown(item.api_key_env)},
                              key_set=_key_set(config, item.api_key_env))


def _settings(app: App, snapshot: Snapshot) -> ModelSettings:
    """The settings view. It reads .env (key states, secret filtering), so routes build it off the event loop."""
    config = snapshot.config
    secrets = model_lists.secret_values(config)
    roles = {}
    for role in SETTINGS_ROLES:
        primary, *fallbacks = config.providers(role) or (None,)
        roles[role] = RoleView(
            primary=_provider_view(config, primary, role=role) if primary else None,
            fallbacks=[_provider_view(config, provider, role=role) for provider in fallbacks],
        )
    return ModelSettings(
        revision=snapshot.revision,
        roles=roles,
        providers=provider_catalog(config),
        studio={
            chain: [_studio_view(config, item, secrets) for item in getattr(config.studio, f"{chain}_fallbacks")]
            for chain in STUDIO_CHAINS
        },
        search_providers=_search_provider_infos(),
        restart_required=any(config.providers(role) != app.config.providers(role) for role in SETTINGS_ROLES),
    )


Input = TypeVar("Input", bound=BaseModel)


def is_json(request: Request) -> bool:
    return request.headers.get("Content-Type", "").partition(";")[0].strip().lower() == "application/json"


async def _input(request: Request, model: type[Input], max_bytes: int = MAX_BODY) -> Input:
    if not is_json(request):
        raise HTTPException(415, "Expected application/json.")
    body = bytearray()
    async for chunk in _bounded_stream(request, max_bytes):
        body.extend(chunk)
    try:
        return model.model_validate_json(body)
    except ValidationError as exc:
        # Never echo submitted values or unknown field names in validation errors.
        if any(error["type"] == "extra_forbidden" for error in exc.errors(include_input=False)):
            detail = "Unexpected fields. Use only the documented settings fields."
        else:
            error = exc.errors(include_input=False, include_context=False, include_url=False)[0]
            detail = error["msg"]
            if error["type"] == "literal_error":
                detail = "Choose one of the supported values."
        raise HTTPException(422, detail) from None


@router.get(API_PATH)
async def read_models(request: Request) -> ModelSettings:
    app = owner_app(request)
    return await asyncio.to_thread(lambda: _settings(app, _snapshot(app.config.home)))


def _probe_tuple(role: SettingsRole, endpoint: ProviderEndpoint) -> tuple[str, str, str | None, str | None, str | None]:
    """What a probe sends: a slot whose tuple is already in the chain was tested when it was added."""
    kind = search_provider_kind(endpoint) if role == "search" else None
    return (endpoint.base_url, endpoint.model, endpoint.api_key_env or None, kind, endpoint.reasoning_effort)


# A probe is sent as the role will send it, reasoning effort included; reasoning needs room before the reply.
PROBE_TOKENS = 256
REASONING_PROBE_TOKENS = 2048
MISSING_KEY = "Not tested: this provider's key variable has no value in .env yet. Add it, then press Test."


def _slot_label(index: int) -> str:
    return "Primary" if index == 0 else f"Fallback {index}"


@router.post(API_PATH)
async def update_models(request: Request):
    app = owner_app(request)
    update = await _input(request, ModelUpdate)
    current = _snapshot(app.config.home)
    submitted = _submitted(current, update)
    _check_submitted_keys(current.config, submitted)
    # An effort is checked against the provider's fetched list when it knows the model (D9).
    effort_failures = []
    secrets = model_lists.secret_values(current.config)  # the 422 below quotes upstream effort labels
    for index, provider in enumerate(submitted):
        listed = await model_lists.cached(
            app.store, provider.base_url, provider.api_key_env, fresh_only=False, secrets=secrets,
        )
        if error := model_lists.effort_error(listed, provider.model, provider.reasoning_effort):
            effort_failures.append({"index": index, "error": error})
    if effort_failures:
        detail = "; ".join(f"{_slot_label(item['index'])}: {item['error']}" for item in effort_failures)
        return JSONResponse(status_code=422, content={"detail": detail, "errors": effort_failures})

    # Built first, so the key pairing is checked on the routes as they will be saved (with the starter's defaults
    # filled in), and each slot is tested as it will be sent.
    try:
        candidate = await asyncio.to_thread(_save, current, update)
    except (OSError, ValueError):
        raise HTTPException(409, "Could not save valid model settings. Check config.toml and its permissions.") from None
    # A slot already in the chain (at any position) was tested when it was added; a changed model or effort is tested.
    existing = {_probe_tuple(update.role, provider) for provider in current.config.providers(update.role)}
    to_test = [
        (index, provider)
        for index, provider in enumerate(candidate.config.providers(update.role))
        if _probe_tuple(update.role, provider) not in existing
    ]
    if to_test:
        current_client = app.client.primary if isinstance(app.client, FallbackClient) else app.client
        results = await asyncio.gather(
            *(_probe(app, current_client.http, current.config, provider, role=update.role) for _, provider in to_test)
        )
        failures = [
            {"index": index, "error": result.error or "Provider test failed."}
            for (index, _), result in zip(to_test, results)
            if not result.ok and result.error != MISSING_KEY  # a new key variable is filled in after saving (see _check_keys)
        ]
        if failures:
            detail = "; ".join(f"{_slot_label(item['index'])}: {item['error']}" for item in failures)
            return JSONResponse(status_code=422, content={"detail": detail, "errors": failures})

    saved = await commit(app, lambda current: _save(current, update),
                         "Could not save valid model settings. Check config.toml and its permissions.")
    return await asyncio.to_thread(_settings, app, saved)


@router.post(API_PATH + "/test")
async def test_provider(request: Request) -> TestResult:
    app = owner_app(request)
    test = await _input(request, ProviderTest)
    snapshot = _snapshot(app.config.home)
    _check_revision(snapshot, test.revision)
    providers = snapshot.config.providers(test.role)
    if not providers and test.role == "escalation":
        providers = snapshot.config.providers("drafting")
    current = app.client.primary if isinstance(app.client, FallbackClient) else app.client
    if test.role == "search" and test.index is None:
        if not providers:
            raise HTTPException(404, "There are no saved search providers to test.")
        return await _probe_search_chain(app, current.http, snapshot.config, providers)
    assert test.index is not None
    if test.index >= len(providers):
        raise HTTPException(404, "There is no saved provider at that position.")
    provider = providers[test.index]
    result = await _probe(app, current.http, snapshot.config, provider, role=test.role)
    if result.ok and test.role == "chat":
        await _measure_levels(app, current.http, snapshot.config, provider)
    if result.ok and test.role in DECISION_ROLES:
        app.refresh_triage()  # a key added to .env after saving takes effect once it works
    return result


@dataclass(frozen=True)
class Permission:
    id: str
    path: tuple[str, ...]  # its key in config.toml
    label: str
    description: str


ACP_DESCRIPTION = (
    "{agent} on your {plan} plan, through {command}, for escalation and drafting in your DM only. Not zero data "
    "retention: {provider} keeps your prompts under its consumer terms and may train on them unless you opt out. "
    "Running a bot on a subscription may break {provider}'s terms. Install it and sign in on the machine that runs "
    "it first; see docs/guides/models-and-providers.md#subscription-agents-pilot."
)
# What Dom may do: switches the owner flips from the dashboard. Each is read from app.config on every use, so a save
# applies at once, without a restart.
PERMISSIONS = (
    Permission("memory_self_edit", ("memory_self_edit",), "Let Dom edit his own memory",
               "Dom proposes each change to his notes in your DM; nothing changes until you approve it."),
    Permission("cross_chat_auto_send", ("cross_chat_auto_send",), RELAY_SETTING,
               "A message Dom drafts for a group or friend while answering you in your DM goes out after a short undo "
               "window, with a Cancel button in your DM, once it passes the private-text check and the leak scan. Your "
               "own /relay <group> <text> (groups only) goes out at once. A draft that fails the private-text check is "
               "refused with no card; one whose leak scan is raised or missing, or that Dom starts elsewhere, waits "
               "for your Approve. So does one from a reply that read web pages, mail or files, unless your own message "
               "named that chat and what to send."),
    Permission("owner_group_mail", ("owner_group_mail",), "Check my email from a group",
               "Only your own direct request in an approved Telegram group can start a lookup. Gmail reading must be on. "
               "Nobody else gets mailbox access. Preview asks before sharing. When asked can share one verified time after your undo window."),
    Permission("openers", ("openers", "enabled"), "Start conversations in your DM",
               "Dom may message you first a few times a day."),
    Permission("assistant", ("assistant", "enabled"), "Assistant mode",
               "Dom keeps your day in view in your DM: a morning plan, an evening wrap-up and check-ins on reminders "
               "and goals. Off, he is the friend he is. Never in groups or friends’ DMs."),
    Permission("jobs", ("jobs", "enabled"), "Scheduled jobs",
               "Run owner-approved scheduled jobs in your DM. Each job can search fixed queries and send one screened "
               "text message; it cannot run tools or message other chats."),
    Permission("plugin_pitches", ("plugins", "pitches"), "Pitch plugins",
               "At most once a week, Dom may offer in your DM to build a plugin for something you keep asking him for "
               "that he can't do. He builds nothing until you tap Build it, and the plugin still waits for your review."),
    Permission("openers_groups", ("openers", "groups"), "Start conversations in groups",
               "Dom may message first in approved groups after three quiet hours."),
    Permission("openers_friends", ("openers", "friends"), "Start conversations in friends’ DMs",
               "Dom may message first in approved friends’ DMs after 45 quiet minutes."),
    Permission("ephemeral_replies", ("ephemeral_replies",), "Private replies in groups",
               "Dom may answer you privately inside a group where he is an admin, or in your DM where he is not."),
    Permission("bot_media", ("dispatch", "bot_media"), "See and hear media from other bots",
               "Dom may inspect photos, stickers, voice notes and videos sent by other bots (never documents). "
               "Off by default so another bot cannot spend your media budget."),
    Permission("workspace_share", ("workspace", "share_with_chats"), "Let groups and friends read the shared folder",
               "Dom may list and read the files in the workspace's shared folder for groups and friends’ DMs, never "
               "write, and nothing else in the workspace. Documents they send then land there, readable by their chat only."),
    Permission("leak_check", ("leak_check",), "Check replies for leaks",
               "Jev screens what Dom sends and what network plugins send for private information first."),
    Permission("studio_voice", ("studio", "voice"), "Send voice notes",
               "Dom can use your configured media server to send occasional voice notes."),
    Permission("studio_video", ("studio", "video_notes"), "Send round video notes",
               "Dom can send occasional round videos."),
    Permission("studio_images", ("studio", "images"), "Send photos",
               "Dom can send occasional generated photos."),
    Permission("studio_special", ("studio", "special"), "Send special video notes",
               "Dom can send a special video for a milestone or when you ask in your DM."),
    Permission("studio_profile", ("studio", "profile_photo_follows_preset"), "Match the Everywhere preset’s profile photo",
               "Dom updates his Telegram profile photo when his Everywhere preset’s outfit changes, at most once per "
               "the interval you choose."),
    # Subscription agents (pilot, v0.8.6 W7). Shown on the Models tab, not under What Dom may do; each switch rebuilds
    # the model routes so it applies at once.
    Permission("acp_codex", ("acp", "codex", "enabled"), "Codex (OpenAI subscription)", ACP_DESCRIPTION.format(
        agent="Codex", plan="ChatGPT", provider="OpenAI", command="codex-acp")),
    Permission("acp_claude", ("acp", "claude", "enabled"), "Claude (Anthropic subscription)", ACP_DESCRIPTION.format(
        agent="Claude", plan="Claude", provider="Anthropic", command="claude-agent-acp")),
    Permission("acp_antigravity", ("acp", "antigravity", "enabled"), "Antigravity (Google subscription)", ACP_DESCRIPTION.format(
        agent="Antigravity", plan="Google AI", provider="Google", command="agy acp")),
)
# What a studio switch needs before it can be turned on, and where the owner sets that up.
STUDIO_NEEDS = {
    "voice": "Set up the studio or a voice backup first.",
    "video_notes": "Set up the studio or a video backup first.",
    "images": "Set up the studio or a photo backup first.",
    "special": "Set up the studio or a video backup first.",
    "profile_photo_follows_preset": "Set up the local studio first: the profile photo uses its portraits.",
}
PermissionId = Literal[
    "memory_self_edit", "cross_chat_auto_send", "owner_group_mail", "openers", "assistant", "jobs", "plugin_pitches", "openers_groups", "openers_friends", "ephemeral_replies", "bot_media",
    "workspace_share", "leak_check", "studio_voice", "studio_video", "studio_images", "studio_special", "studio_profile",
    "acp_codex", "acp_claude", "acp_antigravity",
]
assert set(get_args(PermissionId)) == {item.id for item in PERMISSIONS}


Level = access.Level
# K2: what each switch means as a level (§1.1). A switch is Off or Allow, except these two, whose "on" and "off" mean
# something else: memory edits are always proposed on a card (Ask first), and messages to other chats are always
# carded when the switch is off (Ask first) and may go after an undo window when it is on (shown as "Undo window").
SWITCH_LEVELS: dict[str, tuple[Level, Level]] = {
    "memory_self_edit": ("off", "ask"), "cross_chat_auto_send": ("ask", "allow"),
}
MAIL_LEVELS: dict[Level, str] = {"off": "off", "ask": "preview", "allow": "requested"}
LEVEL_WORDS = {"off": "Off", "ask": "Ask first", "allow": "Allow"}


class PermissionView(BaseModel):
    id: PermissionId
    label: str
    description: str
    enabled: bool
    # K2 (§7.3): the switch as a level, the levels this control offers (render only those), and the revision a level
    # write must bring back (for a switch in config.toml, the file's: today's `revision`).
    level: Level
    levels: list[Level]
    level_revision: str
    # False when nothing set up can serve this studio switch, or a subscription agent cannot be started; `needs` says
    # what to set up first, or why not. A switch that is on although nothing serves it stays on (a studio one sends
    # text instead; an agent is refused at each call) and can always be turned off.
    available: bool = True
    needs: str | None = None


class BoundedFloat(BaseModel):
    value: float
    min: float
    max: float


class BoundedInt(BaseModel):
    value: int
    min: int
    max: int


class ReplyControlsView(BaseModel):
    triage_confidence: BoundedFloat
    bot_depth_limit: BoundedInt
    bot_reply_interval_seconds: BoundedInt


class JobsLimitsView(BaseModel):
    day_usd: float | Literal["unlimited"]
    run_usd: float | Literal["unlimited"]
    active_limit: int | Literal["unlimited"]
    max_usd: float = MAX_JOB_SPEND_USD
    max_active: int = MAX_JOB_ACTIVE_LIMIT


class ActionLevelView(BaseModel):
    """A desktop or Google action as a Settings level (K2 §7.3): Off is its Never."""

    id: DesktopAction
    label: str
    description: str
    area: Literal["google", "desktop", "guests"]
    level: Level
    levels: list[Level]
    level_revision: str


class Permissions(BaseModel):
    revision: str
    items: list[PermissionView]
    actions: list[ActionLevelView] = []
    desktop_steps: BoundedInt
    profile_photo_every_days: Literal[1, 7, 14, 30]
    reply_controls: ReplyControlsView
    jobs_limits: JobsLimitsView
    between_chats_pings: Literal["off", "shadow", "on"]
    between_chats_follow_ups: Literal["off", "shadow", "on"]
    between_chats_pass_on: Literal["off", "shadow", "on"]


class PingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str = Field(pattern=REVISION)
    pings: Literal["off", "shadow", "on"]


class FollowUpsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str = Field(pattern=REVISION)
    follow_ups: Literal["off", "shadow", "on"]


class PassOnUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str = Field(pattern=REVISION)
    pass_on: Literal["off", "shadow", "on"]


class ProfileIntervalUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str = Field(pattern=REVISION)
    days: Literal[1, 7, 14, 30]


class DesktopStepsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str = Field(pattern=REVISION)
    max_steps: int = Field(ge=MIN_DESKTOP_STEPS, le=MAX_DESKTOP_STEPS)


class ReplyControlsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str = Field(pattern=REVISION)
    triage_confidence: float | int = Field(ge=MIN_TRIAGE_CONFIDENCE, le=MAX_TRIAGE_CONFIDENCE, allow_inf_nan=False)
    bot_depth_limit: int = Field(ge=MIN_BOT_DEPTH_LIMIT, le=MAX_BOT_DEPTH_LIMIT)
    bot_reply_interval_seconds: int = Field(ge=MIN_BOT_REPLY_INTERVAL_SECONDS, le=MAX_BOT_REPLY_INTERVAL_SECONDS)

    @field_validator("triage_confidence", mode="before")
    @classmethod
    def _reject_bool(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("triage_confidence must be a number")
        return value


class JobsLimitsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str = Field(pattern=REVISION)
    day_usd: Annotated[float, Field(ge=0, le=MAX_JOB_SPEND_USD, allow_inf_nan=False)] | Literal["unlimited"]
    run_usd: Annotated[float, Field(ge=0, le=MAX_JOB_SPEND_USD, allow_inf_nan=False)] | Literal["unlimited"]
    active_limit: Annotated[int, Field(ge=0, le=MAX_JOB_ACTIVE_LIMIT)] | Literal["unlimited"]

    @field_validator("day_usd", "run_usd", mode="before")
    @classmethod
    def _money(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("Enter an amount or unlimited.")
        if isinstance(value, int):
            if not 0 <= value <= MAX_JOB_SPEND_USD:
                raise ValueError(f"Enter an amount from 0 to ${MAX_JOB_SPEND_USD:,.0f}, or unlimited.")
            return float(value)
        return value

    @field_validator("active_limit", mode="before")
    @classmethod
    def _count(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("Enter a whole number or unlimited.")
        return value


class PermissionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str = Field(pattern=REVISION)
    id: PermissionId
    enabled: bool


class LevelUpdate(BaseModel):
    """One control's level (K2 §7.3): a switch in config.toml (`setting`, revision: the file's) or a desktop or Google
    action (`action`, revision: that action's `level_revision`)."""

    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["setting", "action"]
    id: str = Field(min_length=1, max_length=64)
    level: Level
    revision: str = Field(min_length=1, max_length=128)


def _permission_value(config: Config, permission: Permission) -> bool:
    if permission.path == ("owner_group_mail",):
        return config.owner_group_mail != "off"
    value = config
    for key in permission.path:
        value = getattr(value, key)
    return bool(value)


def _unserved(config: Config, permission: Permission) -> str | None:
    """What stops the switch from being turned on, or None when it can be: a studio switch needs something set up that
    can serve it (a backup counts once its key has a value), and a subscription agent with no way to turn its own
    tools off never starts. Reads .env: call it off the event loop."""
    def media_key(name: str) -> bool:  # a backup whose key is also chat's never serves
        try:
            return bool(config.media_secret(name))
        except (OSError, ValueError):
            return False

    if permission.path[0] == "acp":
        reason = ACP_NO_TOOLS_OFF.get(permission.path[1])
        return f"Can't be switched on: {reason}." if reason else None
    if permission.path[0] == "studio" and not switch_servable(config.studio, permission.path[1], media_key):
        return STUDIO_NEEDS[permission.path[1]]
    return None


def _setting_levels(config: Config, permission: Permission) -> tuple[Level, list[Level]]:
    """A switch's level and the levels its control offers. Ask first for openers is read through the gate."""
    if permission.id == "owner_group_mail":
        return next(k for k, v in MAIL_LEVELS.items() if v == config.owner_group_mail), list(MAIL_LEVELS)
    if permission.id in access.ASK_FIRST:
        return access.level(config, permission.id), access.levels(config, permission.id)  # type: ignore[arg-type]
    off, on = SWITCH_LEVELS.get(permission.id, ("off", "allow"))
    return (on if _permission_value(config, permission) else off), [off, on]


def _permissions(snapshot: Snapshot, actions: Sequence[dict] = ()) -> Permissions:
    config = snapshot.config
    items = []
    for item in PERMISSIONS:
        needs = _unserved(config, item)
        level, levels = _setting_levels(config, item)
        items.append(PermissionView(
            id=item.id, label=item.label, description=item.description, enabled=_permission_value(config, item),
            available=needs is None, needs=needs, level=level, levels=levels, level_revision=snapshot.revision,
        ))
    return Permissions(
        revision=snapshot.revision, items=items, actions=[ActionLevelView(**action) for action in actions],
        desktop_steps=BoundedInt(value=config.desktop.max_steps, min=MIN_DESKTOP_STEPS, max=MAX_DESKTOP_STEPS),
        profile_photo_every_days=config.studio.profile_photo_every_days,
        reply_controls=ReplyControlsView(
            triage_confidence=BoundedFloat(
                value=config.dispatch.triage_confidence, min=MIN_TRIAGE_CONFIDENCE, max=MAX_TRIAGE_CONFIDENCE,
            ),
            bot_depth_limit=BoundedInt(
                value=config.dispatch.bot_depth_limit, min=MIN_BOT_DEPTH_LIMIT, max=MAX_BOT_DEPTH_LIMIT,
            ),
            bot_reply_interval_seconds=BoundedInt(
                value=config.dispatch.bot_reply_interval_seconds,
                min=MIN_BOT_REPLY_INTERVAL_SECONDS, max=MAX_BOT_REPLY_INTERVAL_SECONDS,
            ),
        ),
        jobs_limits=JobsLimitsView(
            day_usd=config.jobs.day_usd,
            run_usd=config.jobs.run_usd,
            active_limit=config.jobs.active_limit,
        ),
        between_chats_pings=config.between_chats.pings,
        between_chats_follow_ups=config.between_chats.follow_ups,
        between_chats_pass_on=config.between_chats.pass_on,
    )


def _with_permission(config: Config, path: tuple[str, ...], value: bool | int | str | None) -> Config:
    """A copy of the running config with one setting changed (None: back to its default); everything else stays as it
    runs now."""
    key, *rest = path
    if not rest:
        if value is None:
            value = type(config).model_fields[key].get_default(call_default_factory=True)
        return config.model_copy(update={key: value})
    return config.model_copy(update={key: _with_permission(getattr(config, key), tuple(rest), value)})


async def _view(app: App, snapshot: Snapshot) -> Permissions:
    """The whole Permissions view: the switches from `snapshot`, the desktop and Google actions from the store."""
    actions = await app.desktop_permissions.action_levels()
    return await asyncio.to_thread(_permissions, snapshot, actions)


@router.get(PERMISSIONS_PATH)
async def read_permissions(request: Request) -> Permissions:
    app = owner_app(request)
    return await _view(app, await asyncio.to_thread(_snapshot, app.config.home))


@router.post(PERMISSIONS_PATH)
async def update_permission(request: Request) -> Permissions:
    app = owner_app(request)
    update = await _input(request, PermissionUpdate)
    permission = next(item for item in PERMISSIONS if item.id == update.id)
    if permission.id == "owner_group_mail":
        raise HTTPException(422, "Choose Off, Preview or When asked.")
    # An old page's Off or Allow for openers also removes the capability's `[ask_first]` key, so it never leaves a
    # hidden Ask first behind (K2 §7.3).
    also = {("ask_first", permission.id): None} if permission.id in access.ASK_FIRST else None
    saved = await _save_switch(app, update.revision, permission, update.enabled, also=also)
    return await _view(app, saved)


async def _save_switch(
    app: App, revision: str, permission: Permission, enabled: bool, *, also: dict | None = None,
    check: Callable[[Config], None] | None = None, event: str | None = None,
) -> Snapshot:
    """Save one switch (and `also`, other config.toml values written in the same file replace), with what a switch
    write does: refuse turning on what nothing set up can serve, then apply it to what depends on it at once."""
    # Reading, checking and replacing config.toml waits on the disk; it runs off the event loop, one save at a time,
    # so a slow disk never stalls Dom's other work.
    def checks(config: Config) -> None:  # turning a switch off is always allowed
        if check is not None:
            check(config)
        if enabled and (needs := _unserved(config, permission)):
            raise HTTPException(409, needs)

    async def turned_on(was_on: bool) -> None:
        if permission.id == "cross_chat_auto_send" and not enabled:
            app.group_mail.revoke()
        if permission.id == "studio_profile" and enabled and not was_on:
            await app.store.kv_set(PROFILE_AT, "")  # the first sync after turning it on may happen at once
        if permission.id == "jobs" and getattr(app, "scheduled", None) is not None:
            await app.scheduled._sync_enabled(app.dispatch.now().astimezone(timezone.utc))
        if permission.path[0] == "acp":
            app.apply_model_routes(app.config)  # the agents sit in the escalation and drafting chains, built at once
        if permission.id in access.ASK_FIRST and access.level(app.config, permission.id) == "off":  # type: ignore[arg-type]
            # Off: an opener card still waiting there is dropped and settled, so it can't be approved (K2 §5)
            await app.dispatch.cross_chat.drop_waiting_openers("group" if permission.id == "openers_groups" else "friend_dm")
        if event is not None:
            await app.store.record_owner_event(event)

    return await _save_now(app, revision, permission.path, enabled, checks, turned_on, also=also)


@router.post(LEVEL_PATH)
async def update_level(request: Request) -> Permissions:
    """Set one control to Off, Ask first or Allow (K2 §7.3), against the revision the page read. A setting is one
    config.toml write; an action's policy is compared and written in one store transaction."""
    app = owner_app(request)
    update = await _input(request, LevelUpdate)
    if update.kind == "action":
        try:
            await app.desktop_permissions.set_level(update.id, update.level, update.revision)
        except ReviewChanged:
            raise HTTPException(409, CHANGED) from None
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        return await _view(app, await asyncio.to_thread(_snapshot, app.config.home))
    permission = next((item for item in PERMISSIONS if item.id == update.id), None)
    if permission is None or not re.fullmatch(REVISION, update.revision):
        raise HTTPException(422, "Unknown setting.")

    def offered(config: Config) -> None:  # checked against the file the revision names, in the same write
        if update.level not in _setting_levels(config, permission)[1]:
            raise HTTPException(409, "This one can't be set to Ask first." if update.level == "ask" else "This one can't be set to that.")

    if permission.id == "owner_group_mail":
        mode = MAIL_LEVELS[update.level]

        async def changed(_: bool) -> None:
            app.group_mail.revoke()
            await app.store.record_owner_event(f"Group email requests set to {mode}.")

        saved = await _save_now(app, update.revision, permission.path, mode, offered, changed)
        return await _view(app, saved)

    if permission.id in access.ASK_FIRST:
        (_, enabled), *rest = access.encoding(permission.id, update.level).items()  # type: ignore[arg-type]
        also = dict(rest)
    else:
        enabled, also = update.level == SWITCH_LEVELS.get(permission.id, ("off", "allow"))[1], None
    word = "Undo window" if permission.id == "cross_chat_auto_send" and update.level == "allow" else LEVEL_WORDS[update.level]
    saved = await _save_switch(
        app, update.revision, permission, enabled, also=also, check=offered, event=f"Set '{permission.label}' to {word}",
    )
    return await _view(app, saved)


async def _save_now(
    app: App, revision: str, path: tuple[str, ...], value: bool | int | str,
    check: Callable[[Config], None] | None = None, after: Callable[[bool], Awaitable[None]] | None = None,
    *, also: dict[tuple[str, ...], bool | int | str | None] | None = None,
) -> Snapshot:
    """Save one setting to config.toml and the running config, or to neither: one config write at a time, the disk
    work off the loop, and shielded, so a cancelled request still finishes the swap (and `after`, given whether the
    setting was on before). `also`: more values written in the same file replace (None removes a key), so a crash
    never leaves half of them."""
    changes = {path: value, **(also or {})}

    async def run() -> Snapshot:
        async with _CONFIG_WRITE:
            was_on = bool(_permission_value(app.config, Permission("", path, "", "")))
            saved = await asyncio.to_thread(_save_setting, app.config.home, revision, changes, check)
            config = app.config
            for changed, setting in changes.items():
                config = _with_permission(config, changed, setting)
            app.config = config
            if after is not None:
                await after(was_on)
            return saved

    return await asyncio.shield(asyncio.ensure_future(run()))


def _choice_route(
    name: str, path: str, form: type[BaseModel], setting: tuple[str, ...], field: str, doc: str,
) -> None:
    """One POST that saves a single value from `form` to `setting` in config.toml."""

    async def update_choice(request: Request) -> Permissions:
        app = owner_app(request)
        update = await _input(request, form)
        saved = await _save_now(app, update.revision, setting, getattr(update, field))
        return await _view(app, saved)

    update_choice.__doc__ = doc
    router.post(path, name=name)(update_choice)


_choice_route("update_profile_interval", PROFILE_INTERVAL_PATH, ProfileIntervalUpdate, PROFILE_INTERVAL, "days",
              "How often the profile photo may change at most. The next sync reads it, so a save applies at once.")
_choice_route("update_pings", PINGS_PATH, PingsUpdate, PINGS, "pings",
              "Pings between chats: off, shadow or on (cross-chat initiative §5.5). Read on every use, so a save applies "
              "at once.")
_choice_route("update_follow_ups", FOLLOW_UPS_PATH, FollowUpsUpdate, FOLLOW_UPS, "follow_ups",
              "Follow-ups between chats: off, shadow or on (cross-chat initiative §5.5). Read on every use, so a save "
              "applies at once.")
_choice_route("update_pass_on", PASS_ON_PATH, PassOnUpdate, PASS_ON, "pass_on",
              "Passing news between chats: off, shadow or on (cross-chat initiative §5.5). Read on every use, so a save "
              "applies at once.")
_choice_route("update_desktop_steps", DESKTOP_STEPS_PATH, DesktopStepsUpdate, DESKTOP_STEPS, "max_steps",
              "The step budget of the owner's desktop tasks. A task reads it when it starts, so a save applies to the "
              "next one.")


@router.post(REPLY_CONTROLS_PATH)
async def update_reply_controls(request: Request) -> Permissions:
    """Triage confidence and bot-to-bot loop guards. Dispatch reads them per turn, so a save applies at once."""
    app = owner_app(request)
    update = await _input(request, ReplyControlsUpdate)
    changes: dict[tuple[str, ...], bool | int | float | str | None] = {
        ("dispatch", "triage_confidence"): round(float(update.triage_confidence), 4),
        ("dispatch", "bot_depth_limit"): update.bot_depth_limit,
        ("dispatch", "bot_reply_interval_seconds"): update.bot_reply_interval_seconds,
    }
    saved = await save_values(
        app, update.revision, changes,
        lambda config: {"dispatch": config.dispatch},
        "Could not save reply and bot-loop settings.",
    )
    return await _view(app, saved)


@router.post(JOBS_LIMITS_PATH)
async def update_jobs_limits(request: Request) -> Permissions:
    """Daily spend, per-run spend and active-job count limits for scheduled jobs. Read per tick, so a save applies at once."""
    app = owner_app(request)
    update = await _input(request, JobsLimitsUpdate)
    changes: dict[tuple[str, ...], bool | int | float | str | None] = {
        ("jobs", "day_usd"): "unlimited" if update.day_usd == "unlimited" else round(float(update.day_usd), 4),
        ("jobs", "run_usd"): "unlimited" if update.run_usd == "unlimited" else round(float(update.run_usd), 4),
        ("jobs", "active_limit"): update.active_limit,
    }
    saved = await save_values(
        app, update.revision, changes,
        lambda config: {"jobs": config.jobs},
        "Could not save scheduled job limits. Check config.toml and its permissions.",
    )
    return await _view(app, saved)


def _edited(current: Snapshot, document: tomlkit.TOMLDocument, changes: dict) -> Snapshot:
    """`document` with these values set, once it has validated as the home's config."""
    for path, value in changes.items():
        set_value(document, path, value)
    text = tomlkit.dumps(document)
    return Snapshot(validate_config(current.config.home, tomllib.loads(text)), text)


async def save_values(
    app: App, revision: str, changes: dict[tuple[str, ...], bool | int | float | str | None],
    live: Callable[[Config], dict], failure: str, env: dict[str, str | None] | None = None,
    prepare: Callable[[tomlkit.TOMLDocument, dict], dict] | None = None,
    after: Callable[[], None] | None = None,
) -> Snapshot:
    """Write config.toml values (and `env` secrets to .env, once the new config has validated) and hand the running
    config only what this save owns, so a disk-only edit elsewhere is not applied with it. One config write at a time,
    off the loop; a cancelled request still finishes the swap."""

    def write() -> Snapshot:
        current = _snapshot(app.config.home)
        _check_revision(current, revision)
        document = tomlkit.parse(current.text)
        plain = prepare(document, changes) if prepare is not None else changes  # `prepare` takes the paths it owns
        saved = _edited(current, document, plain)
        if env:
            set_dotenv_many(current.config.home, env)
        _write(current, saved)
        return saved

    async def run() -> Snapshot:
        async with _CONFIG_WRITE:
            try:
                saved = await asyncio.to_thread(write)
            except (OSError, ValueError):
                raise HTTPException(409, failure) from None
            app.config = app.config.model_copy(update=live(saved.config))
            if after is not None:
                after()
            return saved

    return await asyncio.shield(asyncio.ensure_future(run()))


def _save_setting(
    home: Path, revision: str, changes: dict[tuple[str, ...], bool | int | str | None],
    check: Callable[[Config], None] | None = None,
) -> Snapshot:
    current = _snapshot(home)
    _check_revision(current, revision)
    if check is not None:
        check(current.config)
    document = tomlkit.parse(current.text)
    try:
        saved = _edited(current, document, changes)
        _write(current, saved)
    except (OSError, ValueError):
        raise HTTPException(409, "Could not save the setting. Check config.toml and its permissions.") from None
    return saved


def set_value(document: tomlkit.TOMLDocument, path: tuple[str, ...], setting: bool | int | str | None) -> None:
    """Set one value in config.toml's document, creating its tables and keeping the comment beside it; None drops the
    key, so its default applies."""
    table = document
    *parents, key = path
    for name in parents:
        if name not in table:
            if setting is None:
                return
            table[name] = tomlkit.table()
        table = table[name]
    if setting is None:
        table.pop(key, None)
        return
    value = tomlkit.item(setting)
    if key in table and hasattr(table[key], "trivia"):  # keep the comment beside the value
        value.trivia.comment_ws = table[key].trivia.comment_ws
        value.trivia.comment = table[key].trivia.comment
    table[key] = value


def _redact(text: str, key: str | None) -> str:
    if key:
        text = text.replace(key, "[redacted]")
    for pattern in CREDENTIAL_PATTERNS:
        text = pattern.sub("[redacted]", text)
    return text


def _spend_gate(app: App, provider: ProviderEndpoint, owner: int | None = None) -> Callable[[], Awaitable[bool]]:
    """Whether a provider test may call its model now. A local endpoint costs nothing, so the spend cap never blocks
    testing or saving it; `owner` also asks that owner's model budget first (the escalation route)."""
    local = is_local_url(provider.base_url)

    async def allowed() -> bool:
        if owner is not None and not await app.dispatch.model_allowed(owner):
            return False
        return local or not await app.dispatch.usage.over_cap(app.config, app.bot, sleep=app.sleep)

    return allowed


async def _probe_search(
    app: App, http: httpx.AsyncClient, config: Config, provider: ProviderEndpoint, *, fallback: bool = False,
) -> TestResult:
    allowed = _spend_gate(app, provider)
    kind = search_provider_kind(provider)
    start = monotonic()
    try:
        validated = _validate_slot_for_role(
            "search",
            ProviderInput(
                base_url=provider.base_url,
                model=provider.model,
                api_key_env=provider.api_key_env or None,
                reasoning_effort=provider.reasoning_effort,
                provider=provider.provider,
            ),
        )
        _check_keys(config, [validated])
        key = config.secret(validated.api_key_env) if validated.api_key_env else None
        client = SearchClient(validated, key, http, usage=app.dispatch.usage)
        async with asyncio.timeout(TEST_TIMEOUT):
            with model_request("search", None, allowed):
                try:
                    outcome = await client.search_with_meta("test", fallback=fallback, timeout=TEST_TIMEOUT)
                except NoResults:  # reachable and speaking JSON, which is what this tests: flaky engines never block a save
                    outcome = SearchOutcome("", client.provider, client.label, client.address, result_count=0)
        detail = (
            f"Answered by {outcome.label} ({outcome.result_count} results)"
            if outcome.result_count is not None
            else f"Answered by {outcome.label}"
        )
        reply = _redact(detail, key)
    except KeyPairing as exc:
        error = str(exc)
    except (ValidationError, ValueError) as exc:
        if isinstance(exc, ValueError) and not isinstance(exc, ValidationError) and "SearXNG" in str(exc):
            error = "SearXNG did not return valid JSON results. Check that format=json is enabled."
        elif isinstance(exc, ValidationError):
            error = "Fix this provider's URL, model or key variable in settings."
        else:
            error = "Provider did not return valid search results."
    except ModelCallSkipped:
        error = "The daily spend cap has been reached."
    except MissingProviderKey:
        error = MISSING_KEY
    except (TimeoutError, httpx.TimeoutException):
        error = "Provider test timed out."
    except httpx.HTTPStatusError as exc:
        if kind == "searxng" and exc.response.status_code == 403:
            error = "SearXNG returned HTTP 403. Enable JSON format (formats: [html, json]) in SearXNG settings.yml."
        elif is_zdr_refusal(exc.response):
            error = _probe_hint(exc.response)
        else:
            error = f"Provider returned HTTP {exc.response.status_code}."
    except (httpx.HTTPError, httpx.InvalidURL, OSError):
        error = "Could not reach the provider."
    except (KeyError, IndexError, TypeError):
        error = "Provider did not return valid search results."
    else:
        return TestResult(
            ok=True,
            latency_ms=round((monotonic() - start) * 1000),
            reply=reply[:2000],
            provider=outcome.provider,
        )
    return TestResult(ok=False, latency_ms=round((monotonic() - start) * 1000), error=error, provider=kind)


async def _probe_search_chain(
    app: App, http: httpx.AsyncClient, config: Config, providers: tuple[ProviderEndpoint, ...],
) -> TestResult:
    start = monotonic()
    last: TestResult | None = None
    for index, provider in enumerate(providers):
        result = await _probe_search(app, http, config, provider, fallback=index > 0)
        if result.ok:
            slot = _slot_label(index)
            reply = f"{result.reply} ({slot})" if result.reply else f"Answered ({slot})"
            return TestResult(
                ok=True,
                latency_ms=round((monotonic() - start) * 1000),
                reply=reply[:2000],
                provider=result.provider,
            )
        last = result
        if result.error == "The daily spend cap has been reached.":
            break
    return TestResult(
        ok=False,
        latency_ms=round((monotonic() - start) * 1000),
        error=last.error if last else "No search provider answered.",
        provider=last.provider if last else None,
    )


DECISIONS_REFUSALS = {
    401: "The provider refused the key. Check its value in .env.",
    402: "The provider refused it: the account is out of credits.",
    403: "The provider refused it: this key may not use this model.",
    404: "The provider doesn't offer that decisions model. Pick one from the list.",
    429: "The provider is limiting requests on this key. Try again in a minute.",
}


def _decisions_refusal(response: httpx.Response) -> str:
    """A refused decisions request in one sentence. A zero-data-retention refusal (the key's policy) says so first."""
    if is_zdr_refusal(response):
        return ("The provider refused it: no endpoint for this model meets your zero data retention policy. "
                "Pick another decisions model.")
    return DECISIONS_REFUSALS.get(response.status_code, f"Provider returned HTTP {response.status_code}.")


async def _probe_decisions(app: App, http: httpx.AsyncClient, config: Config, provider: ProviderEndpoint) -> TestResult:
    """A real Jev decisions request with one yes/no question, recorded as triage usage."""
    allowed = _spend_gate(app, provider)

    start = monotonic()
    key = None
    try:
        _validate_slot_for_role("triage", ProviderInput(
            base_url=provider.base_url, model=provider.model, api_key_env=provider.api_key_env or None,
        ))
        _check_keys(config, [provider])
        key = config.secret(provider.api_key_env) if provider.api_key_env else None
        if provider.api_key_env and not key:
            raise MissingProviderKey
        client = JevClient(http, key or "", provider.model, provider.base_url, usage=app.dispatch.usage)
        async with asyncio.timeout(TEST_TIMEOUT):
            with model_request("triage", None, allowed):
                answers = await client.decide("A settings test from the owner's dashboard.", {"check": {
                    "type": "choice", "instructions": "Answer yes.",
                    "criteria": {"yes": "The check reached the decisions API.", "no": "The check did not reach it."},
                }})
        choice = (answers.get("check") or {}).get("choice")
        if choice not in ("yes", "no"):
            raise JevUnavailable
    except KeyPairing as exc:
        error = str(exc)
    except (ValidationError, ValueError):
        error = "Fix this provider's URL, model or key variable in settings."
    except ModelCallSkipped:
        error = "The daily spend cap has been reached."
    except MissingProviderKey:
        error = MISSING_KEY
    except TimeoutError:
        error = "Provider test timed out."
    except JevUnavailable as exc:
        cause = exc.__cause__
        if isinstance(cause, httpx.HTTPStatusError):
            error = _decisions_refusal(cause.response)
        elif isinstance(cause, httpx.TimeoutException):
            error = "Provider test timed out."
        elif isinstance(cause, httpx.HTTPError):
            error = "Could not reach the provider."
        else:
            error = "The decisions API did not return a usable answer."
    else:
        return TestResult(ok=True, latency_ms=round((monotonic() - start) * 1000), reply=f"Decided: {choice}")
    return TestResult(ok=False, latency_ms=round((monotonic() - start) * 1000), error=_redact(error, key))


async def _measure_levels(app: App, http: httpx.AsyncClient, config: Config, provider: ProviderEndpoint) -> None:
    """Learn which reasoning levels a chat model on the owner's own network takes (adaptive effort §2.2), so auto can
    map its turns to them: its server lists model IDs only. A hosted server is never measured (the calls cost), and
    stays unknown, so auto sends it nothing."""
    if (provider.reasoning_effort or AUTO_EFFORT) != AUTO_EFFORT or not isinstance(adapter_for(provider.base_url), Generic):
        return
    if not is_local_url(provider.base_url):
        return
    key = config.secret(provider.api_key_env) if provider.api_key_env else None
    levels = await effort.measure(http, provider, key)
    if levels:
        await model_lists.remember_probe(app.store, provider.base_url, provider.model, levels)


async def _probe(
    app: App, http: httpx.AsyncClient, config: Config, provider: ProviderEndpoint, *, role: SettingsRole = "chat",
) -> TestResult:
    if role in DECISION_ROLES:
        return await _probe_decisions(app, http, config, provider)
    if role == "search":
        return await _probe_search(app, http, config, provider)
    if role == "embedding":
        return await _probe_embedding(app, http, config, provider)
    escalation_owner = app.owner_id if role == "escalation" else None
    allowed = _spend_gate(app, provider, escalation_owner)

    start = monotonic()
    try:
        _validate_slot_for_role(
            role,
            ProviderInput(
                base_url=provider.base_url, model=provider.model, api_key_env=provider.api_key_env or None,
                reasoning_effort=provider.reasoning_effort,
            ),
        )
        _check_keys(config, [provider])
        key = config.secret(provider.api_key_env) if provider.api_key_env else None
        kind = "escalation" if role == "escalation" else "chat"
        if role == "chat" and provider.reasoning_effort is None:  # sent as a turn on the route sends it: at auto, light
            provider = provider.model_copy(update={"reasoning_effort": AUTO_EFFORT})
        client = ChatClient(provider, key, http, sleep=app.sleep, usage=app.dispatch.usage, kind=kind)
        await model_lists.attach(app.store, client)
        sends = provider.reasoning_effort
        if sends == AUTO_EFFORT:  # tested as a turn at light, the level an unjudged turn runs at
            sends = client.adapter.turn_effort("light", client.listed, provider.model)
        async with asyncio.timeout(TEST_TIMEOUT):
            with model_request(kind, escalation_owner, allowed), turn_effort(TurnEffort("light", "default")):
                message = await client.complete(
                    [{"role": "user", "content": "Reply with OK."}], [],
                    once=True, max_tokens=PROBE_TOKENS if sends is None else REASONING_PROBE_TOKENS,
                    timeout=TEST_TIMEOUT,
                )
        if not isinstance(message, dict):
            raise ValueError
        content = message.get("content")
        reply = _redact(content if isinstance(content, str) and content.strip() else "OK", key)
    except KeyPairing as exc:
        error = str(exc)
    except (ValidationError, ValueError) as exc:
        error = (
            "Fix this provider's URL, model or key variable in settings."
            if isinstance(exc, ValidationError) or "model ID" in str(exc) or "search provider" in str(exc)
            else "Provider did not return a valid text reply."
        )
    except ModelCallSkipped:
        error = "The daily spend cap has been reached."
    except MissingProviderKey:
        error = MISSING_KEY
    except (TimeoutError, httpx.TimeoutException):
        error = "Provider test timed out."
    except ProviderBudgetError as exc:
        error = budget_line(exc.refusal, ZoneInfo(config.timezone))
    except httpx.HTTPStatusError as exc:
        error = (
            _probe_hint(exc.response)
            if is_zdr_refusal(exc.response)
            else f"Provider returned HTTP {exc.response.status_code}."
        )
    except (httpx.HTTPError, httpx.InvalidURL, OSError):
        error = "Could not reach the provider."
    except (KeyError, IndexError, TypeError):
        error = "Provider did not return a valid text reply."
    else:
        return TestResult(ok=True, latency_ms=round((monotonic() - start) * 1000), reply=reply[:2000])
    return TestResult(ok=False, latency_ms=round((monotonic() - start) * 1000), error=error)


async def _probe_embedding(app: App, http: httpx.AsyncClient, config: Config, provider: ProviderEndpoint) -> TestResult:
    """Embed one short text: the same request the knowledge index makes, recorded in usage like it."""
    allowed = _spend_gate(app, provider)

    start = monotonic()
    key: str | None = None
    try:
        _validate_slot_for_role(
            "embedding", ProviderInput(base_url=provider.base_url, model=provider.model, api_key_env=provider.api_key_env or None),
        )
        _check_keys(config, [provider])
        key = config.secret(provider.api_key_env) if provider.api_key_env else None
        client = EmbeddingProvider(provider, key, http, usage=app.dispatch.usage)
        async with asyncio.timeout(TEST_TIMEOUT):
            with model_request("embedding", None, allowed):
                batch = await client.embed(["OK"])
    except KeyPairing as exc:
        error = str(exc)
    except ValidationError:
        error = "Fix this provider's URL, model or key variable in settings."
    except ModelCallSkipped:
        error = "The daily spend cap has been reached."
    except MissingProviderKey:
        error = MISSING_KEY
    except (TimeoutError, httpx.TimeoutException):
        error = "Provider test timed out."
    except httpx.HTTPStatusError as exc:
        error = f"Provider returned HTTP {exc.response.status_code}."
    except (httpx.HTTPError, httpx.InvalidURL, OSError):
        error = "Could not reach the provider."
    except (ValueError, KeyError, IndexError, TypeError):
        error = "Provider did not return a valid embedding."
    else:
        dimensions = len(batch.vectors[0]) if batch.vectors else 0
        return TestResult(ok=True, latency_ms=round((monotonic() - start) * 1000), reply=f"{dimensions} dimensions")
    return TestResult(ok=False, latency_ms=round((monotonic() - start) * 1000), error=_redact(error, key))
