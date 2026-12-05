"""Owner settings JSON contract: the studio's cloud backups (`[[studio.<chain>_fallbacks]]`).

POST /api/studio/save adds a backup to a chain (index null) or replaces the one at index, after a test that generates
no media: an OpenRouter backup's key must be accepted by OpenRouter's key endpoint and its model must be in the list of
its output kind; a direct Gemini backup's model must answer a models GET. A Gemini backup is saved only with paid=true.
POST /api/studio/remove drops one backup and POST /api/studio/move moves one a place up; neither reaches anything new,
so neither tests. POST /api/studio/models returns OpenRouter's public list for a backup kind, cached for a day. Every
POST takes the settings revision and keeps dashboard/web/model_settings.py's rules: one config write at a time, atomic
with config.toml.bak, and a key variable never reaches a host config.toml doesn't already pair it with. Each returns
ModelSettings (the list route returns ModelListView), and the running config takes the new chains at once.

GET /api/studio/limits returns LimitsView: `[studio.limits]`, `studio.spontaneity` (rarely, sometimes or often: how
readily Dom adds media, scaling every per-chat limit, gap and proactive nudge cadence inside the global daily total),
`studio.proactive` (whether good-moment nudges and opener media are on) and `studio.local_exempt_from_budget` as they
are saved, and what is left (and used) now in the owner's DM, read from StudioQuota without reserving anything. `media_standing` is the same read for any chat; GET
/api/chats/{id}/media (dom/web/api_chats.py) serves it for a friend's DM or a group. POST /api/studio/limits takes LimitsSave, validated with the
config's own bounds, writes only the values that changed (comments and other tables stay), and returns LimitsView. A
weekly video or image limit writes `<kind>_daily = false` when the tier's daily default is set. A per-kind gap
(`<kind>_gap_minutes`) left empty (null) is unset, so the general `gap_minutes` applies; each kind in the view carries
when its own gap ends.

GET /api/studio/event-days lists Dom's event days (from a week ago on) with the owner's ceiling and weekly allowance;
POST /api/studio/event-days/cancel takes {"id"} and cancels one at once (404 when it is unknown or already cancelled).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
from time import monotonic
from zoneinfo import ZoneInfo
from typing import TYPE_CHECKING, Literal

import httpx
import tomllib
import tomlkit
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from dom import model_lists
from dom.config import (
    CHAIN_PROVIDERS,
    MEDIA_BASE_URLS,
    MEDIA_KEY_RULE,
    FriendStudioTier,
    OwnerStudioTier,
    ProviderEndpoint,
    StudioChain,
    StudioConfig,
    StudioFallback,
    StudioLimits,
    StudioProvider,
    StudioTier,
    validate_config,
)
from dom.web.model_settings import (
    _CONFIG_WRITE,
    ENV_NAME,
    MAX_FALLBACKS,
    MISSING_KEY,
    REVISION,
    KeyPairing,
    ModelSettings,
    Snapshot,
    TestResult,
    _check_keys,
    _check_revision,
    _input,
    _looks_like_secret,
    _redact,
    _settings,
    _snapshot,
    _write,
    set_backups,
    set_value,
    validated,
)
from dom.studio.policy import SWITCH, Kind, Spontaneity, enabled, windows
from dom.studio.cloud import VideoUnsupported, video_models, video_plan, video_rate
from dom.web.provider_settings import ListedModelView, ModelListView, _http
from dom.web.shared import owner_app

if TYPE_CHECKING:
    from dom.telegram.handlers import App

router = APIRouter()
PREFIX = "/api/studio"
LIMITS_PATH = PREFIX + "/limits"
EVENTS_PATH = PREFIX + "/event-days"
JSON_POSTS = {
    f"{PREFIX}/save", f"{PREFIX}/remove", f"{PREFIX}/move", f"{PREFIX}/test", f"{PREFIX}/models", LIMITS_PATH,
    EVENTS_PATH + "/cancel",
}
SCOPES = ("owner_dm", "friend_dm", "group")
TEST_TIMEOUT = 8
# OpenRouter lists each output kind's models separately; every list is public.
MODEL_LISTS = {"openrouter_image": "/images/models", "openrouter_tts": "/audio/speech/models",
               "openrouter_video": "/videos/models"}
MEDIA_NEEDS_KEY = "Not tested: name a key variable for this media provider first."
SHARED_KEY = ("{name} holds the same key as a chat route, so studio backups won't use it. Give media its own key, "
              "such as a separate OpenRouter key in OPENROUTER_MEDIA_API_KEY.")
UNPAID_GEMINI = ("Tick the Paid Services box to use a direct Gemini key. Google may use audio made on an unpaid key to "
                 "improve its products, with human review, so Dom never runs Gemini without it.")


class BackupInput(StudioFallback):
    @field_validator("model", "api_key_env")
    @classmethod
    def _no_credentials(cls, value: str) -> str:
        if _looks_like_secret(value):
            raise ValueError("Enter a model ID and a key variable name, not a key.")
        return value

    @field_validator("api_key_env")
    @classmethod
    def _key_env(cls, value: str) -> str:
        if not ENV_NAME.fullmatch(value):
            raise ValueError("Enter an environment variable name in capitals, such as OPENROUTER_MEDIA_API_KEY.")
        return value


class BackupSave(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str = Field(pattern=REVISION)
    chain: StudioChain
    index: int | None = Field(None, ge=0, le=64)  # null adds the backup at the end
    backup: BackupInput


class BackupRef(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str = Field(pattern=REVISION)
    chain: StudioChain
    index: int = Field(ge=0, le=64)


class BackupTest(BackupRef):
    pass


class BackupListRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str = Field(pattern=REVISION)
    provider: StudioProvider
    refresh: bool = False


# The limits as the dashboard sends them: every field, nothing else, with the config's own bounds.
STRICT = ConfigDict(extra="forbid", strict=True)


class TierInput(StudioTier):
    model_config = STRICT

    @model_validator(mode="before")
    @classmethod
    def _every_field(cls, data):
        # An omitted limit would fall back to its default and overwrite the saved value, so every one is required.
        if isinstance(data, dict) and set(cls.model_fields) - set(data):
            raise ValueError("Send every limit for each chat type. Reload settings and try again.")
        return data


class OwnerTierInput(TierInput, OwnerStudioTier):
    model_config = STRICT


class FriendTierInput(TierInput, FriendStudioTier):
    model_config = STRICT


class LimitsInput(StudioLimits):
    model_config = STRICT
    owner_dm: OwnerTierInput
    friend_dm: FriendTierInput
    group: TierInput
    daily: int = Field(ge=0)


class LimitsSave(BaseModel):
    model_config = STRICT
    revision: str = Field(pattern=REVISION)
    limits: LimitsInput
    spontaneity: Spontaneity | None = None  # null leaves it as saved
    proactive: bool | None = None  # null leaves it as saved
    local_exempt_from_budget: bool | None = None  # null leaves it as saved


class KindLeft(BaseModel):
    kind: Kind
    left: int  # counting the global daily total (raised on an event day), not the gap
    used: int  # this chat's items of the kind inside its rolling window
    per: Literal["day", "week"]  # that window
    on: bool  # its switch is on and something can serve it
    next_at: datetime | None  # when this kind's own gap ends, if it hasn't; in Dom's time zone


class MediaStanding(BaseModel):
    """Where one chat stands against the limits of its scope: the owner's DM, a friend's DM or a group."""

    kinds: list[KindLeft]
    daily_left: int
    sending: bool  # a studio item for this chat is being made or sent now
    next_at: datetime | None  # when every kind is free of its gap, if any gap is running; in Dom's time zone
    now: datetime


class LimitsView(BaseModel):
    revision: str
    limits: StudioLimits
    spontaneity: Spontaneity
    proactive: bool = True
    local_exempt_from_budget: bool = False
    owner: MediaStanding


def _limits_saved(current: Snapshot, edit: LimitsSave) -> Snapshot:
    """The settings with the new limits, validated but not written. Only changed values are touched."""
    _check_revision(current, edit.revision)
    before = current.config.studio.limits
    after = StudioLimits.model_validate(edit.limits.model_dump())
    document = tomlkit.parse(current.text)
    if edit.spontaneity is not None and edit.spontaneity != current.config.studio.spontaneity:
        set_value(document, ("studio", "spontaneity"), edit.spontaneity)
    if edit.proactive is not None and edit.proactive != current.config.studio.proactive:
        set_value(document, ("studio", "proactive"), edit.proactive)
    if edit.local_exempt_from_budget is not None and edit.local_exempt_from_budget != current.config.studio.local_exempt_from_budget:
        set_value(document, ("studio", "local_exempt_from_budget"), edit.local_exempt_from_budget)
    if after.daily != before.daily:
        set_value(document, ("studio", "limits", "daily"), after.daily)
    for scope in SCOPES:
        old, new = getattr(before, scope), getattr(after, scope)
        defaults = type(new)()
        for name in type(new).model_fields:
            value = getattr(new, name)
            if value == getattr(old, name):
                continue
            path = ("studio", "limits", scope, name)
            if value is None:  # weekly: false unsets the daily limit and keeps the comment beside a written key
                value = None if getattr(defaults, name) is None and not _written(document, path) else False
            set_value(document, path, value)
    text = tomlkit.dumps(document)
    return Snapshot(validate_config(current.config.home, tomllib.loads(text)), text)


def _written(document: tomlkit.TOMLDocument, path: tuple[str, ...]) -> bool:
    table = document
    for name in path:
        if not hasattr(table, "get") or name not in table:
            return False
        table = table[name]
    return True


async def media_standing(app: App, scope: str, chat_id: int) -> MediaStanding:
    """A chat's studio standing for the dashboard, read from StudioQuota without reserving anything."""
    studio, at = app.config.studio, app.dispatch.now()
    now = await app.studio_quota.standing(studio, scope, chat_id, at)
    tz = ZoneInfo(app.config.timezone)
    cadence = windows(getattr(studio.limits, scope))
    kinds = [
        KindLeft(kind=kind, left=now.left[kind], used=now.used[kind], per="week" if cadence[kind][1] > timedelta(days=1) else "day",
                 on=enabled(studio, scope, kind), next_at=now.gaps[kind].astimezone(tz) if kind in now.gaps else None)
        for kind in SWITCH
    ]
    return MediaStanding(
        kinds=kinds, daily_left=now.daily_left, sending=app.studio_quota.sending(chat_id),
        next_at=now.next_at and now.next_at.astimezone(tz), now=at.astimezone(tz))


