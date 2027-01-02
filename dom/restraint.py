"""Group restraint: one contribution for one point, then Dom leaves the floor to the people.

Everything here reads the chat window that is already in memory and stores nothing. Once Dom has spoken (or reacted) in a
group he yields for YIELD_FOR or YIELD_MESSAGES of the people's messages, whichever ends first: then only a real request,
an answer he invited, or a triage verdict sure enough to be a correction or a new request brings him back. These rules
hold with or without a triage model. They recognise structure (tags, replies, his name used to call him, a question mark,
a short list of stop phrases), and leave meaning to the model."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Literal

from dom.actions import Actions, Bubble
from dom.models import StoredMessage
from dom.room_style import hold_back
from dom.style import Share
from dom.triage import Triage

YIELD_FOR = timedelta(minutes=10)
YIELD_MESSAGES = 6  # the people's messages after his last word, the newest included
YIELD_CONFIDENCE = 0.85  # after he has had his say: a correction or a new request, and the model is sure
ENGAGED_CONFIDENCE = 0.70  # ... or his name is in it, or the person he just answered carries on
THOUGHT_GAP = timedelta(minutes=2)  # the same person's messages further apart than this are separate thoughts
STOP_FOR = timedelta(minutes=30)

_QUESTION = ("?", "？", "؟")
_NAME = re.compile(r"(?<![A-Za-z0-9_@])dom(?:inic)?(?![A-Za-z0-9_])", re.IGNORECASE)
# His name used to call him: it opens the message and is set off, asks him to do something or the message asks
# something, or it closes the message after a comma. "Dom would approve" is talk about him.
_CALLED = re.compile(
    r"^\W*(?:(?:hey|hi|hello|yo|oi|eh|ok|okay)[\s,]+)?dom(?:inic)?(?:\s*$|\s*[,:!?，：！？、…]|\s.*[?？]\s*$)"
    r"|[,，、]\s*dom(?:inic)?\s*[?？!！.]*\s*$"
    r"|^\W*(?:(?:hey|hi|hello|yo|oi|eh|ok|okay)[\s,]+)?dom(?:inic)?\s+(?:(?:can|could|will|would)\s+(?:you|u)|please|pls)\b",
    re.IGNORECASE | re.DOTALL,
)
# The whole message is a request to stop, not a sentence that has "stop" in it.
_STOP = re.compile(
    r"(?:(?:ok|okay|pls|please|hey|oi|eh)[\s,]+)*"
    r"(?:stop(?: it| that| talking| replying| spamming| already)?|shut up|shush|hush|be quiet|quiet|"
    r"(?:that's )?enough|not now|not funny(?: today)?|go away|diam|闭嘴|别说了|别吵|安静|"
    r"calm (?:down|it)|chill out|settle down|cut it out|knock it off|give it a rest|"
    r"cállate|basta|arrête|tais-toi|うるさい|조용히 해?)"
    r"(?:[\s,]+(?:please|pls|lah|la|already|now))*",
    re.IGNORECASE,
)
_HAND_BACK = re.compile(
    r"let us (?:sort (?:this|it) out|handle (?:this|it)|talk)|leave (?:this|it) to us|we(?:['’]ve| have) got (?:this|it)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Standing:
    """Where Dom stands with the newest messages of a group."""

    direct: bool = False  # a tag, a reply to him or his name calling him, from the newest thought or not yet considered
    asked: bool = False  # direct, or a question from someone answering him: nothing here holds him back
    named: bool = False  # the newest thought has his name in it
    partner: bool = False  # the person he answered carries on, right after him
    invited: bool = False  # his last message asked something and this is the first answer
    yielding: bool = False  # he has had his say
    stopped: bool = False  # someone told him to stop, and nobody has asked him for anything since
    owner_ask: bool = False  # `direct`, from the owner in their own words (not a forward)


def _at(message: StoredMessage) -> datetime | None:
    try:
        at = datetime.fromisoformat(message.created_at)
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)


def _person(message: StoredMessage) -> bool:
    return message.role == "user" and not message.is_bot


def tagged(text: str, username: str) -> bool:
    username = (username or "").strip().lstrip("@")
    return bool(username) and re.search(rf"(?<!\w)@{re.escape(username)}(?!\w)", text, re.IGNORECASE) is not None


def calls_him(message: StoredMessage, rows: Sequence[StoredMessage], username: str) -> bool:
    """A tag, a reply to one of his messages, or his name used to call him."""
    text = message.text or ""
    if tagged(text, username) or _CALLED.search(text):
        return True
    return message.reply_to_msg_id is not None and any(
        m.msg_id == message.reply_to_msg_id and m.role == "assistant" for m in rows
    )


_PRIVATE_ANSWER = re.compile(
    r"\b(?:dm|pm)\s+me\b|\b(?:answer|reply|respond|tell|send|show)(?:\s+(?:to|me|it|this|that)){0,3}"
    r"\s+(?:privately|in private|in (?:my )?dms?|only to me|just to me)\b|\bkeep (?:this|it) between us\b",
    re.I,
)
_PERSONAL_DRAFT = re.compile(
    r"\b(?:write|draft|compose|phrase|word|reword|rewrite)\b[^.?!\n]{0,72}"
    r"\b(?:e-?mail|text|letter|message|note|reply)\s+(?:to|for)\s+my\s+\w+",
    re.I,
)


def personal_draft(words: str) -> bool:
    return bool(_PERSONAL_DRAFT.search(" ".join(words.split())))


def owner_only(message: StoredMessage, *, enabled: bool) -> bool:
    """On an owner's group turn, narrow the answer before the model writes it. A request for a private answer
    stays private even if delivery is off. With owner-only replies enabled, include personal correspondence too."""
    if not message.authored or message.is_bot or message.forwarded:
        return False
    words = " ".join(message.text.split())
    explicit = any(
        not re.search(r"\b(?:never|not|don['’]?t|no)(?: (?:please|just|ever))? $", words[:match.start()], re.I)
        for match in _PRIVATE_ANSWER.finditer(words)
    )
    return explicit or (enabled and personal_draft(words))


def stop_words(text: str, username: str = "") -> bool:
    """Whether the whole message, his name and tag aside, asks to stop."""
    username = (username or "").strip().lstrip("@")
    if username:
        text = re.sub(rf"@{re.escape(username)}(?!\w)", " ", text, flags=re.IGNORECASE)
    text = _NAME.sub(" ", text).strip(" \t\n,.!。！，…:-")
    words = " ".join(text.split())
    if _STOP.fullmatch(words):
        return True
    # "Calm down. Let us sort this out." is still a stop. A question or a different request anywhere isn't.
    parts = [part.strip() for part in re.split(r"[,.!。！，…:;\u2013\u2014]+", words) if part.strip()]
    if len(parts) < 2 or not _STOP.fullmatch(parts[0]):
        return False
    return all(_STOP.fullmatch(part) or _HAND_BACK.fullmatch(part) for part in parts[1:])


def stopped(
    rows: Sequence[StoredMessage], username: str, now: datetime, *, reacted: tuple[int, datetime] | None = None,
) -> bool:
    """Whether the latest word to him is to stop. Newest first: a stop aimed at him (tag, reply, name, or said after he
    spoke or reacted) holds until someone calls him. Said right after him it is his for YIELD_FOR; with others talking in
    between, only while it follows him within THOUGHT_GAP."""
    ordered = sorted((m for m in rows if m.msg_id is not None), key=lambda m: m.msg_id)
    for index in range(len(ordered) - 1, -1, -1):
        message = ordered[index]
        if not _person(message):
            continue
        if stop_words(message.text or "", username):
            at = _at(message)
            aimed = calls_him(message, rows, username) or _NAME.search(message.text or "") is not None
            after_him = False
            if at is not None:
                his = next((m for m in reversed(ordered[:index]) if m.role == "assistant"), None)
                if his is not None and (spoke := _at(his)) is not None:
                    after_him = at - spoke < (YIELD_FOR if ordered[index - 1] is his else THOUGHT_GAP)
                if reacted is not None and reacted[0] < message.msg_id:
                    after_him = after_him or at - reacted[1] < THOUGHT_GAP
            if aimed or after_him:
                return at is not None and now - at < STOP_FOR
        elif calls_him(message, rows, username):
            return False
    return False


def standing(
    rows: Sequence[StoredMessage], newest: StoredMessage, *, unread: int, now: datetime, username: str,
    reacted: tuple[int, datetime] | None = None,
) -> Standing:
    """`rows` is the chat window of one topic, `unread` how many of its newest messages no turn has considered, and
    `reacted` the message Dom last reacted to here and when (a reaction is not a row)."""
    through = newest.msg_id or 0
    said = sorted((m for m in rows if m.msg_id is not None and m.role in ("user", "assistant")), key=lambda m: m.msg_id)
    heard = [m for m in said if m.role == "user" and m.msg_id <= through]
    pending = {m.msg_id for m in heard[-max(1, unread):]} | {through}
    mine = [m for m in said if m.role == "assistant"]
    last = mine[-1] if mine else None
    answered_late = last is not None and last.msg_id > through  # written while he was composing or sending

    thought = [newest]
    for message in reversed([m for m in said if m.msg_id < through]):
        if message.role == "assistant":
            break
        if message.is_bot:
            continue
        earlier, later = _at(message), _at(thought[0])
        if (message.sender_user_id != newest.sender_user_id or earlier is None or later is None
                or later - earlier > THOUGHT_GAP or (answered_late and message.msg_id not in pending)):
            break
        thought.insert(0, message)

    asks = [m for m in heard if m.msg_id in pending and _person(m)] + thought
    direct = any(calls_him(m, rows, username) for m in asks)

    spoke = (last.msg_id, _at(last)) if last is not None else None
    if reacted is not None and (spoke is None or reacted[0] >= spoke[0]):
        spoke = reacted
    yielding = False
    if spoke is not None and spoke[1] is not None:
        since = sum(1 for m in heard if _person(m) and m.msg_id > spoke[0])
        to = next((m for m in reversed(heard) if m.msg_id <= spoke[0]), None)  # what he was answering
        # Words to another bot are not his say among the people.
        yielding = not (to is not None and to.is_bot) and now - spoke[1] < YIELD_FOR and since < YIELD_MESSAGES

    partner = invited = False
    if last is not None and (at := _at(last)) is not None and now - at < YIELD_FOR and thought[0].msg_id > last.msg_id:
        between = [m for m in heard if _person(m) and last.msg_id < m.msg_id < thought[0].msg_id]
        before = [m for m in heard if _person(m) and m.msg_id < last.msg_id]
        theirs = bool(before) and before[-1].sender_user_id == newest.sender_user_id
        question = (last.text or "").rstrip().endswith(_QUESTION)
        partner = not between and (theirs or question)
        invited = partner and question
    text = (newest.text or "").rstrip()
    return Standing(
        direct=direct,
        asked=direct or (partner and text.endswith(_QUESTION)),
        named=any(_NAME.search(m.text or "") for m in thought),
        partner=partner,
        invited=invited,
        yielding=yielding,
        stopped=stopped(said, username, now, reacted=reacted),
        owner_ask=any(m.authored and calls_him(m, rows, username) for m in asks),
    )


def unread_media(media: dict) -> bool:
    """Whether a message's stored media holds something nobody wrote down: it has no description, or it is a clip whose
    speech could not be transcribed (`dom.native_media` describes the picture all the same)."""
    return bool(media) and (
        not media.get("description") or (media.get("watched") or {}).get("sound") == "not transcribed"
    )


def _may_say_his_name(message: StoredMessage) -> bool:
    """Whether a message's media may name him: what a voice note says is in its description and not in the text."""
    media = json.loads(message.media_json or "{}")
    return unread_media(media) or _NAME.search(media.get("description") or "") is not None


