"""What only the owner sees: the "/" command menu, the /status overview with its wake/sleep/leave buttons and /chats."""

from __future__ import annotations

import asyncio
import os
import hmac
import json
import logging
import secrets
import sqlite3
import subprocess
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputRichMessage,
    Message,
)

from dom import lifecycle, memory_export, memory_import, proposals, reflection, release, secret_guard, skills, traits
from dom import window as chat_window
from dom.memory.service import export_extra
from dom.reminders import needs_review
from dom.side_threads import telegram_thread
from dom.studio.profile import unserved_note
from dom.t3 import update as t3_update
from dom._version import VERSION
from dom.deletion import (
    STALE_MESSAGE,
    hash_matches,
    prune_deletions,
    stage_deletion,
    stamp_matches,
    stamp_token,
)
from dom.desktop import files as desktop_files, guest_files
from dom.desktop.receipts import STATUS_LABELS, describe_task, shown_status
from dom.desktop.worker import ACTIVE as DESKTOP_ACTIVE
from dom.plugins import surfaces
from dom.plugins.manifest import NETWORK_NOTICE, validate_name as validate_plugin_name
from dom.telegram import cards
from dom.telegram.cards import CLOSE_BUTTON
from dom.notice import first_sentence, send_notice, sentences
from dom.telegram.executor import (
    pause_command_reply_recording,
    record_command_reply_if_active,
    retry_telegram,
    send_text,
)
from dom.traits import AUTO, GLOBAL_PRESET_KEY, ensure_pick, load_preset, vibe

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger("dom.owner")

# Telegram shortcuts. Commands outside the menu remain available by name and in /help.
OWNER_COMMANDS = [
    BotCommand(command="status", description="Where Dom is and what he's doing"),
    BotCommand(command="wake", description="Wake Dom up"),
    BotCommand(command="sleep", description="Send Dom to sleep"),
    BotCommand(command="chats", description="Every group and DM Dom knows about"),
    BotCommand(command="reminders", description="List, cancel and delete reminders"),
    BotCommand(command="proposals", description="Review pending or delete settled proposals"),
    BotCommand(command="help", description="See all commands by topic"),
]

HELP_GROUPS = {
    "Everyday": OWNER_COMMANDS,
    "Chats": [
        BotCommand(command="pending", description="Chats waiting for your approval"),
        BotCommand(command="fresh", description="Start this chat's window from now (/fresh undo to put it back)"),
        BotCommand(command="side", description="Reply to a message with /side to start a side thread from it"),
        BotCommand(command="relay", description="Send a group your own words: /relay <chat> <text> (needs the setting)"),
    ],
    "Personality and replies": [
        BotCommand(command="preset", description="Change Dom's persona in a chat"),
        BotCommand(command="assistant", description="Assistant mode: /assistant on, off or status"),
        BotCommand(command="modelchoice", description="Offer a model choice for the next chat reply"),
        BotCommand(command="stickers", description="Add or remove a sticker set"),
    ],
    "Tasks and tools": [
        BotCommand(command="tasks", description="List, cancel and delete desktop tasks"),
        BotCommand(command="ownwork", description="List, cancel and delete self-directed tasks"),
        BotCommand(command="t3", description="View T3 sign-in, machines and audit history"),
        BotCommand(command="studio", description="Check media generation status"),
        BotCommand(command="skills", description="List, retire, restore and delete skills"),
        BotCommand(command="plugins", description="List, disable and delete plugins"),
    ],
    "Memory": [
        BotCommand(command="import", description="Bring memories from another assistant"),
        BotCommand(command="export", description="Get a zip of everything Dom remembers"),
    ],
    "Setup and updates": [
        BotCommand(command="setup", description="What is set up and what isn't"),
        BotCommand(command="update", description="Check for and install a new release"),
    ],
}

PROPOSALS_PER_PAGE = 10
BULK_KINDS = ("memory_fact", "skill", "lan_address")  # what "Approve all" applies; the rest keep their own button
# The revision of each proposal on the latest /proposals lists, under the token their "Approve all on this page" button
# carries: 10 revisions do not fit in Telegram's 64-byte callback data, and each proposal is checked against its own.
PAGES_KEY = "proposal-pages"
PAGES_KEPT = 20
MAX_MESSAGE = 4096  # Telegram's limit for a message's text
MAX_BUTTONS = 100  # Telegram's limit for one keyboard
MAX_MEMBER_LOOKUPS = 30  # get_chat_member_count calls per /chats, 0.2 s apart
_STATUS_ORDER = (("approved", "Approved"), ("pending_approval", "Pending"), ("ignored", "Ignored"), ("left", "Left"))
_CHATS_HEAD = "| Chat | Type | Members |\n|---|---|---|"
_ICONS = {"asleep": "🌙", "online": "☀️", "offline": "💤"}


@dataclass(frozen=True)
class View:
    """One owner message: rich-message markdown, the plain text sent instead if rich messages are refused, and its keyboard."""

    markdown: str
    plain: str
    markup: InlineKeyboardMarkup


def _cell(text: str) -> str:
    """A title or value safe inside a markdown table cell: nothing in it may be read as table or emphasis syntax."""
    for char in "\\|*_`":
        text = text.replace(char, "\\" + char)
    return text


def _row(cells: list[str]) -> str:
    return "| " + " | ".join(cells) + " |"


def _table(header: list[str], rows: list[list[str]]) -> list[str]:
    return [_row(header), "|" + "---|" * len(header), *map(_row, rows)]


async def send_view(bot, chat_id: int, view: View, *, sleep=None):
    """Send `view` as a rich message; if Telegram refuses rich messages, send its plain text with the same keyboard.
    Returns the sent message."""
    kw = {"sleep": sleep} if sleep is not None else {}
    try:
        return await retry_telegram(
            lambda: bot.send_rich_message(
                chat_id=chat_id, rich_message=InputRichMessage(markdown=view.markdown), reply_markup=view.markup,
            ),
            **kw,
        )
    except TelegramBadRequest as error:
        log.warning("rich message refused, sending plain text instead: %s", error)
        return await send_text(bot, chat_id, view.plain, reply_markup=view.markup, literal=True, **kw)


async def show_view(app: App, chat_id: int, view: View) -> None:
    """Send an owner card and set it to expire."""
    async with pause_command_reply_recording():
        sent = await send_view(app.bot, chat_id, view, sleep=app.sleep)
    await cards.track(app, chat_id, sent)
    await record_command_reply_if_active(app.bot, chat_id, view.plain)


async def delete_message(bot, chat_id: int, message_id: int, *, sleep=None) -> None:
    """Remove an old owner message. Rich messages cannot be edited in place, so a change means delete and send anew."""
    kw = {"sleep": sleep} if sleep is not None else {}
    try:
        await retry_telegram(lambda: bot.delete_message(chat_id, message_id), **kw)
    except TelegramBadRequest:  # already deleted by the owner
        log.info("the message was already gone")


def _is_group(chat: dict) -> bool:
    return str(chat["chat_id"]).startswith("-")


def _short(title: str, limit: int = 20) -> str:
    return title if len(title) <= limit else title[: limit - 1] + "…"


async def publish_menu(bot, owner_id: int, extra: list[BotCommand] | None = None) -> bool:
    """Show the owner the command menu (core, then approved plugin commands) and everyone else none.

    A failure is logged, never raised. Returns True when set_my_commands succeeded.
    """
    commands = OWNER_COMMANDS + (extra or [])[:surfaces.MAX_MENU - len(OWNER_COMMANDS)]
    ok = True
    try:
        await bot.set_my_commands(commands, scope=BotCommandScopeChat(chat_id=owner_id))
    except Exception:
        ok = False
        log.exception("could not set the owner's command menu")
    try:
        await bot.delete_my_commands(scope=BotCommandScopeDefault())
    except Exception:
        log.exception("could not clear the default command menu")
    return ok