async def _limits_view(app: App, snapshot: Snapshot) -> LimitsView:
    owner = await media_standing(app, "owner_dm", app.owner_id or 0)
    studio = snapshot.config.studio
    return LimitsView(
        revision=snapshot.revision, limits=studio.limits, spontaneity=studio.spontaneity,
        proactive=studio.proactive, local_exempt_from_budget=studio.local_exempt_from_budget, owner=owner,
    )


def _chain(snapshot: Snapshot, chain: StudioChain) -> list[StudioFallback]:
    return list(getattr(snapshot.config.studio, f"{chain}_fallbacks"))


def _with_chain(current: Snapshot, chain: StudioChain, backups: list[StudioFallback]) -> Snapshot:
    """The settings with one studio chain replaced, validated (key pairing included) but not written."""
    document = tomlkit.parse(current.text)
    set_backups(document, chain, backups)
    return validated(current, document)


def _check_backup(current: Snapshot, edit: BackupSave) -> StudioFallback:
    """The backup as it will be saved, after every check that needs no network."""
    _check_revision(current, edit.revision)
    backup = StudioFallback(**edit.backup.model_dump())
    if backup.provider not in CHAIN_PROVIDERS[edit.chain]:
        raise HTTPException(422, "That provider can't make this kind of media.")
    if backup.provider == "gemini_tts" and not backup.paid:
        raise HTTPException(422, UNPAID_GEMINI)
    if backup.api_key_env in current.config.chat_keys():
        raise HTTPException(422, MEDIA_KEY_RULE.format(name=backup.api_key_env))
    backups = _chain(current, edit.chain)
    if edit.index is None and len(backups) >= MAX_FALLBACKS:
        raise HTTPException(422, f"A chain takes at most {MAX_FALLBACKS} backups.")
    if edit.index is not None and edit.index >= len(backups):
        raise HTTPException(404, "There is no studio backup at that position. Reload settings and try again.")
    try:
        _check_keys(current.config, [ProviderEndpoint(base_url=backup.base_url, api_key_env=backup.api_key_env)])
    except KeyPairing as exc:
        raise HTTPException(422, str(exc)) from None
    return backup


