"""Shared onboarding data and execution, independent of prompts and HTTP routes."""

from __future__ import annotations

import logging
import sys
import tomllib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal, Protocol

import httpx
import tomlkit

from dom.config import Config, _ENV_NAME, _ENV_VALUE, _replace_file, config_write_lock, load_config, set_dotenv_many, validate_config
from dom.secret_patterns import API_KEY, BEARER_TOKEN, TELEGRAM_BOT_TOKEN
from dom.secrets import redact_secrets, secret_redaction_scope

Tier = Literal["required", "recommended", "optional"]
Surface = Literal["cli", "web", "web_setup"]
Values = dict[str, str]
CLI = frozenset({"cli"})
WEB_SETUP = CLI | {"web_setup"}
ALL_SURFACES = WEB_SETUP | {"web"}

EMBEDDED_SECRET_LENGTH = 12  # a saved value this long inside a visible field was pasted there
_SECRET_SHAPES = (API_KEY, BEARER_TOKEN, TELEGRAM_BOT_TOKEN)

log = logging.getLogger(__name__)


class SetupError(ValueError):
    """An error with a fixed, owner-facing message. `field` names the one answer to ask for again, when there is one."""

    def __init__(self, message: str = "", field: str | None = None):
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class Choice:
    value: str
    label: str


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    kind: Literal["text", "secret", "choice", "bool", "number", "time_range"] = "text"
    default: str | None = None
    choices: tuple[Choice, ...] = ()
    help: str = ""
    secret_env: str | None = None
    required: bool = False
    keeps_current: bool = False  # the current value can't be shown: no default is offered, and no answer keeps it
    refreshes: bool = False  # a new answer can change what else is asked, so the browser asks for the fields again


@dataclass(frozen=True)
class Notice:
    id: str
    text: str


@dataclass(frozen=True)
class StepState:
    configured: bool
    detail: str = ""
    secrets_set: frozenset[str] = frozenset()


@dataclass(frozen=True)
class TestResult:
    status: Literal["ok", "warn", "fail"] = "ok"
    detail: str = ""
    notices: tuple[Notice, ...] = ()
    confirmation: str = ""
    bot_username: str = ""
    checked: bool = True
    field: str | None = None  # a failed check that is one answer's fault: the field to ask for again


@dataclass(frozen=True)
class Changes:
    changed: bool = False
    detail: str = ""


@dataclass(frozen=True)
class Context:
    home: Path
    config: Config
    running_pid: Callable[[Path], int | None]
    platform: str = sys.platform
    surface: Surface = "cli"
    first_run: bool = False
    confirmed: frozenset[str] = frozenset()
    offline: bool = False  # `dom setup --offline`: nothing leaves this machine, not even a lookup that needs no key
    own_port: int = 0  # the port the setup server listens on: free again at handover, and the dashboard's default
    http: httpx.AsyncClient | None = field(default=None, repr=False)

    @property
    def running(self) -> bool:
        return self.running_pid(self.home) is not None

    def refresh(self) -> Context:
        return replace(self, config=load_config(self.home))


class Step(Protocol):
    id: str
    module: str
    tier: Tier
    surfaces: frozenset[Surface]
    notices_once: tuple[Notice, ...]

    def current(self, ctx: Context) -> StepState: ...
    def fields(self, ctx: Context, values: Values | None = None) -> list[Field]: ...
    async def test(self, ctx: Context, values: Values, *, offline: bool = False) -> TestResult: ...
    def apply(self, ctx: Context, values: Values) -> Changes: ...


@dataclass(frozen=True)
class SetupStep:
    id: str
    module: str
    title: str
    fields_for: Callable[[Context, Values], list[Field]]
    state_for: Callable[[Context], StepState]
    save: Callable[[Context, Values], Changes]
    validate: Callable[[Context, Values], None]
    probe: Callable[[Context, Values], Awaitable[TestResult]] | None = None
    tier: Tier = "required"
    surfaces: frozenset[Surface] = ALL_SURFACES
    notices_once: tuple[Notice, ...] = ()
    defaulted: bool = False  # it works with its defaults, so "configured" can't tell whether the owner ever answered it

    def current(self, ctx: Context) -> StepState:
        state = self.state_for(ctx)
        return replace(state, detail=safe_text(state.detail, ctx.config))

    def fields(self, ctx: Context, values: Values | None = None) -> list[Field]:
        return [_offered(item, ctx.config) for item in self.fields_for(ctx, values or {})]

    async def test(self, ctx: Context, values: Values, *, offline: bool = False) -> TestResult:
        with secret_redaction_scope(self._secrets(ctx, values)):
            try:
                values = self._validated(ctx, values)
                if self.probe is None:
                    return TestResult()
                if offline:
                    return TestResult("warn", "Live check skipped. Saved values will be untested.", checked=False)
                if ctx.http is None:
                    async with httpx.AsyncClient(timeout=8) as http:
                        result = await self.probe(replace(ctx, http=http), values)
                else:
                    result = await self.probe(ctx, values)
                return replace(
                    result,
                    detail=safe_text(result.detail, ctx.config),
                    confirmation=safe_text(result.confirmation, ctx.config),
                    bot_username=safe_text(result.bot_username, ctx.config),
                )
            except SetupError as exc:
                return TestResult("fail", safe_text(str(exc), ctx.config), field=exc.field)
            except (OSError, ValueError, httpx.HTTPError, httpx.InvalidURL):
                log.warning("Onboarding check %s failed.", self.id)
                return TestResult("fail", "Check the values and connectivity, then try again.")

    def apply(self, ctx: Context, values: Values) -> Changes:
        with secret_redaction_scope(self._secrets(ctx, values)):
            try:
                values = self._validated(ctx, values)
                result = self.save(ctx, values)
                return replace(result, detail=safe_text(result.detail, ctx.config))
            except SetupError:
                raise
            except (OSError, ValueError):
                log.warning("Onboarding save %s failed.", self.id)
                raise SetupError("Could not save this step. Check the values and home permissions.") from None

    def _validated(self, ctx: Context, values: Values) -> Values:
        if ctx.surface not in self.surfaces:
            raise SetupError("Run this step on the host.")
        if any(not isinstance(value, str) for value in values.values()):
            raise SetupError("Enter a text value for each field.")
        values = dict(values)
        for item in self.fields_for(ctx, values):
            if item.kind != "secret" and item.default is not None:
                values.setdefault(item.name, item.default)
        fields = self.fields_for(ctx, values)
        if values.keys() - {item.name for item in fields}:
            raise SetupError("This step received an unexpected field.")
        typed = self._secrets(ctx, values)
        for item in fields:
            value = values.get(item.name, "")
            try:
                if value and item.kind == "secret":
                    validate_secret(item.secret_env or "", value)
                elif value and item.kind not in ("choice", "bool") and _holds_secret(value, ctx.config, typed):
                    raise SetupError("Use a hidden credential field to enter a key or token.")
                if value and item.kind in ("choice", "bool") and value not in {choice.value for choice in item.choices}:
                    raise SetupError(f"Choose one of the options for {item.label}.")
                if not value and item.required and not (item.secret_env and ctx.config.secret(item.secret_env)):
                    raise SetupError(f"{item.label} is required.")
            except SetupError as exc:
                raise SetupError(str(exc), item.name) from None
        self.validate(ctx, values)
        return values

    def _secrets(self, ctx: Context, values: Values) -> list[str]:
        names = {item.name for item in self.fields_for(ctx, values) if item.kind == "secret"}
        return [value for name, value in values.items() if name in names and isinstance(value, str)]


