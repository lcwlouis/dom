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
    if reason := fleet.owner_task_unavailable():
        return f"unavailable ({reason})"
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

# What a line about Dom himself looks like. A claim needs Dom (by name, as "the bot", or as "I" / "me") and a capability
# word tied to him by a word of ability or access, so "Sam keeps his tools in the garage" and "Dom likes the photos Lou
# took" are ordinary notes while "Dom can read screenshots" and "Dom can't see photos" are not.
_ABILITY = (
    r"photos?|images?|pictures?|voice(?: notes?| messages?)?|video(?: notes?)?s?|gifs?|stickers?|desktop|screenshots?"
    r"|web search|(?:the )?web\b|search(?:ing)? the (?:web|internet)|brows\w+|internet|calendar|gmail|google drive|read receipts?"
    r"|studio|camera|tools?|abilit(?:y|ies)|capabilit(?:y|ies)|permissions?"
)
_VERB = (
    r"(?:see|read|view|watch|hear|listen to|send|receive|get|take|use|access|browse|search|open|run|check|look at|look up"
    r"|understand|make|post|share|play|write|speak|control|click|operate|generate|create|decode|do|have)(?:s|es)?"
)
_DOM = r"\b(?:dom(?:inic)?|the bot)\b"
_ME = r"\bi\b"
_MODAL = (
    r"(?:\bcan(?:'|’)?t\b|\bcannot\b|\bcan not\b|\bcan\b|\bcould(?:n(?:'|’)t| not)?\b|\bunable\b|\bno longer\b"
    r"|\b(?:is|am|are|was|isn(?:'|’)t|aren(?:'|’)t|wasn(?:'|’)t)(?: not| now| no longer)* (?:able|allowed|permitted)\b"
    r"|\bwill(?: not|n(?:'|’)t)? be able\b|\bnot able\b)"
)
_LINK = r"(?:\s+(?:to|now|also|still|even|really|actually|just|only|soon))*"
_FILL = r"(?:\s+[\w'’-]+){0,3}?"
_HAS = (
    r"(?:\b(?:does|do)(?:n(?:'|’)t| not) (?:have|support|handle|understand|offer)\b|\b(?:has|have) no\b|\blacks?\b"
    r"|\bno (?:longer )?access\b|\bno longer (?:has|have|got|supports?|understands?)\b|\b(?:has|have)(?:n(?:'|’)t| not) (?:got|any)\b"
    r"|\b(?:now )?(?:has|have|gained|got|lost|loses|lose) (?:access|the ability|a tool)\b)"
)
_GRANT_VERB = r"\b(?:(?:do|does|did)(?:n(?:'|’)t| not) )?(?:lets?|allows?|allowed|permits?|permitted|gives?|gave|giving)"
_GRANT = _GRANT_VERB + r" (?:dom(?:inic)?|me)\b(?: to)?"
_GRANT_DOM = _GRANT_VERB + r" dom(?:inic)?\b(?: to)?"
# Words that point at one thing ("a photo", "the photos") rather than a kind of thing: "I can take a photo of the menu"
# is an errand, not a statement of what Dom can do. They break a first-person claim, never a claim that names Dom.
_POINTER = r"(?:a|an|the|my|this|that|these|those|some|her|his|their|our)"
_FILL_BARE = rf"(?:\s+(?!{_POINTER}\b)[\w'’-]+){{0,3}}?"
_HAS_FILL_BARE = rf"(?:\s+(?!{_POINTER}\b)[\w'’-]+){{0,5}}?"
_ONLY = r"\s+only\s+" + _VERB + r"\s+(?:text\b|{ability})"


def _stated_by(subject: str, fill: str, has_fill: str) -> str:
    return (
        rf"{subject}[^.;,\n]{{0,25}}?{_MODAL}{_LINK}\s+{_VERB}{fill}\s+\b(?:{_ABILITY})\b"
        rf"|{subject}[^.;,\n]{{0,25}}?{_HAS}{has_fill}\s+\b(?:{_ABILITY})\b"
        rf"|{subject}" + _ONLY.format(ability=_ABILITY)
    )


