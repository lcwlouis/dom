"""The memory doctor as a conversation: the owner says in his DM that something about Dom seems off ("why do you keep
saying that", "you've been weird in the climbing group"), and `memory_checkup` gives Dom what explains it.

It reads one chat's recent messages and the note lines that chat's prompt reads (plus any note line holding the words
the owner quotes), runs the memory doctor's own checks on them (`MemoryDoctor.examine`), and shows which lines Dom's
messages keep echoing and which phrases he repeats. It changes nothing: every fix Dom offers goes through
`propose_memory_edit` and its approval card.

A tool rather than a second entry point into the doctor: the owner asks in his own words, in the middle of a chat turn,
so Dom decides when to look, reads the result, talks it through and proposes edits with the tools that turn already has.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Sequence

from dom import fact_match, notes
from dom.global_search import PREVIEW, one_line
from dom.memory import visibility as vis
from dom.memory_doctor import MemoryDoctor, NoteLine
from dom.models import StoredMessage, media_label
from dom.tools import Tool, TurnCtx

CHECKUP_DECISIONS = 6  # Jev decisions one look may add to those already kept
RECENT_MESSAGES = 200  # the chat's latest messages looked through
MAX_LINES = 30  # note lines in one answer, the likeliest causes first
MAX_EXAMPLES = 4
MAX_PHRASES = 5
PHRASE_TIMES = 3  # messages of Dom's a phrase must be in to count as repeated
MAX_ABOUT = 200

_NEXT = (
    "Checks show what the memory doctor has already judged, plus the lines most likely to matter, judged now; a line "
    "without a check isn't cleared. Talk it through with him: say plainly where the behaviour likely comes from, "
    "naming the note line and its note and the messages that repeat it. A check or an echo is a lead, not proof; if "
    "nothing here explains it, say so. Offer a fix for each cause. Each memory change is its own propose_memory_edit "
    "call (replace with the plain fact he confirms, or remove the line), once he asks or agrees; nothing changes until "
    "he approves the card."
)
_PHRASE_WORD = re.compile(r"[\w'’]+")


def _words(text: str) -> frozenset[str]:
    return frozenset(word for word, _ in fact_match.tokens(text).content)


def _says(about: str, text: str) -> bool:
    """Whether a text holds what the owner quoted: as written, or all of its content words."""
    wanted = _words(about)
    return about.casefold() in text.casefold() or bool(wanted) and wanted <= _words(text)


def repeated_phrases(texts: Sequence[str]) -> list[tuple[str, int]]:
    """Runs of three to six words found in at least PHRASE_TIMES of these messages, most repeated and longest first,
    none overlapping one already listed. A run of only short words ("and it is") doesn't count."""
    counts: Counter = Counter()
    for text in texts:
        words = _PHRASE_WORD.findall(text.casefold())
        counts.update({tuple(words[i:i + size]) for size in range(3, 7) for i in range(len(words) - size + 1)})
    listed: list[tuple[str, int]] = []
    used: set[tuple[str, ...]] = set()
    for run, times in sorted(counts.items(), key=lambda item: (-item[1], -len(item[0]), item[0])):
        if times < PHRASE_TIMES or len(listed) == MAX_PHRASES:
            continue
        parts = {run[i:i + 3] for i in range(len(run) - 2)}
        if parts & used or not any(len(word) >= 5 for word in run):
            continue
        used |= parts
        listed.append((" ".join(run), times))
    return listed


def read_in(line: NoteLine, chat_id: int, owner_id: int, people: set[int]) -> bool:
    """Whether this chat's prompt reads this note line. In the owner's DM: his private notes, MEMORY.md and the DM's own
    notes (the rest he reaches by search). Elsewhere never a private note or a line tagged to another chat: MEMORY.md,
    the chat's note, the notes of the people writing there, and place, project and goal lines tagged for it. With
    layered memory, a fact this chat may see that its prompt loads: Always in mind, or on the chat's page or the page of
    someone writing there (`dom.memory.prompt`)."""
    if (fact := line.fact) is not None:
        page_user = owner_id if fact["entity_kind"] == "owner" else (
            int(fact["entity_chat"]) if fact["entity_kind"] == "person" and fact["entity_chat"] else None)
        own_page = str(chat_id) == fact["entity_chat"] if fact["entity_kind"] == "group" else page_user == chat_id
        on_hand = fact["layer"] == "hot" or own_page or page_user in people
        if chat_id == owner_id:
            return on_hand
        scope = "group" if vis.is_group_chat(str(chat_id)) else "friend_dm"
        present = frozenset({fact["page"]}) if page_user in people else frozenset()
        return on_hand and vis.visible(fact["audience"], vis.Where(str(chat_id), scope, present), fact["entity_kind"],
                                       fact["page"])
    if chat_id == owner_id:
        return line.file in ("private/USER.md", "private/NOTES.md", "memory/MEMORY.md",
                             f"memory/chats/{owner_id}.md", f"memory/people/{owner_id}.md")
    if line.file.startswith("private/") or line.source not in (None, notes.ANY, str(chat_id)):
        return False
    if notes.ENTITY_NOTE.fullmatch(line.file):
        return line.source is not None  # untagged there is the owner's alone
    return line.file in ("memory/MEMORY.md", f"memory/chats/{chat_id}.md",
                         *(f"memory/people/{person}.md" for person in people))


def _shown(message: StoredMessage) -> dict[str, str]:
    who = "you" if message.role == "assistant" else message.sender_name or message.sender_handle or "someone"
    return {"at": message.created_at[:16], "from": who, "text": one_line(message.text, PREVIEW)}