# Commands that work only in Telegram: /side is sent as a reply to a Telegram message. (/import works on Talk too,
# with the export attached as a file.)
TELEGRAM_ONLY = frozenset({"side"})


async def help_text(app: App, *, talk: bool = False) -> str:
    """List every command for this surface. Only the Telegram menu is capped. send_text splits long replies."""
    sections = ["Your commands:"]
    groups = {**HELP_GROUPS, "Plugin commands": await surfaces.menu_commands(app)}
    for title, commands in groups.items():
        lines = [
            f"/{c.command} - {c.description}" for c in commands
            if not (talk and c.command in TELEGRAM_ONLY)
        ]
        if lines:
            sections.append("\n".join([title, *lines]))
    return "\n\n".join(sections)


async def refresh_menu(app: App) -> bool:
    if app.owner_id is None:
        app.menu_dirty = False
        return True
    try:
        extra = await surfaces.menu_commands(app)
        ok = await publish_menu(app.bot, app.owner_id, extra)
    except Exception:
        log.exception("could not refresh the owner's command menu")
        ok = False
    app.menu_dirty = not ok
    return ok


def display_title(chat: dict, owner_id: int | None) -> str:
    chat_id = str(chat["chat_id"])
    if chat_id == str(owner_id):
        return "your DM"
    name = " ".join((chat["title"] or "").split())
    if chat_id.startswith("-"):
        return (name or chat_id)[:60]
    return f"DM with {(name or ' '.join((chat.get('peer_name') or '').split()) or chat_id)[:50]}"


def toast_title(chat: dict, owner_id: int | None) -> str:
    """display_title inside an answer the owner reads, such as a dashboard toast: a chat with no name reads as a
    neutral label, never as its raw id."""
    title, chat_id = display_title(chat, owner_id), str(chat["chat_id"])
    if title == chat_id[:60]:
        return "a group with no name"
    return "a friend's DM" if title == f"DM with {chat_id[:50]}" else title


def _one_line(parts: list[str], limit: int = 400) -> str:
    text = ", ".join(parts)
    return text if len(text) <= limit else text[: limit - 1] + "…"


async def record_event(app: App, text: str) -> None:
    """Note an owner action without interrupting its response if the event cannot be stored."""
    try:
        await app.store.record_owner_event(text)
    except Exception:
        log.exception("could not record an owner event")


@dataclass(frozen=True)
class PresenceChange:
    message: str
    spend_paused: bool = False


async def override_chat(
    app: App, chat_id: int, command: str, who: str, *, before_catch_up: Callable[[], Awaitable[None]] | None = None,
) -> PresenceChange | None:
    resolved = int(await app.store.resolve_chat_id(chat_id))
    chat = next((c for c in await app.store.list_approved_chats() if c["chat_id"] == str(resolved)), None)
    if chat is None or not await app.dispatch.override(resolved, command, before_catch_up=before_catch_up):
        return None
    title, shown = display_title(chat, app.owner_id), toast_title(chat, app.owner_id)
    if command == "/wake":
        await record_event(app, f"{who} woke Dom in {title}")
        if await app.dispatch.spend_paused(resolved):
            return PresenceChange(f"Dom is up in {shown}, but friends' chats are paused by a spend cap", True)
        return PresenceChange(f"Dom is up in {shown}")
    await record_event(app, f"{who} sent Dom to sleep in {title}")
    return PresenceChange(f"Dom is asleep in {shown}")


LEAVABLE = ("approved", "pending_approval", "ignored")


async def leavable_chat(app: App, chat_id: int) -> dict | None:
    resolved = int(await app.store.resolve_chat_id(chat_id))
    if resolved >= 0:
        return None
    return next((
        c for c in await app.store.list_chats()
        if c["chat_id"] == str(resolved) and c["authorization_status"] in LEAVABLE
    ), None)


async def leave_chat(app: App, chat_id: int, who: str) -> tuple[str, bool]:
    resolved = int(await app.store.resolve_chat_id(chat_id))
    async with app.dispatch._dispatch_slot(resolved, wait_media=False):
        chat = await leavable_chat(app, resolved)
        if chat is None:
            return "unknown chat", False
        title, shown = display_title(chat, app.owner_id), toast_title(chat, app.owner_id)
        try:
            await retry_telegram(lambda: app.bot.leave_chat(resolved), sleep=app.sleep)
            result = f"Dom left {title}"
        except (TelegramBadRequest, TelegramForbiddenError):
            result = f"Dom wasn't in {title} anymore"
        except Exception as error:
            log.exception("could not leave chat %s", resolved)
            await record_event(app, f"{who} tapped Leave on {title}: Dom couldn't leave")
            message = (getattr(error, "message", "") or str(error) or type(error).__name__)[:100]
            return f"Couldn't leave: {message}", False
        await app.store.set_chat_auth_status(resolved, "left")
        await record_event(app, f"{who} tapped Leave on {title}: {result}")
        return result.replace(title, shown), True


async def approved_chat(app: App, chat_id: int | str) -> dict | None:
    resolved = await app.store.resolve_chat_id(chat_id)
    return next((c for c in await app.store.list_chats("approved") if c["chat_id"] == resolved), None)


FRESH_EVENT = (
    "This chat was started fresh: the messages before this note are no longer in your window, so don't assume you "
    "remember them. Nothing was deleted, and you can still find them by searching."
)
FRESH_UNDONE_EVENT = "The fresh start was undone: the earlier messages are back in your window."


async def fresh_start(app: App, chat_id: int, who: str, *, undo: bool = False) -> str | None:
    """Start an approved chat's window from now, or undo the last fresh start. Messages are never deleted. Dom is told
    in that chat; the owner's own record notes who did it. None when the chat is unknown."""
    chat = await approved_chat(app, chat_id)
    if chat is None:
        return None
    resolved = int(chat["chat_id"])
    title, shown = display_title(chat, app.owner_id), toast_title(chat, app.owner_id)
    store = app.store
    if undo:
        if not await chat_window.undo_fresh(store, resolved):
            return f"Nothing to undo in {shown}."
        await store.record_chat_event(resolved, FRESH_UNDONE_EVENT)
        await record_event(app, f"{who} undid the fresh start in {title}")
        return f"Put the earlier messages back in {shown}."
    created_at = datetime.now(timezone.utc).isoformat()
    await record_event(app, f"{who} started {title} fresh")  # before the floor, so only Dom's own note is left in view
    first_id = await store.record_chat_event(resolved, FRESH_EVENT)
    await chat_window.start_fresh(store, resolved, first_id, created_at)
    async with pause_command_reply_recording():
        app.dispatch.request_memory_pass(resolved)  # what was never read into notes is read before it leaves the prompt
    return f"Started {shown} fresh. Nothing was deleted; /fresh undo puts it back."


async def set_preset(app: App, chat: dict, name: str) -> str | None:
    preset = load_preset(app.home, name) if name else None
    if (name and preset is None) or not await app.store.set_chat_preset(chat["chat_id"], name):
        return None
    label = preset.title if preset else "None"
    await record_event(app, f"Preset for {display_title(chat, app.owner_id)}: {label}")
    return f"Preset for {toast_title(chat, app.owner_id)}: {label}"


async def set_traits(app: App, chat: dict, raw: dict[str, object]) -> str | None:
    """Save per-chat slider overrides the same way set_preset saves a preset: validated, then logged as an event."""
    cleaned = traits.validate_overrides(raw)
    if cleaned is None:
        return None
    _, existing = await app.store.get_chat_personality(chat["chat_id"])
    if not await app.store.set_chat_traits(chat["chat_id"], traits.normalise(traits.decode(existing)) | cleaned):
        return None
    summary = ", ".join(f"{name} {round(value * 100)}%" for name, value in cleaned.items())
    await record_event(app, f"Traits for {display_title(chat, app.owner_id)}: {summary}")
    return f"Traits for {toast_title(chat, app.owner_id)}: {summary}"