def _saved(current: Snapshot, edit: BackupSave) -> Snapshot:
    backup = _check_backup(current, edit)
    backups = _chain(current, edit.chain)
    if edit.index is None:
        backups.append(backup)
    else:
        backups[edit.index] = backup
    return _with_chain(current, edit.chain, backups)


def _removed(current: Snapshot, ref: BackupRef) -> Snapshot:
    _check_revision(current, ref.revision)
    backups = _chain(current, ref.chain)
    if ref.index >= len(backups):
        raise HTTPException(404, "There is no studio backup at that position. Reload settings and try again.")
    del backups[ref.index]
    return _with_chain(current, ref.chain, backups)


def _moved(current: Snapshot, ref: BackupRef) -> Snapshot:
    _check_revision(current, ref.revision)
    backups = _chain(current, ref.chain)
    if not 1 <= ref.index < len(backups):
        raise HTTPException(404, "There is no studio backup at that position. Reload settings and try again.")
    backups[ref.index - 1], backups[ref.index] = backups[ref.index], backups[ref.index - 1]
    return _with_chain(current, ref.chain, backups)


async def _commit(app: App, change: Callable[[Snapshot], Snapshot], failure: str,
                  part: Callable[[StudioConfig], dict] | None = None) -> Snapshot:
    """Write one studio change and hand the running config the new chains, or only the `part` of [studio] the change
    owns, so a disk-only edit elsewhere in the table is not applied with it. Backups are read on each use, so no route
    is rebuilt. One config write at a time, off the loop; a cancelled request still finishes the swap."""

    async def run() -> Snapshot:
        async with _CONFIG_WRITE:
            try:
                saved = await asyncio.to_thread(lambda: _apply(change, _snapshot(app.config.home)))
            except (OSError, ValueError):
                raise HTTPException(409, failure) from None
            studio = saved.config.studio if part is None else app.config.studio.model_copy(update=part(saved.config.studio))
            app.config = app.config.model_copy(update={"studio": studio})
            return saved

    return await asyncio.shield(asyncio.ensure_future(run()))


