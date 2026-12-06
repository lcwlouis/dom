"""Home preparation and Telegram credentials."""

from __future__ import annotations

import re
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

import httpx

from dom import doctor
from dom.claim import write_claim_code
from dom.config import config_write_lock, load_config
from dom.home import init_home
from dom.onboarding.engine import (
    WEB_SETUP, Changes, Context, Field, Notice, SetupError, SetupStep, StepState, TestResult, Values,
    save_secrets, validate_secret,
)

TOKEN = doctor.BOT_TOKEN_ENV
GROUP_PRIVACY = Notice("telegram.privacy", "Group privacy is on. In BotFather, turn it off under Bot Settings → Group Privacy if Dom should see ordinary group messages.")
BOT_CHANGE = "Use a different bot? At next start, Dom may set aside the old bot's messages and expire its buttons."


def prepare_home(home: Path, *, new_claim_code: bool = False) -> bool:
    created = not home.exists() or (home.is_dir() and not any(home.iterdir()))
    if created:
        init_home(home)
    if not (home / "config.toml").is_file():
        raise SetupError("Use a new, empty folder or an existing Dom home.")
    tighten_env(home)
    with config_write_lock(home):
        if load_config(home).owner_id is None and (new_claim_code or not (home / ".claim").exists()):
            write_claim_code(home)
    return created


def tighten_env(home: Path) -> None:
    """Make an existing .env readable by its owner only, whether or not this run writes a secret."""
    path = home / ".env"
    try:
        if path.is_file() and stat.S_IMODE(path.stat().st_mode) & 0o077:
            path.chmod(0o600)
    except OSError:
        raise SetupError("Could not restrict .env to its owner (mode 0600). Check who owns it.") from None


def read_kv(home: Path, key: str) -> str | None:
    database = home / "state.db"
    if not database.is_file():
        return None
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True, timeout=2)) as db:
        row = db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def configured_secret(ctx: Context, name: str) -> StepState:
    present = bool(ctx.config.secret(name))
    return StepState(present, "Set." if present else "Key needed.", frozenset({name}) if present else frozenset())


def _token(ctx: Context, values: Values) -> str:
    return values.get("token") or ctx.config.secret(TOKEN) or ""


def _validate_telegram(ctx: Context, values: Values) -> None:
    token = _token(ctx, values)
    if ctx.running and token != ctx.config.secret(TOKEN):
        raise SetupError("Stop Dom before changing the Telegram bot token.")
    validate_secret(TOKEN, token)


def _bot_change(ctx: Context, token: str) -> bool:
    old = ctx.config.secret(TOKEN) or ""
    recorded = read_kv(ctx.home, "bot_id")
    old_ids = {value for value in (old.partition(":")[0], recorded) if value and value.isdecimal()}
    return any(value != token.partition(":")[0] for value in old_ids)


async def _probe_telegram(ctx: Context, values: Values) -> TestResult:
    assert ctx.http is not None
    token = _token(ctx, values)
    try:
        identity = await doctor.telegram_identity(ctx.http, token)
    except (AttributeError, KeyError, TypeError, ValueError, httpx.HTTPError, httpx.InvalidURL) as exc:
        raise SetupError("Telegram refused the check. Verify the token and Telegram connectivity.") from exc
    username = identity.get("username", "")
    if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
        raise SetupError("Telegram did not return a bot username.")
    return TestResult(
        detail=f"Telegram accepted the token for {username}.",
        notices=() if identity.get("can_read_all_group_messages") is True else (GROUP_PRIVACY,),
        confirmation=BOT_CHANGE if _bot_change(ctx, token) else "",
        bot_username=username,
    )


def _save_telegram(ctx: Context, values: Values) -> Changes:
    if not values.get("token"):
        return Changes()
    with config_write_lock(ctx.home):
        _validate_telegram(ctx, values)
        if _bot_change(ctx, values["token"]) and "telegram.token" not in ctx.confirmed:
            raise SetupError(BOT_CHANGE)
        return Changes(save_secrets(ctx.home, {TOKEN: values["token"]}))


TELEGRAM = SetupStep(
    "telegram.token", "telegram", "Telegram bot",
    lambda _ctx, _values: [Field("token", "Bot token from BotFather", "secret", secret_env=TOKEN, required=True)],
    lambda ctx: configured_secret(ctx, TOKEN), _save_telegram, _validate_telegram, _probe_telegram,
    surfaces=WEB_SETUP, notices_once=(GROUP_PRIVACY,),
)


def require_bot_change_confirmation(ctx: Context, values: Values) -> bool:
    return _bot_change(ctx, _token(ctx, values))