_CLAIM_ABOUT_DOM = re.compile(
    _stated_by(_DOM, _FILL, r"(?:\s+[\w'’-]+){0,5}?")
    + r"|\b(?:dom(?:inic)?|the bot)(?:'|’)s (?:own )?(?:tools|abilities|capabilities|limits|limitations|permissions)\b",
    re.IGNORECASE,
)
_GRANT_TO = {
    True: re.compile(rf"{_GRANT}\s+{_VERB}{_FILL}\s+\b(?:{_ABILITY})\b", re.IGNORECASE),
    False: re.compile(rf"{_GRANT_DOM}\s+{_VERB}{_FILL}\s+\b(?:{_ABILITY})\b", re.IGNORECASE),
}
_CLAIM_ABOUT_ME = re.compile(_stated_by(_ME, _FILL_BARE, _HAS_FILL_BARE), re.IGNORECASE)
# "I" or "me" is Dom only on a line that is his alone: not someone's words ("Lou said I can...", "Lou: I can't..."),
# not in quotation marks, and with no one else named or pointed at ("Lou's camera broke; I can check photos").
_REPORTED = re.compile(
    r"\b(?:said|says|told|tells|asked|asks|wrote|writes|thinks?|thought|mentioned|claims?|reckons?)\b|[\"“”]"
    r"|^\s*[\w'’ -]{1,30}:\s"
)
_NAMED = re.compile(r"(?<=\S\s)(?!(?:Dom|Dominic)\b)[A-Z][a-z]|^[A-Z][a-z]+(?:'|’)s\b")  # a capitalised word that isn't his
_POINTED_AT = re.compile(r"\b(?:he|she|they|him|them|we|you|us)\b", re.IGNORECASE)
# Someone other than Dom, as the subject of a clause: a capitalised name that isn't his, a pronoun, or the owner ("Lou
# allowed Dom to...", "she told Dom he can't..."). "I" is someone else only where it is not Dom: in an import.
_NOT_A_NAME = r"(?!(?:Dom|Dominic|The|A|An|This|That|It|Its|My|His|Her|Their|Our)\b)"
_SOMEONE = {
    first_person: rf"(?:(?<![\w'’]){_NOT_A_NAME}[A-Z][a-z]+|(?i:\b(?:he|she|they|we|you|the owner{'' if first_person else '|i'})\b))"
    for first_person in (True, False)
}
_SAYS = (
    r"(?i:said|says|told|tells|asked|asks|wrote|writes|mentioned|decided|decides|ruled|rules|wants?|wanted"
    r"|insists?|insisted|reminded|reminds|warned|warns|agreed|agrees)"
)
_ADVERB = r"(?i:also|now|still|just|only|then|already|always|never|sometimes)"
# A rule or permission someone else states or gives, ending right where the claim about Dom starts: the line records
# their directive, not what Dom is able to do. "Lou said Dom can't send stickers in the work group" is kept. A grant
# needs its giver right before it: "Lou lets Dom use the desktop" is a permission, "the setting lets Dom" is not.
_STATED_BY_SOMEONE = {
    first_person: re.compile(rf"{someone}[^.;:\n]{{0,40}}?\b{_SAYS}\b[^.;:\n]{{0,25}}$")
    for first_person, someone in _SOMEONE.items()
}
_GIVEN_BY_SOMEONE = {
    first_person: re.compile(rf"{someone}(?:\s+{_ADVERB})*\s+$") for first_person, someone in _SOMEONE.items()
}


