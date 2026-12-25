"""Plugin slash commands and dashboard panels.

Both run the approved plugin version in the same sandbox, with the same limits, as its tools.
A command gets only the text after `/name` and the chat's scope. A panel gets nothing.
Command replies are plain text; panel results are data Dom checks here and renders with its own template.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING

from aiogram.types import BotCommand, LinkPreviewOptions, Message

from dom.guard import check_local_private_text
from dom.models import IncomingMessage
from dom.plugins import secrets as plugin_secrets
from dom.plugins.manifest import PanelManifest, Plugin
from dom.plugins.runner import (
    PluginBusy, PluginError, PluginProcessError, PluginProtocolError, PluginTimeout, PluginsUnavailable,
)
from dom.presence import read_habits
from dom.skills import _visible
from dom.telegram import gate
from dom.telegram.executor import pause_command_reply_recording, send_text

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)

MAX_COMMAND_ARGS = 1024  # characters after /name
MAX_REPLY = 2000  # characters of a command's reply; Telegram allows 4096
COMMAND_COOLDOWN_SECONDS = 10.0  # per chat, outside the owner DM
MAX_MENU = 100  # Telegram's limit for one command list

# Panel schema limits. With the 16 KB output cap these keep a panel small enough to read at a glance.
MAX_PANEL_TITLE = 120
MAX_PARAGRAPHS, MAX_PARAGRAPH = 10, 1000
MAX_ITEMS, MAX_KEY, MAX_VALUE = 30, 80, 500
MAX_COLUMNS, MAX_ROWS, MAX_CELL = 8, 50, 200
PANEL_KEYS = {"title", "paragraphs", "items", "table"}


# ---- commands -------------------------------------------------------------------------------

def _arguments(text: str) -> str:
    """Everything after the `/name[@bot]` token, with outer whitespace removed and inner spacing kept."""
    parts = text.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def _hint(error: Exception) -> str:
    """What the owner can do about the common failure: a plugin that tries to keep files."""
    text = str(error)
    if "Read-only file system" in text or "No space left" in text:
        return " (plugins cannot save files between runs; an offline version can use plugin storage)"
    return ""


async def _note_failure(app: App, chat_id: int, what: str, error: Exception) -> None:
    """Tell Dom in the affected chat that a plugin run failed, without copying plugin output into history."""
    if _hint(error):
        why = ", because it tried to save a file"
    elif isinstance(error, PluginsUnavailable) or str(error) == "sandbox unavailable":
        why = ", because the plugin sandbox was unavailable"
    elif isinstance(error, PluginTimeout):
        why = ", because the plugin timed out"
    elif isinstance(error, PluginProcessError):
        why = ", because the plugin crashed"
    elif isinstance(error, PluginProtocolError):
        why = ", because the plugin returned invalid data"
    elif isinstance(error, PluginError):
        why = ", because the plugin reported an error"
    elif isinstance(error, ValueError):
        why = ", because the plugin returned invalid data"
    elif type(error).__name__.startswith("Telegram"):
        why = ", because Telegram could not deliver its result"
    else:
        why = ", because the plugin hit an internal error"
    try:
        await app.store.record_chat_event_limited(
            chat_id, f"plugin:{what[:80]}", f"{what} failed when it ran{why}",
        )
    except Exception:
        log.exception("could not record a plugin failure")


def _plain(text: str) -> str:
    """Drop control, bidi and invisible characters (newlines and tabs stay) and bound the length."""
    text = "".join(char for char in text if _visible(char)).strip()
    return text if len(text) <= MAX_REPLY else text[:MAX_REPLY - 1] + "…"


async def _reply(app: App, chat_id: int, text: str) -> None:
    # No parse mode and no link previews: the text is shown exactly as written and fetches nothing.
    await send_text(
        app.bot, chat_id, text, link_preview_options=LinkPreviewOptions(is_disabled=True), sleep=app.sleep,
    )


async def handle_command(
    app: App, message: Message | None, msg: IncomingMessage, command: str,
    *, on_accept: Callable[[], Awaitable[None]] | None = None,
) -> bool:
    """Run an approved plugin's `/command`. False (the message is handled as usual) if no plugin offers it here."""
    if msg.is_bot or (message is not None and (message.from_user is None or message.sender_chat is not None)):
        return False  # bots and channel posts never trigger plugins
    name = command.removeprefix("/")
    scope = app.store.scope_for(msg.chat_id, msg.chat_type)
    entry = next(((p, c) for p, c in await app.plugins.command_entries(scope) if c.name == name), None)
    if entry is None or await gate.decide(app.store, msg, app.owner_id) != "process":
        return False
    if on_accept is not None:
        await on_accept()
    plugin, declared = entry
    habits = await asyncio.to_thread(read_habits, app.home)
    # peek, not state: this runs outside the chat lock, so it must not write the presence row
    asleep = app.dispatch.presence.peek(await app.store.get_presence(msg.chat_id), habits)[0] == "asleep"
    if asleep and scope != "owner_dm":
        return False  # asleep: an ordinary message he sees when he wakes, not a command he answers
    if scope != "owner_dm":
        last = app.plugin_command_times.get(msg.chat_id)
        if last is not None and monotonic() - last < COMMAND_COOLDOWN_SECONDS:
            return True  # silently dropped: a busy group must not turn Dom into a spam relay
        app.plugin_command_times[msg.chat_id] = monotonic()
    args = _arguments(msg.text)
    # A plugin with a saved secret runs only on the owner's own typing in his DM: like /relay, never on a forward, an
    # inline bot's text or a quote from another chat (IncomingMessage.forwarded).
    owner = scope == "owner_dm" and app.owner_id is not None and msg.chat_id == msg.sender_id == app.owner_id
    text = await _run_command(app, plugin, declared.name, args, scope, msg.chat_id, owner=owner,
                              outside=msg.forwarded)
    if await gate.decide(app.store, msg, app.owner_id) != "process":
        return True  # the chat could be blocked while the sandbox is answering
    if text:
        try:
            await _reply(app, msg.chat_id, text)
        except Exception as error:
            await _note_failure(app, msg.chat_id, f"/{name} result from plugin {plugin.manifest.name}", error)
            raise
    if asleep:  # the owner woke him for this
        async with pause_command_reply_recording():
            await app.dispatch.grumble_after_command(msg.chat_id, declared.name, args)
    log.info("plugin command /%s (%s) ran in a %s chat", name, plugin.manifest.name, scope)
    return True


