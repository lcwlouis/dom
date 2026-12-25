"""`dom setup`: where the media studio runs (owner decision E82), and the notes that belong at setup (E80).

A studio can run on the same machine as Dom, on a rented cloud GPU, or not at all, with external APIs doing the
media. Each path writes its `[studio]` settings to config.toml and the token to .env; the dashboard's Services
section edits the same values later.
"""

from __future__ import annotations

import getpass
import sys
import tomllib
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Literal, get_args

import tomlkit

from dom.config import StudioConfig
from dom.onboarding.engine import (
    Changes, Choice, Context, Field, SetupError, SetupStep, StepState, TestResult, Values,
    edit_config, validate_secret,
)
from dom.onboarding.notices import STUDIO_NOTE_TAILSCALE, TAILSCALE, ZDR_NOTICE, ZDR_RECOMMENDATION
from dom.onboarding.steps.dashboard import on_listener
from dom.web.services_settings import test_studio

StudioPath = Literal["local", "cloud", "apis"]
STUDIO_PATHS = get_args(StudioPath)
LOCAL_URL = "http://127.0.0.1:8080"
MEDIA_KEY = "OPENROUTER_MEDIA_API_KEY"
# What the "external APIs only" path sets as cloud backups, from docs/guides/studio.md. Video is left out: no OpenRouter
# video endpoint offers zero data retention, so a video backup is an explicit choice in Settings.
API_BACKUPS = {
    "voice_fallbacks": {"provider": "openrouter_tts", "model": "google/gemini-3.8-flash-lite-tts", "api_key_env": MEDIA_KEY},
    "image_fallbacks": {"provider": "openrouter_image", "model": "google/gemini-2.5-flash-image", "api_key_env": MEDIA_KEY},
}


def _apply_studio_path(
    home: Path, path: StudioPath, *, base_url: str = "", token: str | None = None, media_key: str | None = None,
    keep_token: bool = False, expected=None,
) -> tuple[bool, list[str]]:
    """Write the `[studio]` settings for a path and the token to .env; returns what is still left to do.

    local: the studio at `base_url` (default on this machine). cloud: a remote `base_url` and its token, both
    required. With keep_token, the existing token is enough for an unchanged address. apis: the studio off, the voice
    and photo switches on, and cloud backups added for any chain without one.
    A config that would not validate is left untouched."""
    if path not in STUDIO_PATHS:
        raise ValueError("choose local, cloud or apis")
    if path == "cloud" and (not base_url or not (token or keep_token)):
        raise ValueError("a studio on a cloud GPU needs its address and its token")
    from dom.config import load_config

    current = load_config(home)
    todo: list[str] = []

    def mutate(document) -> None:
        studio = document.setdefault("studio", tomlkit.table())
        if path == "apis":
            studio["enabled"], studio["base_url"] = False, ""
            studio["voice"], studio["images"] = True, True
            for chain, backup in API_BACKUPS.items():
                if chain not in studio:
                    backups = tomlkit.aot()
                    backups.append(tomlkit.item(backup))
                    studio[chain] = backups
            if not (media_key or current.secret(MEDIA_KEY)):
                todo.append(f"Put your OpenRouter media key in .env as {MEDIA_KEY} (a separate key from the chat one).")
        else:
            address = StudioConfig(base_url=base_url or LOCAL_URL).base_url
            existing = current.secret(current.studio.token_env)
            if path == "cloud" and not (token or (keep_token and address == current.studio.base_url and existing)):
                raise SetupError("A cloud studio needs its token. Enter it for this address.", "token")
            studio["enabled"], studio["base_url"] = True, address
            if token is None and not existing:
                todo.append(f"Put the studio's token in .env as {current.studio.token_env}, then restart Dom.")

    keys = {current.studio.token_env: token} if token else {}
    if media_key:
        keys[MEDIA_KEY] = media_key
    changed = edit_config(home, mutate, secrets=keys, expected=expected or current)
    return changed, todo


def apply_studio_path(home: Path, path: StudioPath, *, base_url: str = "", token: str | None = None) -> list[str]:
    _, todo = _apply_studio_path(home, path, base_url=base_url, token=token)
    return todo


def _current_studio(home: Path) -> str:
    """A one-line summary of studio settings already in config.toml, or "" when there are none to replace."""
    try:
        studio = tomllib.loads((home / "config.toml").read_text()).get("studio") or {}
    except (OSError, tomllib.TOMLDecodeError):
        return ""
    if not isinstance(studio, dict) or not (studio.get("enabled") or studio.get("base_url")):
        return ""
    return f"enabled={bool(studio.get('enabled'))}, address={studio.get('base_url') or 'none'}"