def states_own_capability(text: str, *, first_person: bool = True) -> bool:
    """Whether a note line is about what Dom himself can or cannot do. Notes never hold one: the capability sheet does.

    A bare claim ("Dom can't see videos", "Dom can browse the web") counts. A rule or permission someone else states or
    gives is their directive and does not ("Lou said Dom can't send stickers in the work group", "Lou lets Dom use the
    desktop"). `first_person` says whether "I" and "me" are Dom: true in his own memory pass, false in an import, where
    they are the owner."""
    for match in _CLAIM_ABOUT_DOM.finditer(text):
        if not _STATED_BY_SOMEONE[first_person].search(text[:match.start()]):
            return True
    for match in _GRANT_TO[first_person].finditer(text):
        if not _GIVEN_BY_SOMEONE[first_person].search(text[:match.start()]):
            return True
    if not first_person:
        return False
    return not any(guard.search(text) for guard in (_REPORTED, _NAMED, _POINTED_AT)) and _CLAIM_ABOUT_ME.search(text) is not None


def understands(app: App) -> str:
    """The kinds of message Dom can take in, from the media settings alone: each is claimed only when its own path is
    there. A media model describes photos, GIFs, video and voice; a speech-to-text engine hears voice by itself. What
    his chat model takes as it is comes and goes with its probe, so `live` tells it each turn."""
    describer = app.media_describer
    media_model = getattr(describer, "client", None) is not None
    speech = getattr(describer, "stt", None) is not None
    kinds = [*(("photos", "GIFs", "video") if media_model else ()), *(("voice",) if media_model or speech else ())]
    return ", ".join(["text", *kinds])


async def media_model_gaps(app: App) -> list[str]:
    """What the media model is set up to describe but its own input types say it cannot. The sheet claims each kind from
    the settings alone; what a model takes comes from its probe or model list, which move, so the correction goes in
    the turn note and the cached prefix stays put. Nothing is said while that is unknown."""
    native = getattr(getattr(app, "dispatch", None), "native", None)
    takes = await native.described_by_media_model() if native is not None else None
    if takes is None:
        return []
    speech = getattr(app.media_describer, "stt", None) is not None
    return [
        *(("photos",) if "image" not in takes else ()),
        *(("GIFs", "video") if not takes & {"image", "video"} else ()),
        *(("voice",) if "audio" not in takes and not speech else ()),
    ]


NATIVE_NAMES = {"image": "photos", "audio": "voice", "video": "video"}


async def sheet(app: App, scope: Scope, tools: list[Tool]) -> str:
    """The static capability sheet for a scope: it comes from the version and settings alone, so it sits in the cached
    prompt prefix and changes only on an update or a settings change. Anything that moves turn to turn (a desktop's
    state, a probe, a timed grant, the tools that depend on one) is in `live`."""
    if scope == "owner_dm":
        desktop = "off" if app.config.desktop_mode == "off" else f"on ({app.config.desktop_mode}); today's state comes with each turn"
    else:
        desktop = "guest sessions, only when the owner approves one" if await app.guest_desktop.offered() else "off"
    lines = [
        SOURCE_OF_TRUTH,
        f"version: {VERSION}",
        f"here: {SCOPE_NAMES[scope]}",
        "tools: " + (", ".join(tool.name for tool in tools if scope in tool.scopes and not tool.live) or "none")
        + " (tools that come and go, such as plugins, desktop and T3, are named in each turn's note while they are there)",
        f"understands: {understands(app)}",
        f"GIFs: {'on' if app.gifs is not None else 'off'}",
        f"desktop: {desktop}",
    ]
    if scope == "owner_dm":
        lines.append(f"T3 bridge: {'off' if app.t3 is None else 'on'}")
        lines.append("names: when the owner asks to be called, or to call someone, by another name, set_preferred_name "
                     "is the only way the name changes (he confirms with a tap); a reply or a note alone changes nothing")
        # The home model otherwise answers "write me a cover letter" in the chat, with experience the owner never named.
        lines.append("writing for others: a letter, minutes, an application or anything else the owner will pass on is a "
                     ".docx or .pdf file you write and send here, not a chat reply. Say only what the owner told you, and put [phone] or "
                     "the like where something is missing")
        # Only while sharing is on with a chat turned on: it flips rarely, so the cached prefix stays stable (PAC §6.3).
        if (active := getattr(app, "active_context", None)) is not None and (line := active.capability_line()):
            lines.append(line)
    lines.append("cannot see read receipts, see deleted messages, or read chats he isn't in")
    return "<capabilities>\n" + "\n".join(lines) + "\n</capabilities>"