def _apply(change: Callable[[Snapshot], Snapshot], current: Snapshot) -> Snapshot:
    saved = change(current)
    _write(current, saved)
    return saved


async def _list(app: App, provider: str, *, refresh: bool) -> model_lists.ModelList:
    base = StudioFallback.model_construct(provider=provider).base_url
    address = base + MODEL_LISTS[provider]
    if provider == "openrouter_video":
        address += "?input=portrait-and-inline-audio"
    if not refresh and (listed := await model_lists.cached(app.store, address, None)):
        return listed
    secrets = await asyncio.to_thread(model_lists.secret_values, app.config)
    if provider == "openrouter_video":
        try:
            entries = await video_models(_http(app), base)
            models = model_lists.parse([entry for model, entry in entries.items() if model == entry["id"]], secrets)
        except (httpx.HTTPError, ValueError, TypeError, AttributeError) as exc:
            raise model_lists.ListUnavailable("Could not load OpenRouter's avatar models.") from exc
    else:
        models = await model_lists.fetch(_http(app), base, None, secrets=secrets, path=MODEL_LISTS[provider])
    return await model_lists.remember(app.store, address, None, models)


async def _get(app: App, url: str, headers: dict) -> httpx.Response:
    async with asyncio.timeout(TEST_TIMEOUT):
        response = await _http(app).get(url, headers=headers, follow_redirects=False, timeout=TEST_TIMEOUT)
    response.raise_for_status()
    return response