async def reset_traits(app: App, chat: dict) -> str | None:
    if not await app.store.set_chat_traits(chat["chat_id"], {}):
        return None
    await record_event(app, f"Traits for {display_title(chat, app.owner_id)}: reset to default")
    return f"Traits for {toast_title(chat, app.owner_id)}: reset to default"


PENDING_DECISIONS = {"approve": "approved", "ignore": "ignored"}


async def decide_pending_chat(app: App, chat_id: int, decision: str, who: str) -> tuple[dict | None, str]:
    """Approve or ignore a pending group or stranger DM and record an owner event."""
    status = PENDING_DECISIONS.get(decision)
    if status is None or app.owner_id is None:
        raise ValueError("Choose approve or ignore.")
    resolved = await app.store.resolve_chat_id(chat_id)
    # Under the chat's ingest lock, so a message arriving mid-approval is either held (and picked up below) or waits
    # and arrives as a normal message, never both: its attachment is downloaded once.
    async with app.ingest_locks[int(resolved)]:
        chat = await app.store.resolve_pending_chat(resolved, status)
        if chat is None:
            return None, "already handled"
        if status == "approved":
            try:
                await app.dispatch.media_held_for_approval(int(chat["chat_id"]), chat["title"] or "")
            except Exception:  # the approval is saved; a held attachment is caught up later instead
                log.exception("Could not pick up the attachments held for approval in chat %s", resolved)
    label = "Approved" if decision == "approve" else "Ignored"
    await record_event(app, f"{who} {label.lower()} {display_title(chat, app.owner_id)}")
    return chat, label


async def set_global_preset(app: App, name: str, who: str) -> str | None:
    """Lock one preset everywhere, clear it, or hand the choice to Dom with `auto` (he needs a preset to pick from)."""
    preset = load_preset(app.home, name) if name and name != AUTO else None
    if name and name != AUTO and preset is None:
        return None
    if name == AUTO:
        now = app.dispatch.now()
        today = now.astimezone(ZoneInfo(app.config.timezone)).date()
        if not await ensure_pick(app.home, app.store, reflection.mood(app.home, today), now):
            return None
    await app.store.kv_set(GLOBAL_PRESET_KEY, name)
    label = "Auto (Dom picks)" if name == AUTO else preset.title if preset else "None"
    message = f"{who} set Dom's preset everywhere to {label}"
    await record_event(app, message)
    return message


async def chats_summary(app: App) -> str:
    """What /chats listed, in one line: the groups with their titles, then each DM, the owner's last."""
    known = [c for c in await app.store.list_chats() if c["authorization_status"] in ("approved", "pending_approval")]
    groups = [display_title(c, app.owner_id) for c in known if _is_group(c)]
    dms = [c for c in known if not _is_group(c)]
    dms.sort(key=lambda c: c["chat_id"] == str(app.owner_id))
    parts = [f"{len(groups)} group{'s' if len(groups) != 1 else ''} ({', '.join(groups)})"] if groups else []
    return _one_line(parts + [display_title(c, app.owner_id) for c in dms]) or "no chats"


async def pending_summary(app: App) -> str:
    pending = await app.store.list_pending_chats()
    if not pending:
        return "nothing waiting"
    return f"{len(pending)} waiting ({_one_line([display_title(c, app.owner_id) for c in pending])})"


def _container_tag(task: dict) -> str:
    """Name a task's container unless it is the default one."""
    return "" if task.get("container", "default") == "default" else f" on {task['container']}"


async def _send(app: App, text: str, **kw) -> None:
    sent = await send_text(app.bot, app.owner_id, text, sleep=app.sleep, **kw)
    if cards.is_card(kw.get("reply_markup")):
        await cards.track(app, app.owner_id, sent)


class _StaleSkill(Exception):
    pass


def _task_status(row: dict) -> str:
    """A task's state in a list: never "Done" for one that said it only got part of the way, or nowhere."""
    status = shown_status(row)
    return STATUS_LABELS.get(status, status.replace("_", " ").capitalize())


async def show_tasks(app: App) -> None:
    if app.owner_id is None:
        return
    rows = await app.store.desktop_tasks(app.owner_id)
    lines = [
        f"{number}. {_short(' '.join(row['brief'].split()), 120)}\n    {_task_status(row)}{_container_tag(row)}"
        for number, row in enumerate(rows, 1)
    ]
    for index, row in enumerate(rows):
        if changes := describe_task(row, app.config).get("revisions"):
            item = changes[-1]
            when = datetime.fromisoformat(item.get("applied_at", item["at"])).astimezone(app.dispatch.presence.tz)
            lines[index] += (f"\n    Revision {item['number']} · attempt {item['attempt']} · {when:%d %b %H:%M}"
                             f" · {item['state']} — {_short(' '.join(item['delta'].split()), 100)}")
    buttons = [
        [InlineKeyboardButton(text=f"Cancel {number}", callback_data=f"desktop:cancel:{row['public_id']}")]
        if row["status"] in DESKTOP_ACTIVE else
        [InlineKeyboardButton(
            text=f"Delete {number}", callback_data=f"desktop:del:{row['public_id']}:{stamp_token(row['created_at'])}",
        )]
        for number, row in enumerate(rows, 1)
    ]
    if buttons:
        buttons.append([CLOSE_BUTTON])
    await _send(
        app, "\n\n".join(lines) or "No desktop tasks yet.", literal=True,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None,
    )


async def offer_task_cancel(app: App, rows: list[dict], *, thread_id: int | None = None) -> None:
    """The Cancel buttons of /tasks and /ownwork for these active tasks, when the owner's words didn't plainly name one
    (dom.desktop.cancel_intent). Each button names one task, and does nothing once that task has ended."""
    lines, buttons = ["Nothing has been cancelled. Tap one if you want it cancelled."], []
    for number, row in enumerate(rows, 1):
        task, kind = describe_task(row, app.config), "own" if row["public_id"].startswith("s") else "desktop"
        lines.append(f"{number}. {task['title']}\n    {_task_status(row)}{_container_tag(row)}")
        buttons.append([InlineKeyboardButton(text=f"Cancel {number}", callback_data=f"{kind}:cancel:{row['public_id']}")])
    await _send(
        app, "\n\n".join(lines), literal=True, reply_markup=InlineKeyboardMarkup(inline_keyboard=[*buttons, [CLOSE_BUTTON]]),
        message_thread_id=telegram_thread(thread_id),
    )


async def assistant_command(app: App, args: list[str]) -> str:
    """`/assistant on|off|status`: the reply. The switch is saved to config.toml and applies at once."""
    from fastapi import HTTPException

    from dom.web.assistant_settings import set_enabled

    word = args[0].lower() if len(args) == 1 else "status"
    if word in ("on", "off"):
        try:
            await set_enabled(app, word == "on")
        except HTTPException:
            return "I couldn't save that: check config.toml and its permissions."
        await record_event(app, f"Assistant mode turned {word} with /assistant")
        if word == "off":
            return "Assistant mode is off. I'm back to being just your friend."
        return "Assistant mode is on. I'll keep your day in view, here in our DM only."
    if word != "status":
        return "Use /assistant on, /assistant off or /assistant status."
    view = await app.assistant.view()
    lines = [f"Assistant mode is {'on' if view['enabled'] else 'off'}."]
    for message in view["messages"]:
        name = "Morning plan" if message["id"] == "morning" else "Evening wrap-up"
        last = message["last"]
        lines.append(
            f"{name}: {'at ' + message['time'] if message['time'] else 'off'}"
            + (f" · last {last['day']}: {last['label'].lower()}" if last else "")
        )
    return "\n".join(lines)