async def _run_command(app: App, plugin: Plugin, name: str, text: str, scope: str, chat_id: int, *, owner: bool,
                       outside: bool) -> str:
    """`owner`: the owner typed it in his own DM. `outside`: forwarded, quoted or from an inline bot."""
    if len(text) > MAX_COMMAND_ARGS:
        return f"That's too long for /{name}: at most {MAX_COMMAND_ARGS} characters."
    request = {"command": name, "args": text, "scope": scope}
    try:
        with app.plugin_runner.active(plugin.manifest.name):
            folder = await app.plugins.approved_folder(plugin)
            if folder is None:
                return f"/{name} is no longer approved."
            # Resolve the folder before taking the private snapshot. Don't pass
            # any text to the sandbox if the chat lost access during either read.
            config, home = app.config, app.home
            try:
                await asyncio.to_thread(check_local_private_text, config, home, [text])
            except (OSError, UnicodeError):
                return f"Not sent to /{name}. The privacy check is unavailable."
            except ValueError as error:
                return f"Not sent to /{name}: {error}" if owner else f"Not sent to /{name}."
            if await gate.decide_chat(app.store, chat_id, app.owner_id) != "process":
                return ""
            secrets = await plugin_secrets.options(app, plugin, owner=owner, outside=outside)
            if config is not app.config or home is not app.home or (owner and app.owner_id != chat_id):
                return f"Not sent to /{name}. Settings changed. Try again."
            result = await asyncio.to_thread(
                app.plugin_runner.run_request, folder, request, plugin.manifest, approved_hash=plugin.hash, **secrets,
            )
    except plugin_secrets.Refused as refused:
        if refused.outside:
            return (f"Type /{name} yourself: a plugin that uses a saved secret never runs on forwarded, quoted or "
                    "inline-bot text.")
        return f"/{name} runs only in the owner's own DM."
    except PluginBusy:
        return "Plugins are busy. Try again in a moment."
    except PluginsUnavailable as error:
        await _note_failure(app, chat_id, f"/{name} from plugin {plugin.manifest.name}", error)
        return _plain(str(error)) if owner else "Plugins are unavailable right now."
    except PluginError as error:
        await _note_failure(app, chat_id, f"/{name} from plugin {plugin.manifest.name}", error)
        return _plain(f"/{name} failed: {error}{_hint(error)}") if owner else f"/{name} didn't work this time."
    except (OSError, ValueError, RuntimeError) as error:
        await _note_failure(app, chat_id, f"/{name} from plugin {plugin.manifest.name}", error)
        return f"/{name} could not run."
    return _plain(result) if isinstance(result, str) else ""


async def menu_commands(app: App) -> list[BotCommand]:
    """Approved plugin commands for the owner's "/" menu. Telegram only shows Dom's menu in the owner DM."""
    try:
        entries = await app.plugins.command_entries("owner_dm")
    except Exception:
        log.exception("could not list plugin commands")
        return []
    return [BotCommand(command=c.name, description=c.description) for _, c in entries]


# ---- panels ---------------------------------------------------------------------------------

@dataclass(frozen=True)
class PanelData:
    title: str
    paragraphs: tuple[str, ...]
    pairs: tuple[tuple[str, str], ...]
    columns: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]