def safe_text(text: str, config: Config) -> str:
    text = redact_secrets(text, config)
    for pattern in _SECRET_SHAPES:
        text = pattern.sub("[redacted]", text)
    return text


def _offered(item: Field, config: Config) -> Field:
    """A field as a renderer may show it. A default that redaction would change is withheld rather than offered as
    "[redacted]", which an accepted default would then save."""
    if not item.default:
        return item
    if item.kind == "secret":
        return replace(item, default=None)
    if item.kind in ("choice", "bool") or safe_text(item.default, config) == item.default:
        return item
    return replace(item, default=None, keeps_current=True)


def _holds_secret(value: str, config: Config, typed: list[str]) -> bool:
    """Whether a visible value carries a credential. Stricter than redaction, which hides too much rather than too
    little: a short saved value such as "ollama" also turns up in ordinary hostnames."""
    if any(pattern.search(value) for pattern in _SECRET_SHAPES):
        return True
    known = [config.secret(name) for name in config.secret_names()] + typed
    return any(
        secret and len(secret) >= 4 and (value == secret or len(secret) >= EMBEDDED_SECRET_LENGTH and secret in value)
        for secret in known
    )


def validate_secret(name: str, value: str) -> None:
    if not _ENV_NAME.fullmatch(name) or not _ENV_VALUE.fullmatch(value):
        raise SetupError("Use a single key or token without spaces.")
    if name == "TELEGRAM_BOT_TOKEN":
        if not TELEGRAM_BOT_TOKEN.fullmatch(value) or API_KEY.fullmatch(value):
            raise SetupError(
                "That doesn't look like a bot token. BotFather's looks like 1234567:AA… (digits, a colon, then about "
                "35 letters and numbers)."
            )
    elif TELEGRAM_BOT_TOKEN.fullmatch(value):
        raise SetupError("This field expects a key, and the value looks like a Telegram bot token.")
    if name == "GOOGLE_CLIENT_ID" and not value.endswith(".apps.googleusercontent.com"):
        raise SetupError("Use a Google OAuth client ID ending in .apps.googleusercontent.com.")


PROGRESS_FILE = ".setup-answered"


def answered_steps(home: Path) -> frozenset[str]:
    """The setup steps the owner has answered or confirmed, in the terminal or the browser. A step that works with its
    defaults (the time zone, sleep hours) can't tell this by itself."""
    try:
        return frozenset((home / PROGRESS_FILE).read_text().split())
    except OSError:
        return frozenset()


def mark_answered(home: Path, step_id: str) -> None:
    if step_id in answered_steps(home):
        return
    try:
        with (home / PROGRESS_FILE).open("a") as progress:
            progress.write(f"{step_id}\n")
    except OSError:
        log.warning("Could not record the setup progress.")  # only a re-run asks again


def save_secrets(home: Path, updates: dict[str, str]) -> bool:
    for name, value in updates.items():
        validate_secret(name, value)
    return set_dotenv_many(home, updates, private=True, template=home / ".env.example")


def edit_config(
    home: Path, mutate: Callable[[tomlkit.TOMLDocument], None], *, secrets: dict[str, str] | None = None,
    expected: Config | None = None,
) -> bool:
    """Validate before saving. Save any new key first so a retry can finish a config change after interruption."""
    path = home / "config.toml"
    with config_write_lock(home):
        old = path.read_bytes().decode("utf-8")
        if expected is not None and validate_config(home, tomllib.loads(old)) != expected:
            raise SetupError("Configuration changed during setup. Run this step again.")
        document = tomlkit.parse(old)
        mutate(document)
        new = tomlkit.dumps(document)
        validate_config(home, tomllib.loads(new))
        secret_changed = save_secrets(home, secrets or {})
        if new == old:
            return secret_changed
        _replace_file(home / "config.toml.bak", old, mode=0o600, durable=False)
        _replace_file(path, new)
        return True
