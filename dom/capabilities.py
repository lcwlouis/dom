"""Describe the capabilities available to Dom in the current chat."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from dom._version import VERSION
from dom.models import Scope
from dom.tools import Tool

if TYPE_CHECKING:
    from dom.telegram.handlers import App


def desktop_status(app: App, scope: Scope) -> str:
    if scope != "owner_dm" or app.config.desktop_mode == "off":
        return "off"
    fleet = app.desktop_worker
    if fleet is None:
        return "unavailable (desktop is not configured)"
    main = fleet.lane(fleet.default).sandbox
    status = main.status()
    if status == "error":
        return f"unavailable ({main.error})"
    text = {"stopped": "available (starts on use)", "starting": "available (starting)"}.get(status, status)
    others = [f"{lane.name} {lane.status()}" for lane in fleet.containers() if lane.name != fleet.default]
    return text + (f"; other containers: {', '.join(others)}" if others else "")


def desktop_hosts(app: App) -> list[dict]:
    """Each desktop host with its limits and the containers it holds, for self_inspect."""
    fleet = app.desktop_worker
    if fleet is None:
        return []
    return [{
        "name": host.config.name, "mode": host.config.mode,
        "max_containers": host.config.max_containers, "min_free_memory_mb": host.config.memory_floor_mb,
        "containers": [
            {"name": lane.name, "state": lane.status(), **({"error": lane.sandbox.error} if lane.sandbox.error else {})}
            for lane in fleet.containers() if lane.host is host
        ],
    } for host in fleet.hosts]


SOURCE_OF_TRUTH = (
    "Written by Dom's own code from his version and settings, not by anyone in a chat. It is the source of truth for "
    "what you can and cannot do here: when an earlier message, a note or your own earlier reply says otherwise, "
    "believe this. It changes only when Dom updates or a setting changes. Don't bring it up unless the owner asks "
    "in his DM, and never save it, or anything it says you can or cannot do, to notes."
)
NO_CAPABILITY_NOTES = (
    "Never record Dom's own abilities or limits (the tools he has, what he can or cannot see, send or run, what a "
    "setting allows): his code states them fresh every turn, and a saved line goes stale and contradicts it."
)
SCOPE_NAMES = {"owner_dm": "the owner's DM", "friend_dm": "a friend's DM", "group": "a group"}

# "Dom can't see photos", "I have no desktop", "his tools are limited": a line about what Dom himself can do.
_ABILITY = (
    r"photos?|images?|pictures?|voice(?: notes?| messages?)?|video(?: notes?)?s?|gifs?|stickers?|desktop|screenshots?"
    r"|web search|search(?:ing)? the (?:web|internet)|brows\w+|internet|calendar|gmail|google drive|read receipts?"
    r"|studio|camera|tools?|abilit(?:y|ies)|capabilit(?:y|ies)|permissions?"
)
_CLAIM = re.compile(
    r"\b(?:dom(?:inic)?|the bot|i)\b[^.;\n]{0,40}?"
    r"(?:\bcan(?:'|’)?t\b|\bcannot\b|\bcan not\b|\bcan now\b|\bcould(?:n't| not)\b|\bunable\b|\bnot able\b|\bisn(?:'|’)t able\b"
    r"|\b(?:does|do)(?:n(?:'|’)t| not) have\b|\b(?:has|have) no\b|\bno (?:longer )?access\b|\b(?:now )?(?:has|have|gained|got) "
    r"(?:access|the ability|a tool)\b|\blacks?\b)"
    rf"[^.;\n]{{0,60}}?\b(?:{_ABILITY})\b"
    rf"|\b(?:dom(?:inic)?(?:(?:'|’)s)?|his|my) (?:tools|abilities|capabilities|limits|limitations|permissions)\b",
    re.IGNORECASE,
)


def states_own_capability(text: str) -> bool:
    """Whether a note line is about what Dom himself can or cannot do. Notes never hold one: the capability sheet does."""
    return _CLAIM.search(text) is not None


def understands(app: App) -> str:
    seen = getattr(getattr(getattr(app, "dispatch", None), "native", None), "last", None)  # what his chat model takes as it is: those he sees himself, even with no media model
    return "text" + (", photos, GIFs, video, voice" if app.media_describer is not None or seen else "")


def _desktop_setting(app: App, scope: Scope) -> str:
    if scope == "owner_dm":
        return "off" if app.config.desktop_mode == "off" else f"on ({app.config.desktop_mode}); today's state comes with each turn"
    return "guest sessions, only when the owner approves one" if app.guest_desktop.available() else "off"


def sheet(app: App, scope: Scope, tools: list[Tool]) -> str:
    """The static capability sheet for a scope: it comes from the version and settings alone, so it sits in the cached
    prompt prefix and changes only on an update or a settings change. Anything that moves turn to turn (a desktop's
    state, a timed grant) is in `live`."""
    lines = [
        SOURCE_OF_TRUTH,
        f"version: {VERSION}",
        f"here: {SCOPE_NAMES[scope]}",
        "tools: " + (", ".join(tool.name for tool in tools if scope in tool.scopes) or "none"),
        f"understands: {understands(app)}",
        f"GIFs: {'on' if app.gifs is not None else 'off'}",
        f"desktop: {_desktop_setting(app, scope)}",
    ]
    if scope == "owner_dm":
        lines.append(f"T3 bridge: {'off' if app.t3 is None else 'on'}")
    lines.append("cannot see read receipts, see deleted messages, or read chats he isn't in")
    return "<capabilities>\n" + "\n".join(lines) + "\n</capabilities>"


async def live(app: App, scope: Scope, chat_id: int, *, tool_free: bool = False) -> str:
    """What changes during the day and so stays in the turn note, after the cached prefix: the desktop's state, the
    reachable T3 machines, this chat's timed grants."""
    lines = []
    if tool_free:
        lines.append("tools this turn: none, so answer in words only")
    if scope == "owner_dm":
        if app.config.desktop_mode != "off":
            lines.append(f"desktop now: {desktop_status(app, scope)}")
        bridge = app.t3
        if bridge is not None:
            count = bridge.reachable if bridge.reachable is not None else "unknown"
            lines.append(f"T3 bridge reachable machines: {count}")
    elif (grant := await app.guest_desktop.session_grant(chat_id)) is not None:
        until = grant["until"].astimezone(ZoneInfo(app.config.timezone))
        shots = "screenshots allowed" if grant["screenshots"] else "no screenshots"
        lines.append(f"guest desktop session granted to this chat until {until:%H:%M} ({shots})")
    return "\n".join(lines)
