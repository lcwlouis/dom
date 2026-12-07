"""Host-side Google credentials and the first backup."""

from __future__ import annotations

import json
import shlex
import sqlite3
import tarfile

from dom import doctor
from dom.backup import ARCHIVE_NAME, backup
from dom.google import CALLBACK_PATH, CLIENT_ID_ENV, CLIENT_SECRET_ENV, STATE_KEY
from dom.notice import dashboard_url
from dom.onboarding.engine import (
    CLI, Changes, Context, Field, SetupError, SetupStep, StepState, Values, save_secrets, validate_secret,
)
from dom.onboarding.steps.credentials import read_kv


def google_redirect(ctx: Context) -> str:
    redirect = dashboard_url(ctx.config.web.public_url, CALLBACK_PATH)
    if not ctx.config.web.enabled or not redirect:
        raise SetupError("Set up the dashboard with an HTTPS public URL before configuring Google.")
    return redirect


def google_state(ctx: Context) -> tuple[bool, dict]:
    available = all(ctx.config.secret(name) for name in (CLIENT_ID_ENV, CLIENT_SECRET_ENV))
    try:
        saved = json.loads(read_kv(ctx.home, STATE_KEY) or "{}")
    except (OSError, sqlite3.Error, ValueError):
        saved = {}
    return available, saved if isinstance(saved, dict) else {}


def _google_current(ctx: Context) -> StepState:
    present, saved = google_state(ctx)
    if saved.get("status") == "connected":
        scopes = saved.get("scopes")
        count = len(scopes) if isinstance(scopes, list) else 0
        detail = f"Connected, {count} granted scopes. See the Google card for the list."
    else:
        detail = "Client set. Connect in Settings → Services → Google." if present else "Client credentials needed."
    names = frozenset(name for name in (CLIENT_ID_ENV, CLIENT_SECRET_ENV) if ctx.config.secret(name))
    return StepState(present and saved.get("status") == "connected", detail, names)


def _google_fields(ctx: Context, _values: Values) -> list[Field]:
    return [
        Field("client_id", "Google OAuth client ID", "secret", secret_env=CLIENT_ID_ENV, required=True),
        Field("client_secret", "Google OAuth client secret", "secret", secret_env=CLIENT_SECRET_ENV, required=True),
    ]


def _google_keys(ctx: Context, values: Values) -> dict[str, str]:
    # The dashboard may write the client only while Google is disconnected, so a browser session can't swap the OAuth
    # client under a live connection. Disconnecting first is the explicit way to change it.
    if ctx.surface == "web":
        try:
            status = json.loads(read_kv(ctx.home, STATE_KEY) or "{}").get("status", "disconnected")
        except (OSError, sqlite3.Error, ValueError, AttributeError):
            raise SetupError("Could not read Google's state, so the client can't be changed now. Try again.") from None
        if status != "disconnected":  # connected, or needing a reconnect: the same client still holds the grant
            raise SetupError("Disconnect Google first (Settings → Services → Google), then change the client.")
    google_redirect(ctx)
    keys = {item.secret_env: values[item.name] for item in _google_fields(ctx, values) if values.get(item.name)}
    for item in _google_fields(ctx, values):
        validate_secret(item.secret_env, keys.get(item.secret_env) or ctx.config.secret(item.secret_env) or "")
    return keys


def _save_google(ctx: Context, values: Values) -> Changes:
    return Changes(
        save_secrets(ctx.home, _google_keys(ctx, values)),
        "If Dom is running and credentials changed, restart him. Then open Settings → Services → Google → Connect Google.",
    )


GOOGLE = SetupStep(
    "google.client", "google", "Google OAuth client", _google_fields, _google_current, _save_google,
    _google_keys, tier="optional", surfaces=CLI | {"web"},
)


def _backup_current(ctx: Context) -> StepState:
    check = doctor._backups(ctx.home)
    return StepState(check.status == "ok", check.detail)


def _save_backup(ctx: Context, _values: Values) -> Changes:
    destination = ctx.home.parent / "backups"
    if destination.is_dir() and any(
        ARCHIVE_NAME.fullmatch(path.name) and path.is_file() and not path.is_symlink()
        for path in destination.iterdir()
    ):
        return Changes()
    if not (ctx.home / "state.db").is_file():
        return Changes(detail="Start Dom before taking the first backup.")
    try:
        archive = backup(ctx.home)
    except (OSError, ValueError, sqlite3.Error, tarfile.TarError) as exc:
        raise SetupError("Could not take the first backup. Check the database and backup directory.") from exc
    return Changes(True, f"First backup: {archive}")


BACKUPS = SetupStep(
    "backups", "backups", "Backups", lambda _ctx, _values: [], _backup_current, _save_backup,
    lambda _ctx, _values: None, tier="recommended",
)


def cron_line(ctx: Context) -> str:
    return f"0 4 * * * dom backup {shlex.quote(str(ctx.home))}"