def between_others(
    newest: StoredMessage, rows: Sequence[StoredMessage], at: Standing, *, unread: int, username: str,
) -> bool:
    """Whether the newest message is one person's reply to another with nothing in it for Dom, which needs no model to
    stay out of. Only when it is the one unread message: staying out reads a whole burst, and an earlier one may need an
    answer. The model is asked whenever this can't be told (the message it replies to is no longer in the window, or
    what either one's media says was never written down), and when the one it replies to was itself for Dom: joining someone's question
    to him is asking him too."""
    if unread != 1 or not _person(newest) or newest.reply_to_msg_id is None:
        return False
    if at.direct or at.named or at.partner or at.invited or _may_say_his_name(newest):
        return False
    return any(
        m.msg_id == newest.reply_to_msg_id and _person(m) and m.sender_user_id != newest.sender_user_id
        and not calls_him(m, rows, username) and not _may_say_his_name(m)
        for m in rows
    )


def defer_to_model(triage: Triage | None, at: Standing) -> Triage | None:
    """The owner's own request is the chat model's to answer: a triage model's quiet verdict does not settle it. Nothing
    else is waived: a stop, approval, pauses, budgets and permissions are all decided elsewhere."""
    if at.owner_ask and triage is not None and triage.confident and triage.action in ("ignore", "react"):
        return replace(triage, confident=False)
    return triage