async def show_own_work(app: App) -> None:
    if app.owner_id is None:
        return
    rows = await app.store.self_tasks(limit=20)
    if not rows:
        await _send(app, "No self-directed tasks yet.")
        return
    for start in range(0, len(rows), 10):
        lines, buttons = [], []
        for number, row in enumerate(rows[start:start + 10], start + 1):
            goal = _short(" ".join(row["goal"].split()), 120)
            lines.append(f"{number}. {goal}\n    {_task_status(row)}")
            if row["status"] in ("planned", "running"):
                buttons.append([InlineKeyboardButton(text=f"Cancel {number}", callback_data=f"own:cancel:{row['public_id']}")])
            else:
                buttons.append([InlineKeyboardButton(
                    text=f"Delete {number}",
                    callback_data=f"own:del:{row['public_id']}:{stamp_token(row['announced_at'])}",
                )])
        if buttons:
            buttons.append([CLOSE_BUTTON])
        await _send(
            app, "\n\n".join(lines), literal=True,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None,
        )


async def delete_desktop_task(app: App, task_id: int, expected_created_at: str) -> tuple[bool, str]:
    """Archive and delete one finished desktop task and any bound inbox files."""
    if app.owner_id is None:
        return False, "There is no owner."
    if not expected_created_at:
        return False, STALE_MESSAGE
    row = await app.store.get_desktop_task(app.owner_id, task_id)
    if row is None:
        return False, "Desktop task not found."
    ref = row["public_id"]
    if row["status"] in DESKTOP_ACTIVE:
        return False, f"Cannot delete desktop task #{ref} while it is {row['status'].replace('_', ' ')}."
    if not stamp_matches(row["created_at"], expected_created_at):
        return False, STALE_MESSAGE
    try:
        inbox_dir = desktop_files._inbox(app.home.root) / f"task-{task_id}"
        if inbox_dir.is_symlink():
            raise ValueError("Task inbox path cannot be a symlink.")
    except ValueError as error:
        return False, str(error)
    event_at = datetime.now(timezone.utc).isoformat()
    event_text = f"Deleted desktop task #{ref}"
    archive = None
    try:
        archive = await asyncio.to_thread(
            stage_deletion,
            app.home.root,
            "desktop_task",
            task_id,
            event_text=event_text,
            event_at=event_at,
            rows={"desktop_task": row},
            sources=[inbox_dir] if inbox_dir.exists() else [],
        )
        await asyncio.to_thread(archive.move_in)
    except (OSError, ValueError) as error:
        if archive is not None:
            await asyncio.to_thread(archive.rollback)
        log.warning("could not archive desktop task %s: %s", task_id, type(error).__name__)
        return False, "Could not archive desktop task before deleting."
    # The screenshots a guest task sent are not archived with the task: they would outlive the guest retention under
    # backups/. They are set aside inside the guest store instead, and expire there. The lock makes a task that is still
    # saving its pictures finish first, so none are written after the row is gone.
    async with app.guest_desktop.artifacts_lock:
        try:
            result = await app.store.delete_desktop_task(
                app.owner_id, task_id, expected_created_at, event_text, event_at,
            )
        except sqlite3.Error as error:
            log.warning("could not delete desktop task %s: %s", task_id, type(error).__name__)
            await asyncio.to_thread(archive.rollback)
            return False, "Could not delete desktop task."
        if result == "deleted" and row.get("artifact_token"):
            await asyncio.to_thread(guest_files.retire, app.home.root, row["artifact_token"])
    if result != "deleted":
        await asyncio.to_thread(archive.rollback)
        if result == "stale":
            return False, STALE_MESSAGE
        if result == "active":
            return False, f"Cannot delete desktop task #{ref} while it is active."
        return False, f"Desktop task #{ref} not found."
    await asyncio.to_thread(archive.commit)
    await asyncio.to_thread(prune_deletions, app.home.root)
    return True, f"Deleted desktop task #{ref}."


async def skill_callback(app: App, action: str, name: str, digest: str = "") -> str:
    """Build a Telegram callback_data <= 64 bytes for a skill action, using a KV token for long names."""
    direct = f"skill:{action}:{name}:{digest[:12]}" if digest else f"skill:{action}:{name}"
    if len(direct.encode("utf-8")) <= 64:
        return direct
    token = secrets.token_hex(6)
    await app.store.kv_set(f"skill-cb:{token}", json.dumps({"name": name, "hash": digest}))
    return f"skill:{action}:~{token}"


async def resolve_skill_callback(app: App, payload: str) -> tuple[str, str] | None:
    """Resolve `name[:hash]` or `~token` from a skill callback into `(name, expected_hash)`."""
    if payload.startswith("~"):
        raw = await app.store.kv_get(f"skill-cb:{payload[1:]}")
        if not raw:
            return None
        try:
            data = json.loads(raw)
            name, digest = data.get("name"), data.get("hash", "")
            return (name, digest) if isinstance(name, str) and isinstance(digest, str) else None
        except (ValueError, AttributeError):
            return None
    name, _, digest = payload.partition(":")
    return (name, digest) if name else None


async def show_skills(app: App) -> None:
    if app.owner_id is None:
        return
    rows = await asyncio.to_thread(skills.skills_inventory, app.home)
    if not rows:
        await _send(app, "No skills yet.")
        return
    for start in range(0, len(rows), 10):
        lines, buttons = [], []
        for row in rows[start:start + 10]:
            name = str(row["name"])
            digest = str(row["hash"])
            retired = bool(row["retired"])
            status = "retired" if retired else "active"
            desc = _short(str(row["description"]), 120)
            lines.append(f"{name} · {status} · {desc}")
            toggle = (
                InlineKeyboardButton(text=f"Restore {name}", callback_data=await skill_callback(app, "restore", name))
                if retired else
                InlineKeyboardButton(text=f"Retire {name}", callback_data=await skill_callback(app, "retire", name))
            )
            delete_btn = InlineKeyboardButton(
                text=f"Delete {name}", callback_data=await skill_callback(app, "del", name, digest),
            )
            buttons.append([toggle, delete_btn])
        buttons.append([CLOSE_BUTTON])
        await _send(
            app, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )


async def retire_skill(app: App, name: str) -> tuple[bool, str]:
    """Retire an approved skill: keep files on disk, stop Dom from listing or using it."""
    try:
        changed = await asyncio.to_thread(skills.retire_skill, app.home, name)
    except FileNotFoundError:
        return False, f"Skill {name} not found."
    except ValueError as error:
        return False, str(error)
    if not changed:
        return False, f"Skill {name} is already retired."
    await record_event(app, f"Retired skill {name}")
    return True, f"Retired skill {name}."


async def restore_skill(app: App, name: str) -> tuple[bool, str]:
    """Restore a retired skill so Dom can list and use it again."""
    try:
        changed = await asyncio.to_thread(skills.restore_skill, app.home, name)
    except FileNotFoundError:
        return False, f"Skill {name} not found."
    except ValueError as error:
        return False, str(error)
    if not changed:
        return False, f"Skill {name} is already active."
    await record_event(app, f"Restored skill {name}")
    return True, f"Restored skill {name}."