async def _checkup(args: dict, ctx: TurnCtx) -> str:
    app = ctx.app
    if app is None or not ctx.is_owner_dm():
        return "error: a memory check-up is for the owner's DM"
    if not app.config.memory_self_edit:
        return "error: memory self-edit is turned off"
    owner = app.owner_id
    about = " ".join(str(args.get("about") or "").split())[:MAX_ABOUT]
    wanted = str(args.get("chat") or "").strip()
    if wanted.casefold() in ("", "dm", str(owner)):
        chat_id, title = owner, "your DM with him"
    else:
        try:
            chat_id, title = await app.dispatch.cross_chat.resolve_chat(wanted)
        except ValueError as error:
            return f"error: {error}"

    rows = [row for row in await ctx.store.get_window_from(chat_id, None, RECENT_MESSAGES)
            if row.role in ("user", "assistant")]
    # As in his search (PAC §6.5): what was said under a status of his never comes back into his DM.
    messages = [row for row in rows if row.pac_seen == 0
                # Outside his DM, media Dom made shows only its kind, as on the dashboard: never its script or scene.
                and not (chat_id != owner and media_label(row.role, row.media_json))]
    mine = [row for row in messages if row.role == "assistant" and row.text.strip()]
    if chat_id != owner and messages:
        ctx.mark_untrusted()  # other people's words, and Dom's replies to them

    doctor = MemoryDoctor(app, max_decisions=CHECKUP_DECISIONS, allowed=ctx.model_allowed)
    people = {row.sender_user_id for row in rows if row.role == "user" and row.sender_user_id is not None}
    every = await doctor.note_lines()
    here = [line for line in every if read_in(line, chat_id, owner, people)]
    matched = {(line.file, line.index) for line in every if about and _says(about, line.body)}
    lines = [*here, *(line for line in every if (line.file, line.index) in matched and line not in here)]

    said = [(row, _words(row.text)) for row in mine]
    echoes: dict[tuple[str, int], list[StoredMessage]] = {}
    for line in lines:
        words = _words(line.body)
        need = min(2, len(words))
        echoes[(line.file, line.index)] = [row for row, spoken in said if need and len(words & spoken) >= need]

    own_note = f"memory/chats/{chat_id}.md"
    checks: dict[tuple[str, int], list[str]] = {}

    def likelier(line: NoteLine) -> tuple[bool, bool, int, bool]:
        """What the owner quoted, then what a check found, then what Dom's messages echo, then this chat's own note."""
        spot = (line.file, line.index)
        return spot not in matched, spot not in checks, -len(echoes[spot]), line.file != own_note

    suspects = sorted((line for line in lines
                       if (line.file, line.index) in matched or echoes[(line.file, line.index)] or line.file == own_note),
                      key=likelier)
    findings, missing = await doctor.examine(lines, suspects)
    for line, finding in findings:
        checks.setdefault((line.file, line.index), []).append(finding)
    listed = sorted((line for line in lines if (line.file, line.index) in checks or line in suspects), key=likelier)
    entries = []
    for line in listed[:MAX_LINES]:
        spot = (line.file, line.index)
        entry: dict = {"file": line.file, "line": line.raw}  # whole, as written: propose_memory_edit quotes it
        if line.fact is not None:  # a fact: its page, and the id propose_memory_edit takes as `fact`
            entry = {"page": line.fact["page_name"], "fact": line.fact["id"], "line": line.raw}
        if line not in here:
            entry["read_in_this_chat"] = False
        if spot in checks:
            entry["checks"] = checks[spot]
        if echoed := echoes[spot]:
            entry["your_messages_echoing_it"] = len(echoed)
            entry["latest"] = _shown(echoed[-1])
        entries.append(entry)

    answer: dict = {"chat": title, "your_messages_read": len(mine), "note_lines": entries}
    if len(listed) > MAX_LINES:
        answer["more_lines"] = len(listed) - MAX_LINES
    if about:
        for name, role in (("your_messages_saying_it", "assistant"), ("others_saying_it", "user")):
            hits = [row for row in messages if row.role == role and _says(about, row.text)]
            answer[name] = {"count": len(hits), "latest": [_shown(row) for row in hits[-MAX_EXAMPLES:]]}
    if phrases := repeated_phrases([row.text for row in mine]):
        answer["phrases_you_repeat"] = [{"phrase": phrase, "messages": times} for phrase, times in phrases]
    if missing:
        answer["checks_missing"] = missing
    if hidden := sum(row.pac_seen != 0 for row in rows):
        active = getattr(app, "active_context", None)
        pointer = "; carried_history shows what was heard" if active is not None and active.history_offered() else ""
        answer["left_out"] = f"{hidden} messages said under a status of his{pointer}."
    answer["next"] = _NEXT
    return json.dumps(answer, ensure_ascii=False)


MEMORY_CHECKUP_TOOL = Tool(
    name="memory_checkup",
    description=(
        "Owner's DM only. When he says something about you seems off (\"why do you keep saying X\", \"you've been "
        "weird in that group lately\"), call this before explaining or apologising. It reads one chat's recent messages "
        "and the note lines you read there, runs the memory doctor's checks (jokes saved as facts, copies, lines that "
        "disagree or are out of date), and shows which lines your messages keep echoing and which phrases you repeat. "
        "It changes nothing: offer fixes, and make each memory change with propose_memory_edit."
    ),
    schema={
        "type": "object",
        "properties": {
            "chat": {"type": "string", "description": "The chat he means, by title or numeric ID. Leave out for this DM."},
            "about": {
                "type": "string", "maxLength": MAX_ABOUT,
                "description": "The word, phrase or subject he says you keep bringing up, as short as it can be.",
            },
        },
        "additionalProperties": False,
    },
    handler=_checkup,
    scopes={"owner_dm"},
)