def run_setup(
    home: Path, *, ask: Callable[[str], str] | None = None, ask_secret: Callable[[str], str] | None = None,
    say: Callable[[str], None] = print, path: StudioPath | None = None, base_url: str = "",
) -> int:
    """Ask where the studio runs and write it through the shared STUDIO step."""
    from dom.config import load_config

    ask = ask or input
    injected_secret_prompt = ask_secret is not None
    ask_secret = ask_secret or getpass.getpass
    say(ZDR_RECOMMENDATION + "\n")
    if path is None:
        say(
            "Where does the media studio (voice notes, round videos, photos) run?\n"
            "  1) On this machine\n  2) On a rented cloud GPU\n  3) Nowhere: external APIs only\n"
        )
        path = {"1": "local", "2": "cloud", "3": "apis"}.get(ask("Choose 1, 2 or 3 [3]: ").strip() or "3")
        if path is None:
            say("Choose 1, 2 or 3.")
            return 1
    values: Values = {"path": path}
    if path == "cloud":
        say(STUDIO_NOTE_TAILSCALE)
    if path != "apis":
        values["url"] = base_url or ask(f"Studio address [{LOCAL_URL if path == 'local' else 'required'}]: ").strip()
        if path == "local" and not values["url"]:
            values["url"] = LOCAL_URL
        if injected_secret_prompt or sys.stdin.isatty():
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("error", getpass.GetPassWarning)
                    token = ask_secret("Studio token (hidden; leave empty to add it to .env yourself): ").strip()
            except (getpass.GetPassWarning, EOFError):
                say("A hidden terminal prompt is unavailable. Run the studio module from a terminal.")
                return 1
            if token:
                values["token"] = token
        elif path == "cloud":
            say("The cloud studio needs its token. Run the studio module from a terminal.")
            return 1
    current = _current_studio(home)
    if current and ask(f"This replaces your current studio settings ({current}). Continue? [y/N]: ").strip().lower() not in ("y", "yes"):
        say("Left the studio settings as they were.")
        return 0
    try:
        ctx = Context(home, load_config(home), lambda _p: None)
        changes = STUDIO.apply(ctx, values)
    except (OSError, ValueError) as exc:
        if path == "cloud" and not values.get("token"):
            detail = "a studio on a cloud GPU needs its address and its token"
        elif isinstance(exc, SetupError):
            detail = str(exc)
        else:
            detail = "check the studio address, token and home permissions"
        say(f"Setup stopped: {detail}")
        return 1
    say(f"Saved the {path} studio path to {home / 'config.toml'} (the previous file is config.toml.bak).")
    if changes.detail:
        say(f"Next: {changes.detail}")
    return 0


def _studio_fields(ctx: Context, values: Values) -> list[Field]:
    studio = ctx.config.studio
    default = ("local" if studio.base_url == LOCAL_URL else "cloud") if studio.enabled and studio.base_url else "apis"
    fields = [Field("path", "Where the media studio runs", "choice", default, (
        Choice("local", "On this machine"), Choice("cloud", "On a rented cloud GPU"), Choice("apis", "External APIs only"),
    ))]
    path = values.get("path", default)
    if path == "apis":
        fields.append(Field("media_key", "Separate OpenRouter media key (optional)", "secret", secret_env=MEDIA_KEY))
    else:
        taken = _is_dashboard(ctx, LOCAL_URL)
        label = f"Studio address (Dom's dashboard has port {ctx.config.web.port})" if taken else "Studio address"
        local = "" if taken else LOCAL_URL
        fields.extend([
            Field("url", label, default=studio.base_url or (local if path == "local" else ""), required=True),
            Field("token", "Studio token", "secret", secret_env=studio.token_env, required=path == "cloud"),
        ])
    return fields


def _studio_state(ctx: Context) -> StepState:
    studio = ctx.config.studio
    set_token = bool(ctx.config.secret(studio.token_env))
    present = frozenset({studio.token_env}) if set_token else frozenset()
    if studio.enabled:
        return StepState(bool(studio.base_url and set_token), "Studio enabled.", present)
    return StepState(bool(studio.fallbacks), "Cloud backups configured." if studio.fallbacks else "Studio off.", present)


def _is_dashboard(ctx: Context, url: str) -> bool:
    web = ctx.config.web
    return web.enabled and on_listener(url, web.bind, web.port)


def _studio_candidate(ctx: Context, values: Values) -> tuple[str, str | None]:
    if values["path"] == "apis":
        return "", None
    address = StudioConfig(base_url=values["url"]).base_url
    if _is_dashboard(ctx, address):
        raise SetupError("That address is Dom's own dashboard. Enter the studio's address, on another port.", "url")
    existing = ctx.config.secret(ctx.config.studio.token_env)
    token = values.get("token") or (existing if address == ctx.config.studio.base_url else None)
    if values["path"] == "cloud" and not token:
        raise SetupError("A cloud studio needs its token. Enter it for this address.", "token")
    if not token and existing and address != ctx.config.studio.base_url:
        raise SetupError("The studio address changed. Enter a token for the new address before saving.", "token")
    if token:
        validate_secret(ctx.config.studio.token_env, token)
    return address, token


async def _studio_probe(ctx: Context, values: Values) -> TestResult:
    address, token = _studio_candidate(ctx, values)
    if not address:
        return TestResult(notices=(ZDR_NOTICE,))
    if not token:
        return TestResult("warn", "Studio check skipped until a token is set.", checked=False)
    assert ctx.http is not None
    result = await test_studio(ctx.http, address, token)
    return TestResult(
        "ok" if result.ok else "fail", result.detail,
        (TAILSCALE, ZDR_NOTICE) if values["path"] == "cloud" else (ZDR_NOTICE,),
    )


def _studio_save(ctx: Context, values: Values) -> Changes:
    address, _ = _studio_candidate(ctx, values)
    changed, todo = _apply_studio_path(
        ctx.home, values["path"], base_url=address, token=values.get("token") or None,
        media_key=values.get("media_key") or None, keep_token=True, expected=ctx.config,
    )
    return Changes(changed, " ".join(todo))


STUDIO = SetupStep(
    "studio", "studio", "Media studio", _studio_fields, _studio_state, _studio_save,
    _studio_candidate, _studio_probe, tier="optional", notices_once=(TAILSCALE, ZDR_NOTICE),
)