async def delete_skill(app: App, name: str, expected_hash: str) -> tuple[bool, str]:
    """Archive and remove a skill's files under SKILL_LOCK, verifying its content hash."""
    skills._validate_name(name)
    if not expected_hash:
        return False, STALE_MESSAGE
    public = app.home.scoped(allow_private=False)

    def inspect() -> tuple[object, str]:
        with skills.SKILL_LOCK:
            folder = public._regular_path(f"skills/{name}")
            if not folder.exists() or not folder.is_dir():
                raise FileNotFoundError(f"Skill {name} not found.")
            live = skills.skill_hash(public, name)
            if not hash_matches(live, expected_hash):
                raise _StaleSkill
            return folder, live

    try:
        folder, live_hash = await asyncio.to_thread(inspect)
    except FileNotFoundError:
        return False, f"Skill {name} not found."
    except _StaleSkill:
        return False, STALE_MESSAGE
    except ValueError as error:
        return False, str(error)

    event_at = datetime.now(timezone.utc).isoformat()
    event_text = f"Deleted skill {name}"
    try:
        archive = await asyncio.to_thread(
            stage_deletion,
            app.home.root,
            "skill",
            name,
            event_text=event_text,
            event_at=event_at,
            rows={"skill": {"name": name, "hash": live_hash}},
            sources=[folder],
        )
    except (OSError, ValueError) as error:
        log.warning("could not archive skill %s: %s", name, type(error).__name__)
        return False, "Could not archive skill before deleting."

    def prepare() -> None:
        # Runs inside store._tx() (lock order: store._lock -> SKILL_LOCK, matching decide_proposal).
        with skills.SKILL_LOCK:
            current_folder = public._regular_path(f"skills/{name}")
            if not current_folder.exists() or not current_folder.is_dir():
                raise FileNotFoundError(f"Skill {name} not found.")
            live = skills.skill_hash(public, name)
            if not hash_matches(live, expected_hash):
                raise _StaleSkill
            archive.move_in()

    def rollback_files() -> None:
        with skills.SKILL_LOCK:
            archive.rollback()

    try:
        await app.store.commit_skill_delete(event_text, event_at, prepare, rollback_files)
    except _StaleSkill:
        await asyncio.to_thread(rollback_files)
        return False, STALE_MESSAGE
    except FileNotFoundError:
        await asyncio.to_thread(rollback_files)
        return False, f"Skill {name} not found."
    except (OSError, ValueError, sqlite3.Error) as error:
        log.warning("could not delete skill %s: %s", name, type(error).__name__)
        await asyncio.to_thread(rollback_files)
        return False, "Could not delete skill."
    await asyncio.to_thread(archive.commit)
    await asyncio.to_thread(prune_deletions, app.home.root)
    return True, f"Deleted skill {name}."


async def send_delete_confirm(app: App, prompt: str, yes_data: str, no_data: str) -> None:
    """Send a two-button delete confirmation prompt in the owner's DM."""
    if app.owner_id is None:
        return
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Yes, delete", callback_data=yes_data),
        InlineKeyboardButton(text="Cancel", callback_data=no_data),
    ]])
    await _send(app, prompt, literal=True, reply_markup=markup)


async def render_status(app: App) -> View:
    """One table row and one Wake/Sleep(/Leave, for groups) button row per approved chat, the owner's DM first,
    then by recent activity."""
    chats = await app.store.list_approved_chats()
    states = app.dispatch.peek_presence(chats)
    tz = ZoneInfo(app.config.timezone)
    pending = len(await app.store.list_pending_chats())
    models = app.config.models
    footer = "Pending approval: {} · Chat model: {} · Triage model: {}".format(
        pending, *(models[name].model if name in models else "n/a" for name in ("chat", "triage"))
    )

    count, spent = await app.dispatch.usage.today(tz)
    model = getattr(app.client, "last_model", None)
    fallback_at = getattr(app.client, "last_fallback_at", None)
    fallback = ""
    if fallback_at is not None and fallback_at.astimezone(tz).date() == app.dispatch.now().astimezone(tz).date():
        fallback = f" (fallback at {fallback_at.astimezone(tz):%H:%M})"
    guess = "≈" if await app.dispatch.usage.today_estimated(tz) else ""  # some of it counts at the dearest rate
    footer += f"\nToday: {count} calls · {guess}${spent:.2f}\nLast reply: {model or '—'}{fallback}"
    if budget := await app.dispatch.provider_budget_status():
        footer += f"\n{budget}"
    if note := await unserved_note(app):
        footer += f"\nStudio: {note}"
    current = await app.store.desktop_tasks(app.owner_id, active=True) if app.owner_id is not None else []
    for task in current:
        footer += f"\nDesktop task #{task['public_id']}{_container_tag(task)} · {task['status'].replace('_', ' ')} · {task['steps']} steps"
    if app.config.active_context.mode != "off":
        # What other chats know, from view_for (PAC §9.2).
        try:
            lines = await app.active_context.notes.summary_lines(would=app.config.active_context.mode != "on", pending=False)
        except Exception:
            log.exception("could not read what other chats know")
            lines = []
        footer += "\nOther chats know: " + ("; ".join(lines) if lines else "nothing about you")


    table, plain, buttons, used, button_count = [], [], [], len(footer) * 2 + 160, 0  # room for the footer, heading, table head and "more" line
    max_action_buttons = MAX_BUTTONS - 1  # reserve one slot for Close
    for chat, (state, until) in zip(chats, states):
        unread, _ = await app.store.get_unread(chat["chat_id"])
        title = display_title(chat, app.owner_id)
        when = f" until {until.astimezone(tz):%H:%M}" if until else ""
        line = f"{_ICONS[state]} {title}: {state}{when} · {unread} unread"
        cells = [_cell(title), f"{_ICONS[state]} {state}", f"{until.astimezone(tz):%H:%M}" if until else "—", str(unread)]
        row = [
            InlineKeyboardButton(text=f"☀️ Wake {_short(title)}", callback_data=f"wake:{chat['chat_id']}"),
            InlineKeyboardButton(text="🌙 Sleep", callback_data=f"sleep:{chat['chat_id']}"),
        ]
        if _is_group(chat):
            row.append(InlineKeyboardButton(text="🚪 Leave", callback_data=f"leave:{chat['chat_id']}"))
        cost = max(len(line), len(_row(cells))) + 1
        if used + cost > MAX_MESSAGE or button_count + len(row) > max_action_buttons:
            break
        used += cost
        button_count += len(row)
        table.append(cells)
        plain.append(line)
        buttons.append(row)
    buttons.append([CLOSE_BUTTON])
    more = [f"…and {len(chats) - len(table)} more"] if len(chats) > len(table) else []
    markdown = "\n".join(["**Dom's chats**", "", *_table(["Chat", "State", "Until", "Unread"], table), "", *more, *([""] if more else []), _cell(footer)])
    return View(markdown, "\n".join(["Dom's chats", "", *plain, *more, "", footer]), InlineKeyboardMarkup(inline_keyboard=buttons))


async def render_chats(app: App) -> View:
    """Every chat Dom knows, one table per status. Groups show their member count (the first MAX_MEMBER_LOOKUPS
    of them, "?" when Telegram refuses); approved and pending groups get a Leave button."""
    known = [c for c in await app.store.list_chats() if not c.get("hidden", False)]
    reachable = [c for c in known if c.get("reachable", True)]
    unreachable = [c for c in known if not c.get("reachable", True)]
    by_status = [(label, [c for c in reachable if c["authorization_status"] == status]) for status, label in _STATUS_ORDER]
    if unreachable:
        by_status.append(("Not reachable", unreachable))
    total = sum(len(chats) for _, chats in by_status)

    md, plain, buttons, used, lookups, shown = [], [], [], 160, 0, 0  # room for the heading and the "more" line
    max_action_buttons = MAX_BUTTONS - 1  # reserve one slot for Close
    full = False
    for label, chats in by_status:
        cells_list, lines = [], []
        for chat in chats:
            if full:
                break
            title = display_title(chat, app.owner_id)
            members = None
            if _is_group(chat) and label not in ("Left", "Not reachable") and lookups < MAX_MEMBER_LOOKUPS:
                if lookups:
                    await app.sleep(0.2)
                lookups += 1
                try:
                    members = await app.bot.get_chat_member_count(int(chat["chat_id"]))
                except Exception:
                    log.warning("could not count the members of chat %s", chat["chat_id"])
                    members = "?"
            count = "" if members is None else f" · {members} members" if members != 1 else " · 1 member"
            cells = [_cell(title), "Group" if _is_group(chat) else "DM", "—" if members is None else str(members)]
            line = f"• {title}{count}"
            cost = max(len(line), len(_row(cells))) + 1 + (0 if cells_list else len(label) + len(_CHATS_HEAD) + 8)
            leave = label in ("Approved", "Pending") and _is_group(chat)
            if used + cost > MAX_MESSAGE or len(buttons) + leave > max_action_buttons:
                full = True
                break
            used += cost
            shown += 1
            cells_list.append(cells)
            lines.append(line)
            if leave:
                buttons.append([InlineKeyboardButton(text=f"🚪 Leave {_short(title)}", callback_data=f"leave:{chat['chat_id']}")])
        if cells_list:
            md += ["", f"**{label}**", "", *_table(["Chat", "Type", "Members"], cells_list)]
            plain += ["", label, *lines]
    if total > shown:
        md += ["", f"…and {total - shown} more"]
        plain += ["", f"…and {total - shown} more"]
    if shown:
        buttons.append([CLOSE_BUTTON])
    markup = InlineKeyboardMarkup(inline_keyboard=buttons)
    if not shown:
        return View("Dom doesn't know any chats yet.", "Dom doesn't know any chats yet.", markup)
    return View("\n".join(["**Dom's chats**", *md]), "\n".join(["Dom's chats", *plain]), markup)