async def probe(app: App, config, backup: StudioFallback) -> TestResult:
    """Check a backup without generating media: the key is accepted and the model can make this kind of media."""
    start = monotonic()
    key = None
    try:
        _check_keys(config, [ProviderEndpoint(base_url=backup.base_url, api_key_env=backup.api_key_env)])
        if await asyncio.to_thread(config.media_key_shared, backup.api_key_env, extra_chat_values=app.running_chat_keys()):
            return TestResult(ok=False, latency_ms=0, error=SHARED_KEY.format(name=backup.api_key_env))
        key = await asyncio.to_thread(config.secret, backup.api_key_env)
        if backup.provider == "openrouter_video":
            async with asyncio.timeout(TEST_TIMEOUT):
                entry = (await video_models(_http(app), backup.base_url)).get(backup.model)
            if entry is None:
                raise VideoUnsupported(f"{backup.model} isn't a supported lip-sync avatar. "
                                       "Pick Avatar 6 Turbo or Avatar 6, which take a portrait and an audio track.")
            plan = video_plan(entry)
            price = video_rate(entry, plan)
            reply = f"The key works. Notes use {plan['resolution']} video (square Telegram crop) at ${price:g} per second."
        if not key:
            return TestResult(ok=False, latency_ms=0, error=MISSING_KEY)
        if backup.provider == "gemini_tts":
            await _get(app, f"{backup.base_url}/models/{backup.model}", {"x-goog-api-key": key})
            reply = "The key works and the model exists."
        else:
            await _get(app, backup.base_url + "/key", {"Authorization": f"Bearer {key}"})
            if backup.provider == "openrouter_video":
                return TestResult(ok=True, latency_ms=round((monotonic() - start) * 1000), reply=reply)
            listed = await _list(app, backup.provider, refresh=False)
            if not any(item.id == backup.model for item in listed.models):
                listed = await _list(app, backup.provider, refresh=True)
            if not any(item.id == backup.model for item in listed.models):
                kind = {"openrouter_image": "image", "openrouter_tts": "speech"}[backup.provider]
                return TestResult(ok=False, latency_ms=round((monotonic() - start) * 1000),
                                  error=f"OpenRouter doesn't list that model for {kind}. Pick one from the list.")
            reply = "The key works and OpenRouter lists the model."
    except (KeyPairing, VideoUnsupported) as exc:
        error = str(exc)
    except model_lists.ListUnavailable as exc:
        error = str(exc)
    except (TimeoutError, httpx.TimeoutException):
        error = "Provider test timed out."
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        error = ("The provider refused the key." if status in (401, 403)
                 else "The provider doesn't know that model." if status == 404
                 else f"Provider returned HTTP {status}.")
    except (httpx.HTTPError, httpx.InvalidURL, OSError):
        error = "Could not reach the provider."
    except (ValueError, KeyError, TypeError, AttributeError):
        error = "The provider's model list was not in the expected format."
    else:
        return TestResult(ok=True, latency_ms=round((monotonic() - start) * 1000), reply=reply)
    return TestResult(ok=False, latency_ms=round((monotonic() - start) * 1000), error=_redact(error, key))


async def probe_key(app: App, config, kind: str, api_key_env: str | None) -> TestResult:
    """Check a media provider's key without generating media: OpenRouter's key endpoint, or Gemini's model list."""
    start = monotonic()
    base = MEDIA_BASE_URLS[kind]
    key = None
    try:
        _check_keys(config, [ProviderEndpoint(base_url=base, api_key_env=api_key_env)])
        if api_key_env and await asyncio.to_thread(config.media_key_shared, api_key_env, extra_chat_values=app.running_chat_keys()):
            return TestResult(ok=False, latency_ms=0, error=SHARED_KEY.format(name=api_key_env))
        key = await asyncio.to_thread(config.secret, api_key_env) if api_key_env else None
        if not key:
            return TestResult(ok=False, latency_ms=0, error=MISSING_KEY if api_key_env else MEDIA_NEEDS_KEY)
        if kind == "gemini":
            await _get(app, f"{base}/models?pageSize=1", {"x-goog-api-key": key})
        else:
            await _get(app, base + "/key", {"Authorization": f"Bearer {key}"})
    except KeyPairing as exc:
        error = str(exc)
    except (TimeoutError, httpx.TimeoutException):
        error = "Provider test timed out."
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        error = "The provider refused the key." if status in (401, 403) else f"Provider returned HTTP {status}."
    except (httpx.HTTPError, httpx.InvalidURL, OSError):
        error = "Could not reach the provider."
    else:
        return TestResult(ok=True, latency_ms=round((monotonic() - start) * 1000), reply="The key works.")
    return TestResult(ok=False, latency_ms=round((monotonic() - start) * 1000), error=_redact(error, key))


@router.post(PREFIX + "/save")
async def save_backup(request: Request) -> ModelSettings:
    app = owner_app(request)
    edit = await _input(request, BackupSave)
    current = await asyncio.to_thread(_snapshot, app.config.home)
    backup = _check_backup(current, edit)
    try:  # built first, so the key pairing is checked on the routes as they will be saved, before anything is sent
        await asyncio.to_thread(_saved, current, edit)
    except (OSError, ValueError):
        raise HTTPException(409, "Could not save the backup. Check config.toml and its permissions.") from None
    result = await probe(app, current.config, backup)
    if not result.ok and result.error != MISSING_KEY:  # a new key variable is filled in after saving
        raise HTTPException(422, result.error or "Backup test failed.")
    saved = await _commit(app, lambda fresh: _saved(fresh, edit),
                          "Could not save the backup. Check config.toml and its permissions.")
    return await asyncio.to_thread(_settings, app, saved)


@router.post(PREFIX + "/remove")
async def remove_backup(request: Request) -> ModelSettings:
    app = owner_app(request)
    ref = await _input(request, BackupRef)
    saved = await _commit(app, lambda current: _removed(current, ref),
                          "Could not remove the backup. Check config.toml and its permissions.")
    return await asyncio.to_thread(_settings, app, saved)