def _text(value: object, maximum: int, field: str, *, lines: bool = False, numbers: bool = False) -> str:
    if numbers and type(value) in (int, float) and math.isfinite(value):  # bool is not a number here
        value = str(value)
    if not isinstance(value, str) or len(value) > maximum or not _visible(value) or (not lines and "\n" in value):
        raise ValueError(f"{field} must be visible text of up to {maximum} characters.")
    return value


def _list(value: object, maximum: int, field: str) -> list:
    if not isinstance(value, list) or len(value) > maximum:
        raise ValueError(f"{field} must be a list of at most {maximum} entries.")
    return value


def validate_panel(data: object) -> PanelData:
    """Check a panel result against the schema. Anything else, HTML included, is refused, never cleaned."""
    if not isinstance(data, dict) or set(data) - PANEL_KEYS:
        raise ValueError(f"A panel is an object with only these keys: {', '.join(sorted(PANEL_KEYS))}.")
    title = _text(data.get("title", ""), MAX_PANEL_TITLE, "title")
    paragraphs = tuple(
        _text(text, MAX_PARAGRAPH, "paragraph", lines=True)
        for text in _list(data.get("paragraphs", []), MAX_PARAGRAPHS, "paragraphs")
    )
    pairs = []
    for item in _list(data.get("items", []), MAX_ITEMS, "items"):
        if not isinstance(item, list) or len(item) != 2:
            raise ValueError("Each item is a [key, value] pair.")
        pairs.append((_text(item[0], MAX_KEY, "item key"), _text(item[1], MAX_VALUE, "item value", numbers=True)))
    columns, rows = (), ()
    if "table" in data:
        table = data["table"]
        if not isinstance(table, dict) or set(table) != {"columns", "rows"}:
            raise ValueError('A table is {"columns": [...], "rows": [[...], ...]}.')
        columns = tuple(_text(c, MAX_CELL, "column") for c in _list(table["columns"], MAX_COLUMNS, "columns"))
        if not columns:
            raise ValueError("A table needs at least one column.")
        rows = tuple(
            tuple(_text(cell, MAX_CELL, "cell", numbers=True) for cell in _list(row, len(columns), "row"))
            for row in _list(table["rows"], MAX_ROWS, "rows")
        )
        if any(len(row) != len(columns) for row in rows):
            raise ValueError("Every table row needs one cell per column.")
    return PanelData(title, paragraphs, tuple(pairs), columns, rows)


async def find_panel(app: App, name: str, panel_id: str) -> tuple[Plugin, PanelManifest] | None:
    return next(((p, panel) for p, panel in await app.plugins.panel_entries()
                 if p.manifest.name == name and panel.id == panel_id), None)


async def run_panel(
    app: App, plugin: Plugin, panel: PanelManifest, *, owner: bool,
) -> tuple[PanelData | None, str | None]:
    """The panel's data, or a message for the owner saying why there is none. `owner`: the owner signed in to the
    dashboard asked for it; a plugin with a saved secret runs for no one else."""
    try:
        secrets = await plugin_secrets.options(app, plugin, owner=owner)
    except plugin_secrets.Refused:
        return None, plugin_secrets.OWNER_ONLY_PANEL
    try:
        if not await asyncio.to_thread(app.plugin_runner.self_test):
            if app.owner_id is not None:
                await _note_failure(app, app.owner_id, f"the {panel.id} panel of plugin {plugin.manifest.name}", RuntimeError("sandbox unavailable"))
            return None, "Plugins are unavailable: the sandbox check failed."
        with app.plugin_runner.active(plugin.manifest.name):
            folder = await app.plugins.approved_folder(plugin)
            if folder is None:
                return None, "This plugin is no longer approved."
            result = await asyncio.to_thread(
                app.plugin_runner.run_request, folder, {"panel": panel.id}, plugin.manifest, approved_hash=plugin.hash,
                **secrets,
            )
    except PluginBusy:
        return None, "Plugins are busy. Refresh in a moment."
    except PluginError as error:
        if app.owner_id is not None:
            await _note_failure(app, app.owner_id, f"the {panel.id} panel of plugin {plugin.manifest.name}", error)
        return None, _plain(f"The panel failed: {error}{_hint(error)}")
    except (OSError, ValueError, RuntimeError) as error:
        if app.owner_id is not None:
            await _note_failure(app, app.owner_id, f"the {panel.id} panel of plugin {plugin.manifest.name}", error)
        return None, "The panel could not run."
    try:
        return validate_panel(result), None
    except ValueError as error:
        if app.owner_id is not None:
            await _note_failure(app, app.owner_id, f"the {panel.id} panel of plugin {plugin.manifest.name}", error)
        return None, _plain(f"The plugin returned data Dom cannot show. {error}")