async def _preset_buttons(app: App, text: str, choices: list[tuple[str, str]]) -> None:
    page_size = MAX_BUTTONS - 1
    for start in range(0, len(choices), page_size):
        rows = [
            [InlineKeyboardButton(text=label, callback_data=data)]
            for label, data in choices[start:start + page_size]
        ]
        rows.append([CLOSE_BUTTON])
        markup = InlineKeyboardMarkup(inline_keyboard=rows)
        await _send(app, text, reply_markup=markup)


async def show_presets(app: App) -> None:
    shared = await vibe(app.home, app.store, app.dispatch.now())
    label = _short(shared.preset.title, 30) if shared.preset else "None"
    choices = [(f"Everywhere · {'Auto: ' if shared.mode == 'auto' else ''}{label}", "preset:all")]
    for chat in await app.store.list_chats("approved"):
        preset = load_preset(app.home, chat["preset"]) if chat["preset"] else None
        title = display_title(chat, app.owner_id)
        label = _short(preset.title, 30) if preset else "uses Everywhere"
        choices.append((f"{_short(title, 30)} · {label}", f"preset:{chat['chat_id']}"))
    await _preset_buttons(app, "Choose where to set a preset.", choices)


async def choose_preset(app: App, chat: dict | None) -> None:
    """Preset choices for one chat, or for every chat when `chat` is None."""
    prefix = f"presetset:{chat['chat_id'] if chat else 'all'}:"
    choices = []
    for name in app.home.preset_names():
        data = prefix + name
        if len(data.encode("utf-8")) <= 64 and (preset := load_preset(app.home, name)) is not None:
            choices.append((_short(preset.title, 64), data))
    if chat is None:
        choices.append(("Auto (Dom picks daily)", prefix + AUTO))
    choices.append(("None", prefix))
    where = display_title(chat, app.owner_id) if chat else "every chat"
    await _preset_buttons(app, f"Choose a preset for {where}.", choices)


async def show_plugins(app: App) -> None:
    rows = await app.plugins.listing()
    if not rows:
        await _send(app, "No plugins are installed.")
        return
    for start in range(0, len(rows), 20):
        lines, buttons = [], []
        for row in rows[start:start + 20]:
            name = row["name"]
            status = row["status"] + ("" if row["available"] else " · files unavailable")
            lines.append(f"{name} · {status}" + (f" · {NETWORK_NOTICE}" if row["network"] else ""))
            row_buttons = []
            if row["status"] != "disabled":
                row_buttons.append(InlineKeyboardButton(text=f"Disable {name}", callback_data=f"plugin:disable:{name}"))
            row_buttons.append(InlineKeyboardButton(
                text=f"Delete {name}", callback_data=f"plugin:del:{name}:{row['hash'][:16]}",
            ))
            buttons.append(row_buttons)
        if buttons:
            buttons.append([CLOSE_BUTTON])
        await _send(
            app, "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None,
        )


async def disable_plugin(app: App, name: str) -> str:
    row = next((row for row in await app.plugins.listing() if row["name"] == name), None)
    return await app.plugins.decide(name, row["hash"], "disable") if row else "Unknown plugin"


async def delete_plugin(app: App, name: str, expected_hash: str) -> str:
    try:
        validate_plugin_name(name)
    except ValueError:
        return "Unknown plugin"
    result = await app.plugins.delete(name, expected_hash)
    if result == "Deleted":
        await app.proposals.settle_cards()
    return result


async def show_proposals(app: App, page: int = 1) -> None:
    await app.proposals.close_stale()  # never list a card that could only fail
    rows = await app.proposals.pending()
    if not rows:
        await _send(app, "No pending proposals.")
        return
    pages = (len(rows) + PROPOSALS_PER_PAGE - 1) // PROPOSALS_PER_PAGE
    page = min(max(1, page), pages)
    start = (page - 1) * PROPOSALS_PER_PAGE
    shown = rows[start:start + PROPOSALS_PER_PAGE]
    lines = [f"Pending proposals ({page}/{pages})"]
    keyboard = []
    for number, row in enumerate(shown, start + 1):
        text = " ".join(proposals.summary(row, number=number).split())
        preview = text.encode("utf-16-le")[:720].decode("utf-16-le", errors="ignore")
        controls = proposals.buttons(row["public_id"], row["revision"], number=number)
        # A job with no days picked, and a reminder that reads like an instruction, are decided from their own card.
        body = json.loads(row["body_json"])
        card_only = (row["kind"] == "job" and not body.get("days")) or (row["kind"] == "reminder" and needs_review(body))
        if preview != text or row["kind"] == "cross_chat" or card_only:
            if preview != text:
                preview += "…"
            if row["kind"] in ("memory_edit", "cross_chat", "desktop_task", "job") or card_only:  # review the exact draft, brief or full diff
                controls = [button for button in controls if not button.callback_data.startswith("prop:yes:")]
            controls.append(InlineKeyboardButton(text=f"Details {number}", callback_data=f"prop:show:{row['public_id']}"))
        if row["kind"] == "plugin" and (review := proposals.review_button(app, json.loads(row["body_json"]))):
            controls.append(review)
        lines.append(preview)
        keyboard.append(controls)
    keyboard.append([InlineKeyboardButton(text="Approve all on this page", callback_data=f"prop:all:{await _issue_page(app, shown)}")])
    navigation = []
    if page > 1:
        navigation.append(InlineKeyboardButton(text="Previous", callback_data=f"prop:page:{page - 1}"))
    if page < pages:
        navigation.append(InlineKeyboardButton(text="Next", callback_data=f"prop:page:{page + 1}"))
    if navigation:
        keyboard.append(navigation)
    keyboard.append([CLOSE_BUTTON])
    await _send(
        app, "\n\n".join(lines), literal=True, reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard),
        disable_notification=True,
    )


async def _issue_page(app: App, shown: list[dict]) -> str:
    """Keep the revision of each proposal a /proposals list shows, under a token for its Approve all button."""
    token = secrets.token_hex(4)

    def change(values: dict[str, str | None]) -> dict[str, str]:
        try:
            pages = json.loads(values[PAGES_KEY] or "{}")
        except ValueError:
            pages = {}
        pages[token] = {str(row["id"]): row["revision"] for row in shown}
        return {PAGES_KEY: json.dumps(dict(list(pages.items())[-PAGES_KEPT:]))}

    await app.store.kv_update([PAGES_KEY], change)
    return token


async def issued_page(app: App, token: str) -> dict[int, str] | None:
    """The proposals a list's Approve all button was shown with, each with its revision; None for a list too old."""
    try:
        found = json.loads(await app.store.kv_get(PAGES_KEY) or "{}").get(token)
    except ValueError:
        return None
    return {int(key): revision for key, revision in found.items()} if isinstance(found, dict) else None