GOOGLE_PARTS = {
    "calendar_read": "reading his calendar", "calendar_write": "Dom's own calendars", "gmail_read": "reading his mail",
    "gmail_drafts": "mail drafts", "drive_files": "Drive files", "contacts_read": "contacts",
}


async def google_line(app: App) -> str:
    """Google's real state for the owner's DM: what is connected and on, or that nothing is. Notes and old messages
    about connecting Google go stale (R2-3: "connected back in Nov" while no client was set up), so this says so."""
    from dom.google import CLIENT_ID_ENV, CLIENT_SECRET_ENV, allows

    google = getattr(app, "google", None)
    if google is None:
        return ""
    state = await google.state()
    if not all(app.config.secret(name) for name in (CLIENT_ID_ENV, CLIENT_SECRET_ENV)):
        why = "not set up (no Google client yet)"  # a stored connection can't refresh or call without its client
    elif on := [part for name, part in GOOGLE_PARTS.items() if allows(state, name)]:
        return "Google: connected; on now: " + ", ".join(on)
    else:
        why = {"connected": "connected, with every permission off", "needs_reconnect": "signed out, needs reconnecting"}.get(
            state["status"], "not connected")
    return (f"Google: {why}, so no Google Calendar, Gmail, Drive or Contacts now, whatever a note or an earlier message "
            "says. The owner connects it in Settings → Services → Google")


async def live(app: App, scope: Scope, chat_id: int, *, tools: list[Tool], tool_free: bool = False) -> str:
    """What changes during the day and so stays in the turn note, after the cached prefix: the tools that depend on
    live state, what his chat model takes as it is, Google's state, the desktop's state, the reachable T3 machines,
    this chat's timed grants."""
    lines = []
    if tool_free:
        lines.append("tools this turn: none, so answer in words only")
    elif here := [tool.name for tool in tools if scope in tool.scopes and tool.live]:
        lines.append("tools available now besides those above: " + ", ".join(here))
    native = getattr(getattr(getattr(app, "dispatch", None), "native", None), "last", None) or ()
    if seen := [name for kind, name in NATIVE_NAMES.items() if kind in native]:
        lines.append("his chat model takes as it is, without a description: " + ", ".join(seen))
    if (missing := await media_model_gaps(app)):
        lines.append("his media model cannot describe: " + ", ".join(missing) + " (the understands line above counts them as set up)")
    if scope == "owner_dm":
        from dom.plugins.tools import draft_plugin_unavailable

        if google := await google_line(app):
            lines.append(google)
        if reason := draft_plugin_unavailable(app):
            lines.append(f"plugin builds unavailable: {reason}")
        if app.config.desktop_mode != "off":
            lines.append(f"desktop now: {desktop_status(app, scope)}")
        bridge = app.t3
        if bridge is not None:
            count = bridge.reachable if bridge.reachable is not None else "unknown"
            lines.append(f"T3 bridge reachable machines: {count}")
    elif await app.guest_desktop.offered() and (grant := await app.guest_desktop.session_grant(chat_id)) is not None:
        until = grant["until"].astimezone(ZoneInfo(app.config.timezone))
        shots = "screenshots allowed" if grant["screenshots"] else "no screenshots"
        lines.append(f"guest desktop day pass: this chat's read-only tasks run without a card until {until:%H:%M} ({shots})")
    return "\n".join(lines)