@router.post(PREFIX + "/move")
async def move_backup(request: Request) -> ModelSettings:
    """Move a backup one place up. Nothing new is reached, so nothing is tested; it applies at once."""
    app = owner_app(request)
    ref = await _input(request, BackupRef)
    saved = await _commit(app, lambda current: _moved(current, ref),
                          "Could not save the order. Check config.toml and its permissions.")
    return await asyncio.to_thread(_settings, app, saved)


@router.post(PREFIX + "/test")
async def test_backup(request: Request) -> TestResult:
    app = owner_app(request)
    ref = await _input(request, BackupTest)
    snapshot = await asyncio.to_thread(_snapshot, app.config.home)
    _check_revision(snapshot, ref.revision)
    backups = _chain(snapshot, ref.chain)
    if ref.index >= len(backups):
        raise HTTPException(404, "There is no studio backup at that position. Reload settings and try again.")
    return await probe(app, snapshot.config, backups[ref.index])


@router.post(PREFIX + "/models")
async def backup_models(request: Request) -> ModelListView:
    app = owner_app(request)
    query = await _input(request, BackupListRequest)
    snapshot = await asyncio.to_thread(_snapshot, app.config.home)
    _check_revision(snapshot, query.revision)
    if query.provider not in MODEL_LISTS:
        return ModelListView(listable=False, models=[])
    try:
        listed = await _list(app, query.provider, refresh=query.refresh)
    except model_lists.ListUnavailable as exc:
        raise HTTPException(502, str(exc)) from None
    return ModelListView(
        listable=True, fetched_at=listed.fetched_at,
        models=[ListedModelView(id=item.id, name=item.name, reasoning=None, efforts=[]) for item in listed.models],
    )


class EventDayView(BaseModel):
    id: int
    day: str  # a date in Dom's time zone
    title: str
    multiplier: float  # as declared; the ceiling below still caps it
    cancelled: bool
    active: bool  # today, and not cancelled


class EventDaysView(BaseModel):
    events: list[EventDayView]  # from a week ago on
    ceiling: float  # `studio.event_day_max_multiplier`; 1 or less means event days are off
    per_week: int


class EventDayCancel(BaseModel):
    model_config = STRICT
    id: int = Field(ge=1)


async def _event_days_view(app: App) -> EventDaysView:
    rows = await app.event_days.listing(app.dispatch.now())
    return EventDaysView(
        events=[EventDayView(
            id=row["id"], day=row["day"], title=row["title"], multiplier=row["multiplier"],
            cancelled=row["cancelled_at"] is not None, active=row["active"],
        ) for row in rows],
        ceiling=app.config.studio.event_day_max_multiplier, per_week=app.config.studio.event_days_per_week,
    )


@router.get(EVENTS_PATH)
async def read_event_days(request: Request) -> EventDaysView:
    return await _event_days_view(owner_app(request))


@router.post(EVENTS_PATH + "/cancel")
async def cancel_event_day(request: Request) -> EventDaysView:
    """Cancel an event day: its limits go back to normal at once. A day already past or cancelled is a 404."""
    app = owner_app(request)
    edit = await _input(request, EventDayCancel)
    if not await app.store.cancel_event_day(edit.id, app.dispatch.now()):
        raise HTTPException(404, "No such event day, or it is already cancelled.")
    return await _event_days_view(app)


@router.get(LIMITS_PATH)
async def read_limits(request: Request) -> LimitsView:
    app = owner_app(request)
    snapshot = await asyncio.to_thread(_snapshot, app.config.home)
    return await _limits_view(app, snapshot)


@router.post(LIMITS_PATH)
async def save_limits(request: Request) -> LimitsView:
    """Save the media limits, spontaneity, proactive switch and local-budget exemption. The quota and dispatch read
    them on every turn, so a save applies at once, without a restart."""
    app = owner_app(request)
    edit = await _input(request, LimitsSave)
    saved = await _commit(app, lambda current: _limits_saved(current, edit),
                          "Could not save the media limits. Check config.toml and its permissions.",
                          part=lambda studio: {
                              "limits": studio.limits,
                              "spontaneity": studio.spontaneity,
                              "proactive": studio.proactive,
                              "local_exempt_from_budget": studio.local_exempt_from_budget,
                          })
    return await _limits_view(app, saved)