async def approve_proposal_page(app: App, issued: dict[int, str]) -> str:
    """Approve the memory facts, skills and LAN address changes on one page, each through its own decision path and
    validation, and each only as the version the page showed (`issued`: id to revision): one that changed since is
    skipped and reported. A soul edit changes who Dom is and a plugin runs code, so each keeps its own Approve button."""
    rows = [row for row in await app.proposals.pending() if row["id"] in issued]
    if not rows:
        return "already handled"
    bulk = [row for row in rows if row["kind"] in BULK_KINDS]
    souls = sum(row["kind"] == "soul_edit" for row in rows)
    held = (" 1 soul edit needs its own Approve." if souls == 1 else f" {souls} soul edits need their own Approve.") if souls else ""
    edits = sum(row["kind"] == "memory_edit" for row in rows)
    if edits:
        held += " 1 memory edit needs its own Approve." if edits == 1 else f" {edits} memory edits need their own Approve."
    if any(row["kind"] == "cross_chat" for row in rows):
        held += " Messages to other chats need their own approval."
    if any(row["kind"] == "desktop_task" for row in rows):
        held += " Desktop tasks need their own approval."
    if any(row["kind"] == "plugin" for row in rows):
        held += " Plugins need their own review and approval."
    if any(row["kind"] == "job" for row in rows):
        held += " Scheduled jobs need their own approval."
    if any(row["kind"] == "reminder" for row in rows):
        held += " Imported reminders need their own approval."
    if any(row["kind"] in proposals.ACTIVITY_KINDS for row in rows):
        held += " Activity cards need their own approval."
    known_held = {"soul_edit", "memory_edit", "cross_chat", "desktop_task", "plugin", "job", "reminder", *proposals.ACTIVITY_KINDS}
    if any(row["kind"] not in BULK_KINDS and row["kind"] not in known_held for row in rows):
        held += " Other proposals need their own approval."
    results = [await app.proposals.decide(row["id"], True, revision=issued[row["id"]]) for row in bulk]
    approved = sum(result.approval == "approved" for result in results)
    changed = sum(result.approval == "changed" for result in results)
    errors = [result.message for result in results if result.approval not in ("approved", "handled", "changed")]
    if changed:  # first, so a long list of held kinds never cuts it off
        held = (" 1 changed since this list was shown and was not approved: send /proposals to review it."
                if changed == 1 else
                f" {changed} changed since this list was shown and were not approved: send /proposals to review them.") + held
    if not approved and not errors:
        return held.strip()[:200] or "already handled"
    if errors:
        return f"Approved {approved}. {len(errors)} still pending. {errors[0]}"[:180]
    return f"Approved {approved}.{held}"[:200]


async def show_settled_proposals(app: App) -> None:
    rows = await app.proposals.settled(limit=20)
    if not rows:
        await _send(app, "No settled proposals.")
        return
    for start in range(0, len(rows), 10):
        lines, buttons = [], []
        for number, row in enumerate(rows[start:start + 10], start + 1):
            title = _short(" ".join(row["title"].split()), 120)
            lines.append(f"{number}. {title} · {proposals.settled_outcome(row)}")
            buttons.append([InlineKeyboardButton(
                text=f"Delete {number}",
                callback_data=f"prop:del:{row['public_id']}:{stamp_token(row['created_at'])}",
            )])
        buttons.append([CLOSE_BUTTON])
        await _send(
            app, "\n".join(lines), literal=True, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
            disable_notification=True,
        )


def reminder_time(due: datetime, now: datetime) -> str:
    clock = f"{due.hour % 12 or 12}{due:%p}".lower()
    if due.minute:
        clock = f"{due.hour % 12 or 12}:{due.minute:02d}{due:%p}".lower()
    if due.date() == now.date():
        return f"Today {clock}"
    if due.date() == now.date() + timedelta(days=1):
        return f"Tomorrow {clock}"
    day = f"{due:%a} {due.day} {due:%b}"
    if due.year != now.year:
        day += f" {due.year}"
    return f"{day}, {clock}"


async def show_reminders(app: App, *, include_settled: bool = False) -> None:
    reminders = await app.dispatch.reminders.list_all() if include_settled else await app.dispatch.reminders.active()
    if not reminders:
        await _send(app, "No reminders." if include_settled else "No active reminders.")
        return
    tz = ZoneInfo(app.config.timezone)
    now = app.dispatch.now().astimezone(tz)
    for start in range(0, len(reminders), 10):
        lines, buttons = [], []
        for number, row in enumerate(reminders[start:start + 10], start + 1):
            due = datetime.fromisoformat(row["due_at"]).astimezone(tz)
            details = [reminder_time(due, now)]
            if row["repeat"]:
                details.append(row["repeat"])
            if row["importance"] != "normal":
                details.append(row["importance"])
            if row["status"] != "active":
                details.append(row["status"])
            elif row.get("undeliverable"):
                details.append("undeliverable")
            preview = _short(" ".join(row["text"].split()), 130)
            lines.append(f"{number}. {preview}\n    {' · '.join(details)}")
            actions = []
            if row["status"] == "active":
                actions.append(InlineKeyboardButton(text=f"Cancel {number}", callback_data=f"rem:cancel:{row['public_id']}"))
            actions.append(InlineKeyboardButton(
                text=f"Delete {number}", callback_data=f"rem:del:{row['public_id']}:{stamp_token(row['created_at'])}",
            ))
            buttons.append(actions)
        buttons.append([CLOSE_BUTTON])
        await _send(
            app, "\n\n".join(lines), literal=True, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )


async def edit_stickers(app: App, args: list[str]) -> None:
    if len(args) != 2 or args[0] not in ("add", "remove"):
        await _send(app, "Use /stickers add <set_name> or /stickers remove <set_name>.")
        return
    result = await change_sticker_set(app, *args)
    await _send(app, result)


async def change_sticker_set(app: App, action: str, name: str) -> str:
    if action not in ("add", "remove"):
        raise ValueError("Choose Add or Remove.")
    try:
        result = await app.stickers.change(action, name)
    except (OSError, ValueError) as error:
        result = str(error) if isinstance(error, ValueError) else "Could not update stickers.toml."
    await app.store.record_owner_event(result)
    return result


async def name_sticker(app: App, set_name: str, index: int | None, name: str) -> str:
    """Save the owner's name for a listed sticker set (`index` None) or one of its stickers; blank clears it. Raises
    ValueError for a set or sticker that isn't there or a name that is too long, OSError when the file can't be saved."""
    saved = await app.stickers.label(set_name, index, name)
    what = f"sticker set {set_name}" if index is None else f"sticker {index + 1} of {set_name}"
    result = f"Named {what}: {saved}" if saved else f"Cleared your name for {what}"
    await app.store.record_owner_event(result)
    return result


async def refresh_sticker_descriptions(app: App) -> str:
    if app.media_describer is None or not await app.media_describer.sees_images():
        return "Sticker descriptions unavailable: no media model, and the chat model isn't known to take images."
    try:
        pending = await app.stickers.refresh_descriptions()
    except (OSError, ValueError) as error:
        result = str(error) if isinstance(error, ValueError) else "Sticker descriptions could not be refreshed."
    else:
        if pending:
            noun = "sticker" if pending == 1 else "stickers"
            result = f"Sticker descriptions: describing {pending} {noun} in the background."
        else:
            result = "Sticker descriptions: no stickers to describe."
    await app.store.record_owner_event(result)
    return result


async def export_memory(app: App) -> str | None:
    """Send the owner a zip of Dom's memory as a document. Returns an error line for the DM, or None when it was sent."""
    try:
        data = await asyncio.to_thread(memory_export.build_export, app.home.root, memory_export.MAX_EXPORT_BYTES, await export_extra(app))
    except memory_export.ExportTooLarge as exc:
        return str(exc)
    except OSError:
        log.exception("could not build the memory export")
        return "Couldn't build the export. Check that Dom can read his notes."
    name = memory_export.export_name(app.dispatch.now())
    await retry_telegram(
        lambda: app.bot.send_document(app.owner_id, BufferedInputFile(data, filename=name), caption="Everything Dom remembers, as a zip."),
        sleep=app.sleep,
    )
    await record_command_reply_if_active(
        app.bot, app.owner_id, "Everything Dom remembers, as a zip.",
        media={"kind": "document", "description": name},
    )
    await record_event(app, "Ran /export")
    return None