def yields(triage: Triage | None, at: Standing) -> bool:
    """Whether a message that does not ask him is left alone because he has had his say. Without a reply verdict (no
    triage model, or it was not asked) only an answer he invited gets through."""
    if at.asked or not at.yielding:
        return False
    if triage is None or triage.action is None:
        return not at.invited
    if triage.action != "reply":
        return True  # a reaction is one more interruption too
    if at.invited:
        return False
    needed = ENGAGED_CONFIDENCE if at.partner or at.named else YIELD_CONFIDENCE
    return triage.confidence is None or triage.confidence < needed


def hold(
    triage: Triage | None, at: Standing, *, quiet: bool, share: Share, chosen: bool = False,
) -> tuple[Literal["skip", "react"], str] | None:
    """What a group turn does instead of answering, with the reason for the turn log, or None to go on. `chosen` is an
    answer picked before a restart: only a stop takes it back."""
    if at.stopped:
        return "skip", "someone asked him to stop"
    if chosen:
        return None
    if quiet and not at.direct and not (triage and triage.confident and triage.action in ("ignore", "react")):
        return "skip", "the owner asked for quiet here"
    if yields(triage, at):
        return "skip", "he has had his say"
    if at.yielding or at.asked or at.invited or triage is None:
        return None  # the share backstop weighs a verdict; without one, having had his say is the limit
    held = hold_back(triage, addressed=False, share=share)
    return None if held is None else (held, "over his share of the talking here")


def one_contribution(actions: Actions, asked_for: frozenset[str] = frozenset()) -> Actions:
    """What goes out when nobody asked him: one message, with no reaction, sticker or GIF on top of it unless
    `asked_for` names it. A private answer is not the group's to count."""
    if actions.no_response or actions.private:
        return actions
    update: dict[str, object] = {}
    if len(actions.bubbles) > 1:
        first = actions.bubbles[0]
        text = "\n".join(bubble.text for bubble in actions.bubbles)
        update["bubbles"] = [Bubble(text=text, reply_to=first.reply_to, delete_after=first.delete_after)]
    if actions.bubbles or actions.sticker or actions.gif:
        update["react"] = None
    if actions.bubbles:
        update |= {field: None for field in ("sticker", "gif") if field not in asked_for}
    elif actions.sticker and actions.gif and "gif" not in asked_for:
        update["gif"] = None
    return actions.model_copy(update=update)


def as_verdict(triage: Triage | None, action: str) -> Triage:
    """`triage` (or an empty verdict) turned into a confident `action`, keeping its effort and skill."""
    base = triage if triage is not None else Triage(None, None, None, False)
    return replace(base, action=action, confident=True)