async def import_memory(
    app: App, message: Message | None, text: str, *, document: tuple[str, bytes] | None = None,
) -> tuple[str, str, str | None]:
    """Prepare the DM response, the owner event and, for a bare /import, the prompt to send as a code block."""
    line, _, inline = text.partition("\n")
    args = line.split()[1:]
    event = "Ran /import"
    code = None
    has_doc = (message is not None and message.document is not None) or document is not None
    if not args and not has_doc:
        response = (
            "Paste the prompt below into ChatGPT, Claude, Muse or any other assistant (tap it to copy). Reply here with /import <service> "
            "on the first line and the export below. You can also reply to the export with /import <service>, or "
            "attach a .txt or .md document with that caption."
        )
        code = memory_import.export_prompt().strip()
    elif len(args) == 1 and args[0].lower() == "siri":
        response = "Siri has no exportable memory."
        event = "Ran /import siri"
    elif len(args) != 1 or args[0].lower() not in memory_import.SERVICES:
        response = "Use /import chatgpt, /import claude, /import muse or /import other."
    else:
        service = args[0].lower()
        try:
            if document is not None:
                doc_name, doc_bytes = document
                memory_import.validate_document_meta(doc_name, len(doc_bytes))
                source = memory_import.decode_document(doc_bytes)
            elif message is not None and message.document is not None:
                source = await memory_import.download_text(app.bot, message.document)
            elif inline.strip():
                source = inline
            elif (
                message is not None
                and (reply := message.reply_to_message) is not None
                and reply.chat.id == app.owner_id and reply.chat.type == "private" and reply.text
            ):
                source = reply.text
            else:
                raise ValueError("Reply to the export or attach a .txt or .md document with /import <service>.")
            source, _ = await secret_guard.masked(app, source)  # a key in the export goes to no model
            parsed = await app.memory_import.run(service, source)
        except (OSError, ValueError) as error:
            response = str(error) if isinstance(error, ValueError) else "Could not read the import or existing notes."
            event = f"Could not import memories from {service}"
        else:
            response = memory_import.summary(service, parsed)
            event = response
    return response, event, code


SETUP_GLYPHS = {"done": "✓", "attention": "!", "not_set_up": "·", "unavailable": "–"}


async def show_setup(app: App, args: list[str]) -> None:
    """The setup checklist as a card that closes itself. It takes no arguments and never a secret: anything that looks
    like a key or token is refused, not echoed."""
    from dom.notice import dashboard_url
    from dom.onboarding import status as setup_status, web as steps_web

    if args:  # /setup takes nothing: whatever follows might be a key, so it is refused unread and never echoed
        await _send(app, "Never paste keys here. Add them with Settings → Setup in the dashboard, or on the machine Dom runs on: dom setup <home>.")
        return
    ctx = steps_web.context(app.config.home, "web", lambda _home: os.getpid())
    data = await asyncio.to_thread(setup_status.rows, ctx)
    lines = []
    for tier in ("required", "recommended", "optional"):
        group = [item for item in data["rows"] if item["tier"] == tier]
        if group:
            lines.append(tier.capitalize())
            lines.extend(f"{SETUP_GLYPHS.get(item['status'], '·')} {item['title']}: {item['detail']}".rstrip(": ") for item in group)
    link = dashboard_url(app.config.web.public_url, "/app/system/setup")
    lines.append(f"Change any of it in the dashboard: {link}" if link else "Change any of it on the machine Dom runs on: dom setup <home> <module>.")
    await _send(app, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=[[CLOSE_BUTTON]]))


async def show_t3(app: App) -> None:
    if app.t3 is None:
        await _send(app, "T3 bridge off.")
    else:
        await app.t3.show()


# ---- /update -----------------------------------------------------------------------

UPDATE_OFFER_KEY = "update:offer"
_update_reports: set[asyncio.Task] = set()


async def offer_update(app: App) -> None:
    """Show the newest release newer than this one, with its changelog and a one-time confirm button."""
    url = app.config.update.repo_url
    try:
        layout = release.Layout.installed()
        offer = await asyncio.to_thread(release.check, layout, url, VERSION)
    except release.DeployError as error:
        await _send(app, str(error))
        return
    except (OSError, subprocess.SubprocessError):
        log.warning("could not check %s for releases", url, exc_info=True)
        await _send(app, f"Could not check {url} for releases.")
        return
    if offer is None:
        await app.store.kv_set(UPDATE_OFFER_KEY, "")
        await _send(app, f"Dom is up to date ({VERSION}).")
        return
    nonce = secrets.token_hex(8)
    await app.store.kv_set(UPDATE_OFFER_KEY, json.dumps({"nonce": nonce, "tag": offer.tag, "commit": offer.commit}))
    await send_notice(
        app, app.owner_id, f"{offer.tag} is available", [f"Running {VERSION}.", first_sentence(offer.notes)],
        buttons=[
            InlineKeyboardButton(text=f"Update to {offer.tag}", callback_data=f"update:go:{nonce}"),
            InlineKeyboardButton(text="Not now", callback_data=f"update:no:{nonce}"),
        ],
    )


async def decide_update(app: App, decision: str, nonce: str) -> str:
    """Use the offer at most once: deploy it on "go", drop it on "no". Returns the button toast.

    The deploy stops Dom once its release is staged, so "go" is refused, with the offer kept for a retry, wherever the
    dashboard's Restart is (lifecycle.restart_refusal). Admission stays closed from that check until the launched deploy's
    pending state closes it instead (`App.stopping`), so no desktop task or card can start in between."""
    async with app.locks[UPDATE_OFFER_KEY]:
        raw = await app.store.kv_get(UPDATE_OFFER_KEY)
        offer = json.loads(raw) if raw else None
        if not offer or not hmac.compare_digest(offer["nonce"], nonce):
            return "already handled"
        if decision != "go":
            await app.store.kv_set(UPDATE_OFFER_KEY, "")
            return "Not now"
        if t3_update.in_progress(app.home.root):  # the offer stays, for a retry
            await _send(app, "The T3 Code bridge is being updated. Tap Update again in a few minutes.")
            return "Not started"
        async with app.restart_gate:
            if app.restart_requested:
                await _send(app, "Dom is already restarting. Tap Update again once he is back.")
                return "Not started"
            if (reason := await lifecycle.close_for_stop(app)) is not None:
                await _send(app, f"Not started: {reason}")
                return "Not started"
            try:
                chosen = release.Release(offer["tag"], offer["commit"], "")
                layout = release.Layout.installed()
                await asyncio.to_thread(release.launch, layout, app.home.root, chosen)
                await app.store.kv_set(UPDATE_OFFER_KEY, "")  # used: a refused launch keeps it for another tap
            except release.DeployError as error:
                await _send(app, str(error))
                return "Not started"
            finally:
                app.restart_requested = False  # the deploy's pending state keeps admission closed from here
    await record_event(app, f"Started the update to {chosen.tag}")
    await send_notice(app, app.owner_id, f"Updating to {chosen.tag}", ["I restart on the way and report back here."])
    watch_update(app)
    return f"Updating to {chosen.tag}"


def watch_update(app: App) -> None:
    """If a deploy is in progress or finished unreported, send its outcome to the owner when it is done."""
    if app.owner_id is None or release.read_state(app.home.root) is None or _update_reports:
        return

    async def send(text: str) -> None:
        state = release.read_state(app.home.root)
        if state and state.get("ok") is True and isinstance(state.get("tag"), str):
            tag = state["tag"]
            section = release.installed_notes(tag)
            await app.store.record_owner_event_once(f"release-notes:{tag}", section)
        else:
            await record_event(app, text[:250])
        ok = bool(state and state.get("ok") is True)
        await send_notice(
            app, app.owner_id, f"Updated to {state['tag']}" if ok and isinstance(state.get("tag"), str) else
            ("Update finished" if ok else "Update failed"), sentences(text),
        )

    task = asyncio.create_task(release.deliver_result(app.home.root, send, sleep=asyncio.sleep))
    _update_reports.add(task)
    task.add_done_callback(_update_reports.discard)
